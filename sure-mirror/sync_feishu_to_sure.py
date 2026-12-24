#!/usr/bin/env python3
"""Read-only Feishu Bitable -> local Sure (we-promise/sure) one-way mirror sync.

Safety & Privacy Guarantees:
- Strictly READ-ONLY on Feishu (`GET` only; never modifies Feishu records or fields).
- Never prints secrets, passwords, API keys, personal memos, or real ledger amounts.
- Stores secrets in `~/.config/sure-ledger.env` (0600) and state in `~/.local/share/sure-ledger/` (0600).
- Excludes Feishu `自动联动` monthly summary rows so Sure never double-counts business profits.

Performance Optimizations:
- Caches Feishu `tenant_access_token` (0600) until 10 minutes before expiry.
- Caches Sure metadata (accounts/categories/tags IDs) in `sync-state.json`.
- When 0 records changed, skips `bin/rails runner` completely (0 Rails spawns, ~0.3s runtime).
- When records changed, writes delta via Sure API and runs `finalize` once to reconcile balances to 0.00.

Layout (flat, stdlib only): config.py holds paths and the env file, feishu.py the read-only Feishu adapter,
sure.py the Sure API client and Rails runner, engine.py the sync rules. This file is the CLI entry point and
re-exports the names sure-ctl and the tests use.
"""
from __future__ import annotations

import argparse
import datetime as dt
from decimal import Decimal
import fcntl
import json
import os
import sys
import time

import config
from config import ensure_sure_env, load_state, save_state, save_sure_env
from engine import (AUTO_REVIEW_EXIT, TZ, AutoTransferReview, apply_changes, auto_transfers_needing_review,
                    check_auto_transfers, decide_exit, delete_tx, is_auto_transfer, is_http, is_zero_amount, new_stats,
                    normalize_record, parse_amount, prune_limit, report_auto_review, report_exit)
from feishu import check_complete, fetch_feishu_records_readonly, load_feishu_config
from sure import SureApiClient, SureApiError, run_rails_bootstrap

__all__ = [  # re-exported for sure-ctl and the tests
    "SureApiClient", "SureApiError", "apply_changes", "check_auto_transfers", "check_complete",
    "decide_exit", "delete_tx",
    "ensure_sure_env", "fetch_feishu_records_readonly", "is_http", "load_feishu_config",
    "new_stats", "normalize_record", "parse_amount", "prune_limit", "main",
]


def _meta_cache_valid(cached_meta: dict | None, opening_date: str, env_map: dict[str, str]) -> bool:
    if not isinstance(cached_meta, dict):
        return False
    if not env_map.get("SURE_API_KEY"):
        return False
    if cached_meta.get("opening_date") and opening_date < cached_meta["opening_date"]:
        return False
    accounts = cached_meta.get("accounts") or {}
    categories = cached_meta.get("categories") or {}
    tags = cached_meta.get("tags") or {}
    required_cats = {
        "项目收入", "服务收入", "生意其他收入", "生活收入",
        "采购原料", "设备工具", "场地房租", "差旅交通", "外包服务", "生意其他",
        "餐饮", "日常", "购物", "居住", "交通", "医疗", "数码", "生活其他",
    }
    required_tags = {"快捷指令", "历史迁移", "手工补录"}
    return (
        "生意" in accounts
        and "生活" in accounts
        and required_cats.issubset(categories.keys())
        and required_tags.issubset(tags.keys())
    )


def _save_meta_to_state(state: dict, meta: dict, opening_date: str) -> None:
    state["meta"] = {
        "accounts": meta["accounts"],
        "categories": meta["categories"],
        "tags": meta["tags"],
        "opening_date": opening_date,
        "locale": meta.get("locale", "zh-CN"),
    }


USAGE_EXIT = 64  # EX_USAGE: argparse's default 2 would read as exit 2, invalid Feishu records


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(USAGE_EXIT, f"{self.prog}: error: {message}\n")


def _emit(summary: dict) -> None:
    """Every stdout summary in one format, so the timer log reads the same whatever the exit code."""
    print(json.dumps(summary, indent=2, ensure_ascii=False))


def main() -> int:
    parser = _Parser(description="Sync Feishu unified ledger (read-only) to local Sure Docker mirror.")
    parser.add_argument("--from-snapshot", help="Optional local snapshot JSON path instead of live Feishu API")
    parser.add_argument("--prune", action="store_true", help="Delete Sure mirror entries no longer in Feishu (guarded; refuses empty reads)")
    parser.add_argument("--force-prune", action="store_true", help="Allow pruning beyond the per-run limit min(5, max(1, 2%% of known)); never overrides an empty Feishu read")
    parser.add_argument("--full-bootstrap", action="store_true", help="Force Rails bootstrap & finalize even with 0 changes")
    args = parser.parse_args()
    if args.from_snapshot is not None and (args.prune or args.force_prune):
        parser.error("--prune/--force-prune cannot be combined with --from-snapshot")

    config.SURE_STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(config.SURE_STATE_DIR, 0o700)
    lock_fd = os.open(config.SURE_STATE_DIR / "sync.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "a+", encoding="utf-8") as lock_fp:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _emit({"ok": True, "skipped_locked": True})
            return 0
        return _run_sync(args)


def _run_sync(args: argparse.Namespace) -> int:
    if args.from_snapshot is not None and (args.prune or args.force_prune):
        raise ValueError("--prune/--force-prune cannot be combined with --from-snapshot")
    t0 = time.monotonic()
    env_map = ensure_sure_env()
    raw_records = fetch_feishu_records_readonly(args.from_snapshot)
    try:
        check_auto_transfers(raw_records)  # before bootstrap, any Sure write or any prune, as GAS refuses the same rows
    except AutoTransferReview as e:  # a finding for a human, not a crash: JSON summary by record_id only, no traceback
        _emit({"ok": False, "auto_transfer_review": len(e.record_ids), "record_ids": e.record_ids,
               "feishu_total_read": len(raw_records)})
        report_auto_review(e.record_ids)
        return AUTO_REVIEW_EXIT

    dates: list[dt.date] = []
    for r in raw_records:
        ts = r.get("fields", {}).get("时间")
        if not isinstance(ts, bool) and isinstance(ts, (int, float)):
            dates.append(dt.datetime.fromtimestamp(ts / 1000.0, TZ).date())
    earliest = min(dates) if dates else dt.date(2026, 5, 1)
    opening_date = (earliest - dt.timedelta(days=7)).strftime("%Y-%m-%d")

    state = load_state()
    known: dict[str, dict] = state.setdefault("records", {})
    cached_meta = state.get("meta")

    def bootstrap() -> dict:
        m = run_rails_bootstrap(env_map, mode="bootstrap", opening_date=opening_date)
        env_map["SURE_API_KEY"] = m["api_key"]
        save_sure_env(env_map)
        _save_meta_to_state(state, m, opening_date)
        save_state(state)
        return m

    ran_bootstrap = False  # bootstrap runs at most once per run
    if args.full_bootstrap or not _meta_cache_valid(cached_meta, opening_date, env_map):
        meta = bootstrap()
        ran_bootstrap = True
    else:
        meta = cached_meta

    def prepare(meta: dict):
        """Client for the current API key plus records normalized against `meta`."""
        port = env_map.get("SURE_PORT", "3000")
        client = SureApiClient(f"http://127.0.0.1:{port}", env_map["SURE_API_KEY"])
        normalized: list[dict] = []
        skipped_auto = 0
        skipped_zero = 0
        invalid_ids: list[str] = []
        expected_sums = {"生意": Decimal("0.00"), "生活": Decimal("0.00")}
        for r in raw_records:
            if is_auto_transfer(r):
                skipped_auto += 1
                continue
            item = normalize_record(r, meta)
            if item is None:
                if is_zero_amount(r):
                    skipped_zero += 1
                else:
                    invalid_ids.append(r["record_id"])
                continue
            expected_sums[item["book"]] += item["signed_amount"]
            normalized.append(item)
        normalized.sort(key=lambda x: (x["date"], x["record_id"]))
        return client, normalized, skipped_auto, skipped_zero, invalid_ids, expected_sums

    client, normalized, skipped_auto, skipped_zero, invalid_ids, expected_sums = prepare(meta)

    def persist() -> None:
        save_state(state)

    stats, written = new_stats(), set()  # shared with the 401 retry so writes committed before it are not lost

    def apply(client, normalized: list[dict]) -> dict:
        return apply_changes(client, normalized, known, prune=args.prune, force_prune=args.force_prune, persist=persist,
                             stats=stats, written=written)

    try:
        stats = apply(client, normalized)
    except RuntimeError as e:
        if ran_bootstrap or not is_http(e, 401):
            raise  # 422 etc. are data errors, and a key minted this run is not stale: never re-bootstrap
        # Cached API key went stale (e.g. DB recreated): bootstrap once in place, re-normalize, apply once more.
        meta = bootstrap()
        ran_bootstrap = True
        client, normalized, skipped_auto, skipped_zero, invalid_ids, expected_sums = prepare(meta)
        stats = apply(client, normalized)

    created, updated, unchanged, pruned = (stats[k] for k in ("created", "updated", "unchanged", "pruned"))
    prune_blocked = stats["prune_blocked"]

    # no save_state here: apply_changes persists after every write and bootstrap() saves its own meta
    changed_total = created + updated + pruned + stats["recovered"]  # a recovered write still needs finalize

    ran_finalize = False
    if changed_total > 0 or written or args.full_bootstrap:  # any Sure write or delete this run needs finalize
        final_meta = run_rails_bootstrap(env_map, mode="finalize", opening_date=opening_date)
        _save_meta_to_state(state, final_meta, opening_date)
        save_state(state)
        ran_finalize = True
        biz_diff = Decimal(final_meta["balances"]["生意"]).quantize(Decimal(".01")) - expected_sums["生意"]
        life_diff = Decimal(final_meta["balances"]["生活"]).quantize(Decimal(".01")) - expected_sums["生活"]
        balance_ok = biz_diff == Decimal("0.00") and life_diff == Decimal("0.00")
        rc = decide_exit(stats, balance_ok, len(invalid_ids))
        summary = {
            "ok": rc == 0,
            "balance_ok": balance_ok,
            "fast_path_no_changes": False,
            "ran_bootstrap": ran_bootstrap,
            "ran_finalize": ran_finalize,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "feishu_total_read": len(raw_records),
            "skipped_auto_transfers": skipped_auto,
            "skipped_invalid": len(invalid_ids), "skipped_zero_amount": skipped_zero,
            "synced_real_records": len(normalized),
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "pruned": pruned,
            "prune_blocked": prune_blocked,
            "prune_stale": stats["prune_stale"],
            "prune_failed": stats["prune_failed"],
            "recovered": stats["recovered"],
            "sure_tx_counts": final_meta["tx_counts"],
            "balance_reconcile_diff": {
                "生意": str(biz_diff),
                "生活": str(life_diff),
            },
            "locale": final_meta["locale"],
        }
        _emit(summary)
        report_exit(rc, stats, invalid_ids, balance_ok)
        return rc

    balance_ok = None  # no finalize ran, so nothing was reconciled
    rc = decide_exit(stats, balance_ok, len(invalid_ids))
    summary = {
        "ok": rc == 0,
        "balance_ok": balance_ok,
        "fast_path_no_changes": True,
        "ran_bootstrap": ran_bootstrap,
        "ran_finalize": ran_finalize,
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "feishu_total_read": len(raw_records),
        "skipped_auto_transfers": skipped_auto,
        "skipped_invalid": len(invalid_ids), "skipped_zero_amount": skipped_zero,
        "synced_real_records": len(normalized),
        "created": 0,
        "updated": 0,
        "unchanged": unchanged,
        "pruned": 0,
        "prune_blocked": prune_blocked,
        "prune_stale": stats["prune_stale"],
        "prune_failed": stats["prune_failed"],
        "recovered": stats["recovered"],
    }
    _emit(summary)
    report_exit(rc, stats, invalid_ids, balance_ok)
    return rc


if __name__ == "__main__":
    sys.exit(main())
