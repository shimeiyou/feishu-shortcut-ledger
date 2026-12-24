"""Sync rules: Feishu record -> Sure payload and fingerprint, the write/prune pass against Sure, the exit code.

No file or network I/O of its own: apply_changes drives the client it is given and persists through a callback;
report_exit only writes its stderr line.
"""
from __future__ import annotations

from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sys

from sure import SureApiError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # repo root, for common/
from common import ledger_core  # noqa: E402
from common.ledger_core import TZ, local_time, text  # noqa: E402


BIZ_INCOME_CATS = {"项目收入", "服务收入"}
BIZ_EXPENSE_MAP = {
    "采购原料": "采购原料",
    "购物": "采购原料",
    "设备工具": "设备工具",
    "设备": "设备工具",
    "场地房租": "场地房租",
    "房租": "场地房租",
    "差旅交通": "差旅交通",
    "交通": "差旅交通",
    "外包服务": "外包服务",
    "服务": "外包服务",
}
LIFE_EXPENSE_CATS = {"餐饮", "日常", "购物", "居住", "交通", "医疗", "数码"}


def parse_amount(v) -> Decimal:
    return ledger_core.amount(v)


def is_zero_amount(record: dict) -> bool:
    """Only an otherwise valid zero row may be skipped silently."""
    f = record.get("fields") or {}
    try:
        local_time(f.get("时间"))
        return text(f.get("账本")).strip() in ("生意", "生活") and parse_amount(f.get("收支")) == 0
    except ValueError:
        return False


def is_auto_transfer(record: dict) -> bool:
    f = record.get("fields") or {}
    return (
        text(f.get("账本")).strip() == "生活"
        and text(f.get("分类")).strip() == "生意结余"
        and text(f.get("来源")).strip() == "自动联动"
    )


AUTO_REVIEW_EXIT = 5  # a 自动联动 row needs review: the run stopped before bootstrap, any Sure write or any prune


def auto_transfers_needing_review(records: list[dict]) -> list[str]:
    """record_ids of 自动联动 rows that need a human, in read order; GAS refuses the same rows.

    Covers a malformed title or date, the transfer title on a 生活 row without the transfer identity, and an identity
    that only matches after stripping spaces.
    """
    ids = []
    for r in records:
        try:
            ok = (ledger_core.auto_month(r) is not None) == is_auto_transfer(r)
        except ValueError:
            ok = False
        if not ok:
            ids.append(str(r.get("record_id")))
    return ids


class AutoTransferReview(ValueError):
    """自动联动 rows that need a human. Carries their record_ids so the entry point can exit 5 without a traceback."""

    def __init__(self, record_ids: list[str]):
        super().__init__("Automatic transfer identity needs review: " + ",".join(record_ids))
        self.record_ids = list(record_ids)


def check_auto_transfers(records: list[dict]) -> None:
    """Raise AutoTransferReview naming every record_id auto_transfers_needing_review reports."""
    ids = auto_transfers_needing_review(records)
    if ids:
        raise AutoTransferReview(ids)


def report_auto_review(ids: list[str]) -> None:
    """stderr line for exit 5, by record_id only: never amounts, titles or other fields."""
    print(f"auto-transfer: {len(ids)} row(s) need review in Feishu; nothing synced or pruned this run: {','.join(ids)}",
          file=sys.stderr)


PRUNE_MAX_ABS = 5


def prune_limit(n_known: int) -> int:
    """Max Sure deletions per run without --force-prune: min(5, max(1, 2% of known))."""
    return min(PRUNE_MAX_ABS, max(1, n_known // 50))


def is_http(err: Exception, code: int) -> bool:
    return isinstance(err, SureApiError) and err.status == code


def delete_tx(client, tx_id: str) -> None:
    """Delete a Sure transaction. 404 means already gone; any other failure raises."""
    try:
        client.request("DELETE", f"/api/v1/transactions/{tx_id}")
    except RuntimeError as e:
        if not is_http(e, 404):
            raise


def patch_body(item: dict) -> dict:
    return {k: v for k, v in item["payload"].items() if k not in ("account_id", "external_id", "source")}


def new_stats() -> dict:
    return {"created": 0, "updated": 0, "unchanged": 0, "recovered": 0, "pruned": 0, "prune_blocked": False, "prune_empty": False, "prune_stale": 0, "prune_failed": 0}


def apply_changes(client, normalized: list[dict], known: dict[str, dict], *, prune: bool, force_prune: bool, persist,
                  present_ids: set[str] | None = None, stats: dict | None = None, written: set[str] | None = None) -> dict:
    """Mirror normalized Feishu records into Sure.

    `known` is persisted after every successful write, so a crash or error at any point
    replays without duplicates. A POST whose response was lost is caught by Sure's
    (account, source, external_id) idempotency: Sure answers 200 with the existing entry,
    which is then patched to the current fields.
    A mapping is dropped only after its Sure transaction is confirmed gone.

    A retry within the same run passes the same `stats` and `written`: counts of writes already
    committed carry over, and a record written before the retry is not counted again as unchanged.
    """
    stats = new_stats() if stats is None else stats
    written = set() if written is None else written
    stats.update(unchanged=0, prune_blocked=False, prune_empty=False, prune_stale=0, prune_failed=0)  # per-pass; the rest only grows
    seen = set(present_ids or ())

    def remember(rid: str, item: dict, tx_id: str) -> None:
        known[rid] = {"sure_tx_id": tx_id, "account_id": item["account_id"], "fingerprint": item["fingerprint"]}
        persist()
        written.add(rid)

    for item in normalized:
        rid = item["record_id"]
        seen.add(rid)
        prev = known.get(rid) or {}
        tx_id = prev.get("sure_tx_id")
        moved = bool(prev.get("account_id") and prev["account_id"] != item["account_id"])
        if not moved and tx_id and prev.get("fingerprint") == item["fingerprint"]:
            if rid not in written:  # written earlier this run, before a retry: not unchanged
                stats["unchanged"] += 1
            continue
        replacing = moved
        if moved and not tx_id:
            # Replay the old deduplication key to get the ID even if the POST response was lost.
            old = dict(item["payload"], account_id=prev["account_id"])
            tx_id = client.request("POST", "/api/v1/transactions", {"transaction": old})["id"]
            replacing = client.last_status == 200  # 201 means the original POST never landed
        if tx_id and not moved:
            body = patch_body(item)
            try:
                res = client.request("PATCH", f"/api/v1/transactions/{tx_id}", {"transaction": body})
            except RuntimeError as e:
                if not is_http(e, 404):
                    raise
                del known[rid]  # the Sure entry is gone: a failed POST below must not leave a mapping that looks unchanged
                persist()
            else:
                remember(rid, item, res["id"])
                stats["updated"] += 1
                continue
        if moved:
            delete_tx(client, tx_id)  # drop the old entry first; a failure here must not leave a twin
            del known[rid]  # old entry is gone: a failed POST below must not leave a mapping that looks unchanged
            persist()
            written.add(rid)
        # An account alone represents an unconfirmed POST. Never store the ledger payload.
        known[rid] = {"account_id": item["account_id"]}
        persist()
        try:
            res = client.request("POST", "/api/v1/transactions", {"transaction": item["payload"]})
        except SureApiError as e:
            # A fresh request rejected before creation needs no recovery. A previous timeout still does.
            if e.status in (401, 422) and (not prev or tx_id):
                del known[rid]
                persist()
            raise
        recovered = getattr(client, "last_status", 0) == 200
        if recovered:
            res = client.request("PATCH", f"/api/v1/transactions/{res['id']}", {"transaction": patch_body(item)})
            stats["recovered"] += 1
        remember(rid, item, res["id"])
        if replacing:
            stats["updated"] += 1
        elif not recovered:
            stats["created"] += 1

    if prune:
        stale = [rid for rid in known if rid not in seen]
        stats["prune_stale"] = stats["pruned"] + len(stale)  # entries pruned before a retry were stale too
        if stale and not normalized:
            stats["prune_blocked"] = True
            stats["prune_empty"] = True
            return stats
        if not force_prune and len(stale) > prune_limit(len(known)):
            stats["prune_blocked"] = True
            return stats
        for rid in stale:
            tx_id = known[rid].get("sure_tx_id")
            if not tx_id:  # an unconfirmed POST cannot safely be declared deleted
                stats["prune_failed"] += 1
                continue
            try:
                delete_tx(client, tx_id)
            except RuntimeError as e:
                if is_http(e, 401):
                    raise  # stale API key: let the caller re-authenticate instead of counting a failure
                stats["prune_failed"] += 1  # keep the mapping: next run retries, exit code reports it
                continue
            del known[rid]
            persist()
            written.add(rid)
            stats["pruned"] += 1
    return stats


def decide_exit(stats: dict, balance_ok: bool | None, invalid: int) -> int:
    """Exit code for a run: 4 prune failed, 3 prune blocked, 1 balance mismatch, 2 invalid Feishu records skipped, else 0.

    Prune problems win: they leave stale entries in Sure, so a balance mismatch is then expected
    and must not hide the 3/4 that tells the operator what to do. A balance mismatch comes before invalid records.
    report_exit names the mismatch whatever code wins. balance_ok is None when no finalize ran; invalid is the count of
    skipped_invalid.
    """
    if stats["prune_failed"]:
        return 4
    if stats["prune_blocked"]:
        return 3
    if balance_ok is False:
        return 1
    if invalid:
        return 2
    return 0


def report_exit(rc: int, stats: dict, invalid_ids: list[str], balance_ok: bool | None) -> None:
    """Explain a non-zero exit on stderr so systemd surfaces it instead of hiding it behind ok:true.

    A balance mismatch and invalid records are always reported, whatever code won; invalid records by record_id only:
    never their amounts, notes or other fields.
    """
    if rc == 4:
        print(f"prune: {stats['prune_failed']} Sure deletion(s) failed; mappings kept, next run retries", file=sys.stderr)
    elif rc == 3:
        if stats.get("prune_empty"):
            print(f"prune: Feishu has 0 mirrorable records while {stats['prune_stale']} Sure entries exist; refusing to wipe mirror (--force-prune does not override)",
                  file=sys.stderr)
        else:
            print(f"prune: {stats['prune_stale']} stale records over per-run limit; verify Feishu, then: sure-ctl sync --prune --force-prune",
                  file=sys.stderr)
    if balance_ok is False:
        why = " (expected while stale Sure entries remain, see above)" if rc in (3, 4) else ""
        print(f"Balance reconciliation mismatch between Feishu and Sure!{why}", file=sys.stderr)
    if invalid_ids:
        print(f"invalid: {len(invalid_ids)} Feishu record(s) not mirrored, fix 账本/时间/收支 in Feishu: {','.join(invalid_ids)}",
              file=sys.stderr)


def map_category_name(book: str, cat: str, amt: Decimal) -> str:
    if book == "生意":
        if amt > 0:
            if cat in BIZ_INCOME_CATS:
                return cat
            return "项目收入" if cat == "" else "生意其他收入"
        return BIZ_EXPENSE_MAP.get(cat, "生意其他")
    if amt > 0:
        return "生活收入"
    return cat if cat in LIFE_EXPENSE_CATS else "生活其他"


def map_tag_name(src: str) -> str:
    s = src.strip()
    if s == "快捷指令":
        return "快捷指令"
    if s == "历史迁移":
        return "历史迁移"
    return "手工补录"


def normalize_record(record: dict, meta: dict) -> dict | None:
    if is_auto_transfer(record):
        return None
    f = record.get("fields") or {}
    rid = record["record_id"]
    book = text(f.get("账本")).strip()
    if book not in ("生意", "生活"):
        return None
    try:
        dt_local = local_time(f.get("时间"))
        amt = parse_amount(f.get("收支"))
    except ValueError:
        return None
    if amt == 0:
        return None

    date_str = dt_local.date().isoformat()
    time_str = dt_local.strftime("%H:%M")
    raw_cat = text(f.get("分类")).strip()
    raw_ev = text(f.get("事件")).strip()
    raw_src = text(f.get("来源")).strip()

    sure_cat_name = map_category_name(book, raw_cat, amt)
    name = raw_ev or raw_cat or sure_cat_name
    nature = "income" if amt > 0 else "expense"
    abs_amt_str = str(abs(amt))
    tag_name = map_tag_name(raw_src)

    note_parts = [f"时间 {time_str}", f"飞书分类:{raw_cat or '未填'}", f"来源:{raw_src or '手工'}", f"ID:{rid}"]
    notes = " · ".join(note_parts)

    account_id = meta["accounts"][book]
    category_id = meta["categories"][sure_cat_name]
    tag_id = meta["tags"][tag_name]

    fp_source = {
        "account_id": account_id,
        "date": date_str,
        "amount": abs_amt_str,
        "nature": nature,
        "name": name,
        "category_id": category_id,
        "tag_id": tag_id,
        "notes": notes,
    }
    fp = hashlib.sha256(json.dumps(fp_source, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {
        "record_id": rid,
        "book": book,
        "signed_amount": amt,
        "date": date_str,
        "fingerprint": fp,
        "account_id": account_id,
        "payload": {
            "account_id": account_id,
            "date": date_str,
            "amount": float(abs(amt)),
            "currency": "CNY",
            "name": name,
            "nature": nature,
            "category_id": category_id,
            "tag_ids": [tag_id],
            "notes": notes,
            "external_id": rid,
            "source": "feishu_ledger",
            "user_modified": True,
        },
    }
