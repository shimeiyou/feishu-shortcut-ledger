"""Regression tests for the Feishu -> Sure mirror sync (stdlib unittest, no network, no Docker).

Run: python3 -m unittest discover -s sure-mirror/tests -v
"""
import argparse
import contextlib
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sync_feishu_to_sure as s  # noqa: E402
import config  # noqa: E402
import feishu  # noqa: E402
import sure as sure_api  # noqa: E402


class FakeSure:
    """In-memory Sure transactions API. fail[(method, tx_id)] = HTTP code forces an error."""

    def __init__(self):
        self.tx = {}
        self.next_id = 1
        self.fail = {}
        self.post_budget = None
        self.last_status = 0
        self.lose_post_response = False

    def request(self, method, path, body=None):
        self.last_status = 0
        tx_id = path.rsplit("/", 1)[-1] if method in ("PATCH", "DELETE") else None
        code = self.fail.get((method, tx_id))
        if method == "POST" and self.post_budget is not None:
            if self.post_budget <= 0:
                code = 500
            self.post_budget -= 1
        if code:
            raise s.SureApiError(code, f"Sure API {method} {path} HTTP {code}: forced")
        if method == "POST":
            t = body["transaction"]
            key = (t.get("account_id"), t.get("source"), t.get("external_id"))
            for tid, row in self.tx.items():  # Sure's (account, source, external_id) idempotency
                if t.get("external_id") and (row.get("account_id"), row.get("source"), row.get("external_id")) == key:
                    self.last_status = 200
                    return {"id": tid}
            tid = f"t{self.next_id}"
            self.next_id += 1
            self.tx[tid] = dict(t)
            self.last_status = 201
            if self.lose_post_response:
                raise TimeoutError("response lost after Sure committed")
            return {"id": tid}
        if tx_id not in self.tx:
            raise s.SureApiError(404, f"Sure API {method} {path} HTTP 404: not found")
        if method == "PATCH":
            self.tx[tx_id].update(body["transaction"])
            self.last_status = 200
            return {"id": tx_id}
        del self.tx[tx_id]
        self.last_status = 200
        return {}


def item(rid, account="A", fp="f1", name=None):
    return {
        "record_id": rid,
        "account_id": account,
        "fingerprint": fp,
        "payload": {"account_id": account, "name": name or rid, "external_id": rid, "source": "feishu_ledger"},
    }


def sync(sure, items, known, prune=False, force=False, saves=None):
    saves = [] if saves is None else saves
    stats = s.apply_changes(sure, items, known, prune=prune, force_prune=force,
                            persist=lambda: saves.append(json.loads(json.dumps(known))))
    return stats, saves


class ApplyChangesTest(unittest.TestCase):
    def test_create_then_unchanged(self):
        sure, known = FakeSure(), {}
        stats, _ = sync(sure, [item("a"), item("b")], known)
        self.assertEqual(stats["created"], 2)
        stats, saves = sync(sure, [item("a"), item("b")], known)
        self.assertEqual((stats["unchanged"], stats["created"], len(saves)), (2, 0, 0))
        self.assertEqual(len(sure.tx), 2)

    def test_crash_midway_replays_without_duplicates(self):
        # regression: state was saved only at the end, so a mid-run error re-POSTed everything next hour
        sure, known, saves = FakeSure(), {}, []
        sure.post_budget = 1
        with self.assertRaises(RuntimeError):
            sync(sure, [item("a"), item("b")], known, saves=saves)
        restored = saves[-1]  # what survived on disk
        self.assertEqual(restored["b"], {"account_id": "A"})
        sure.post_budget = None
        stats, _ = sync(sure, [item("a"), item("b")], restored)
        self.assertEqual((stats["unchanged"], stats["created"]), (1, 1))
        self.assertEqual(len(sure.tx), 2)

    def test_patch_404_recreates(self):
        sure = FakeSure()
        known = {"a": {"sure_tx_id": "gone", "account_id": "A", "fingerprint": "old"}}
        stats, _ = sync(sure, [item("a")], known)
        self.assertEqual(stats["created"], 1)
        self.assertIn(known["a"]["sure_tx_id"], sure.tx)

    def test_patch_404_then_post_failure_drops_mapping(self):
        # regression: the dead mapping survived a failed re-POST, so editing Feishu back to the old fields looked unchanged
        sure, known, saves = FakeSure(), {}, []
        sync(sure, [item("a")], known)
        sure.tx.clear()  # entry deleted in Sure behind our back
        sure.post_budget = 0
        with self.assertRaises(RuntimeError):
            sync(sure, [item("a", fp="f2")], known, saves=saves)
        self.assertEqual(known["a"], {"account_id": "A"})
        self.assertEqual(saves[-1], known)
        sure.post_budget = None
        stats, _ = sync(sure, [item("a")], known)
        self.assertEqual((stats["created"], stats["unchanged"], len(sure.tx)), (1, 0, 1))

    def test_patch_422_raises_and_keeps_state(self):
        sure, known = FakeSure(), {}
        sync(sure, [item("a")], known)
        sure.fail[("PATCH", "t1")] = 422
        with self.assertRaises(RuntimeError):
            sync(sure, [item("a", fp="f2")], known)
        self.assertEqual(known["a"]["fingerprint"], "f1")

    def test_account_move_replaces_entry(self):
        sure, known = FakeSure(), {}
        sync(sure, [item("a")], known)
        stats, _ = sync(sure, [item("a", account="B", fp="f2")], known)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual([t["account_id"] for t in sure.tx.values()], ["B"])

    def test_account_move_delete_failure_leaves_no_twin(self):
        # regression: DELETE error was swallowed, then POST created a second copy in the new account
        sure, known = FakeSure(), {}
        sync(sure, [item("a")], known)
        sure.fail[("DELETE", "t1")] = 500
        with self.assertRaises(RuntimeError):
            sync(sure, [item("a", account="B", fp="f2")], known)
        self.assertEqual(list(sure.tx), ["t1"])
        self.assertEqual(known["a"]["sure_tx_id"], "t1")

    def test_account_move_post_failure_drops_mapping(self):
        # regression: old entry deleted, POST failed, and the stale mapping made a move back look unchanged
        sure, known, saves = FakeSure(), {}, []
        sync(sure, [item("a")], known)
        sure.post_budget = 0
        with self.assertRaises(RuntimeError):
            sync(sure, [item("a", account="B", fp="f2")], known, saves=saves)
        self.assertEqual(known["a"], {"account_id": "B"})
        self.assertEqual(saves[-1], known)
        self.assertEqual(sure.tx, {})
        sure.post_budget = None
        stats, _ = sync(sure, [item("a")], known)
        self.assertEqual((stats["created"], stats["unchanged"]), (1, 0))
        self.assertEqual([t["account_id"] for t in sure.tx.values()], ["A"])

    def test_lost_post_response_is_recovered_not_duplicated(self):
        # regression: a POST that landed in Sure but whose reply was lost got re-POSTed next run
        sure, saves = FakeSure(), []
        sure.lose_post_response = True
        with self.assertRaises(TimeoutError):
            sync(sure, [item("a")], {}, saves=saves)
        self.assertEqual(len(sure.tx), 1)
        sure.lose_post_response = False
        known = saves[-1]
        stats, _ = sync(sure, [item("a", fp="f2", name="new")], known)
        self.assertEqual((len(sure.tx), stats["recovered"], stats["created"]), (1, 1, 0))
        self.assertEqual(sure.tx[known["a"]["sure_tx_id"]]["name"], "new")

    def test_lost_post_then_account_move(self):
        sure, saves = FakeSure(), []
        sure.lose_post_response = True
        with self.assertRaises(TimeoutError):
            sync(sure, [item("a")], {}, saves=saves)
        self.assertEqual(saves[-1], {"a": {"account_id": "A"}})
        sure.lose_post_response = False
        known = saves[-1]
        stats, _ = sync(sure, [item("a", account="B", fp="f2")], known)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual([t["account_id"] for t in sure.tx.values()], ["B"])
        self.assertEqual(list(sure.tx), [known["a"]["sure_tx_id"]])

    def test_account_move_recovered_counts_as_update(self):
        sure, known = FakeSure(), {}
        sync(sure, [item("a")], known)
        sure.tx["t9"] = dict(item("a", account="B")["payload"])  # a lost earlier POST already landed in B
        stats, _ = sync(sure, [item("a", account="B", fp="f2", name="new")], known)
        self.assertEqual((stats["updated"], stats["recovered"], stats["created"]), (1, 1, 0))
        self.assertEqual((list(sure.tx), sure.tx["t9"]["name"]), (["t9"], "new"))

    def test_retry_carries_committed_counts(self):
        # regression: a 401 retry rebuilt stats from zero, so writes committed before it vanished or showed as unchanged
        sure, known = FakeSure(), {}
        sync(sure, [item("a"), item("b")], known)
        stats, written = s.new_stats(), set()
        items = [item("b", fp="f2"), item("a", account="B", fp="f2")]
        sure.fail[("POST", None)] = 401  # account move: DELETE lands, then the POST is denied
        with self.assertRaises(s.SureApiError):
            s.apply_changes(sure, items, known, prune=False, force_prune=False, persist=lambda: None, stats=stats, written=written)
        self.assertEqual((stats["updated"], written, "a" in known), (1, {"a", "b"}, False))
        del sure.fail[("POST", None)]
        s.apply_changes(sure, items, known, prune=False, force_prune=False, persist=lambda: None, stats=stats, written=written)
        self.assertEqual((stats["updated"], stats["created"], stats["unchanged"]), (1, 1, 0))
        self.assertEqual(sorted(t["account_id"] for t in sure.tx.values()), ["A", "B"])


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.sure, self.known = FakeSure(), {}

    def seed(self, n):
        items = [item(f"r{i:04d}") for i in range(n)]
        sync(self.sure, items, self.known)
        return items

    def test_limit(self):
        self.assertEqual([s.prune_limit(n) for n in (0, 10, 100, 250, 429, 10000)], [1, 1, 2, 5, 5, 5])

    def test_prunes_within_limit(self):
        items = self.seed(30)
        stats, _ = sync(self.sure, items[1:], self.known, prune=True)
        self.assertEqual((stats["pruned"], stats["prune_blocked"]), (1, False))
        self.assertEqual(len(self.sure.tx), 29)
        self.assertNotIn("r0000", self.known)

    def test_failed_delete_keeps_mapping_for_retry(self):
        # regression: DELETE errors were swallowed and the mapping dropped, leaving a ghost in Sure forever
        items = self.seed(30)
        tx = self.known["r0000"]["sure_tx_id"]
        self.sure.fail[("DELETE", tx)] = 500
        stats, _ = sync(self.sure, items[1:], self.known, prune=True)
        self.assertEqual((stats["pruned"], stats["prune_failed"]), (0, 1))
        self.assertIn("r0000", self.known)
        self.assertEqual(s.decide_exit(stats, None, 0), 4)
        del self.sure.fail[("DELETE", tx)]
        stats, _ = sync(self.sure, items[1:], self.known, prune=True)
        self.assertEqual(stats["pruned"], 1)
        self.assertNotIn(tx, self.sure.tx)

    def test_unconfirmed_post_cannot_be_counted_as_pruned(self):
        items = self.seed(1)
        self.known["pending"] = {"account_id": "A"}
        stats, _ = sync(self.sure, items, self.known, prune=True)
        self.assertEqual((stats["pruned"], stats["prune_failed"]), (0, 1))
        self.assertIn("pending", self.known)

    def test_prune_401_propagates(self):
        # regression: a stale API key during prune was counted as prune_failed and never re-authenticated
        items = self.seed(30)
        tx = self.known["r0000"]["sure_tx_id"]
        self.sure.fail[("DELETE", tx)] = 401
        with self.assertRaises(s.SureApiError) as cm:
            sync(self.sure, items[1:], self.known, prune=True)
        self.assertEqual(cm.exception.status, 401)
        self.assertIn("r0000", self.known)

    def test_already_deleted_counts_as_pruned(self):
        items = self.seed(30)
        del self.sure.tx[self.known["r0000"]["sure_tx_id"]]
        stats, _ = sync(self.sure, items[1:], self.known, prune=True)
        self.assertEqual((stats["pruned"], stats["prune_failed"]), (1, 0))

    def test_blocks_mass_delete(self):
        items = self.seed(429)
        stats, _ = sync(self.sure, items[6:], self.known, prune=True)
        self.assertEqual((stats["prune_blocked"], stats["pruned"], stats["prune_stale"]), (True, 0, 6))
        self.assertEqual(len(self.sure.tx), 429)
        self.assertEqual(s.decide_exit(stats, None, 0), 3)
        stats, _ = sync(self.sure, items[6:], self.known, prune=True, force=True)
        self.assertEqual(stats["pruned"], 6)
        self.assertEqual(s.decide_exit(stats, None, 0), 0)

    def test_empty_seen_blocks_prune_even_for_one_or_with_force(self):
        for n in (1, 5):
            for force in (False, True):
                with self.subTest(n=n, force=force):
                    sure, known = FakeSure(), {}
                    items = [item(f"r{i:04d}") for i in range(n)]
                    sync(sure, items, known)
                    stats, _ = sync(sure, [], known, prune=True, force=force)
                    self.assertEqual(
                        (stats["prune_blocked"], stats["prune_empty"], stats["pruned"], stats["prune_stale"]),
                        (True, True, 0, n),
                    )
                    self.assertEqual(len(sure.tx), n)
                    self.assertEqual(len(known), n)
                    self.assertEqual(s.decide_exit(stats, None, 0), 3)
        sure, known = FakeSure(), {}
        stats, _ = sync(sure, [], known, prune=True, force=True)
        self.assertEqual((stats["prune_blocked"], stats["prune_empty"], stats["pruned"], stats["prune_stale"]), (False, False, 0, 0))
        self.assertEqual(s.decide_exit(stats, None, 0), 0)


class Resp:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def page(rids, total, next_token=None):
    return Resp({"code": 0, "data": {"items": [{"record_id": r} for r in rids], "total": total,
                                     "has_more": next_token is not None, "page_token": next_token}})


class FetchTest(unittest.TestCase):
    def fetch(self, pages):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "cfg.json"
            cfg.write_text(json.dumps({"app_id": "x", "app_secret": "y",
                                       "unified": {"table_id": "tbl_example", "app_token": "app"}}))
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(config, "FEISHU_CONFIG", cfg),
                mock.patch.object(feishu, "get_feishu_tenant_token", return_value="tok"),
                mock.patch.object(feishu.urllib.request, "urlopen", side_effect=pages),
            ):
                return s.fetch_feishu_records_readonly()

    def test_full_read(self):
        rows = self.fetch([page(["r1", "r2"], 3, "p2"), page(["r3"], 3)])
        self.assertEqual([r["record_id"] for r in rows], ["r1", "r2", "r3"])

    def test_snapshot_read(self):
        # regression: the module split left feishu.py without Path, so --from-snapshot raised NameError
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "snap.json"
            p.write_text(json.dumps({"records": [{"record_id": "r1"}, {"record_id": "r2"}]}))
            self.assertEqual([r["record_id"] for r in s.fetch_feishu_records_readonly(str(p))], ["r1", "r2"])
            p.write_text(json.dumps({"records": [{"record_id": "r1"}, {"record_id": "r1"}]}))
            with self.assertRaisesRegex(RuntimeError, "duplicate"):
                s.fetch_feishu_records_readonly(str(p))

    def test_short_read_refused(self):
        # a truncated read must fail before --prune can mistake missing rows for deletions
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            self.fetch([page(["r1", "r2"], 3, "p2"), page([], 3)])

    def test_duplicate_rows_refused(self):
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            self.fetch([page(["r1", "r2"], 3, "p2"), page(["r2"], 3)])

    def test_missing_record_id_refused(self):
        with self.assertRaises(RuntimeError):
            s.check_complete([{"record_id": "r1"}, {}], None)

    def raw(self, data):
        return Resp({"code": 0, "data": data})

    def test_missing_total_refused(self):
        # regression: an omitted total skipped the completeness check and let a short read reach --prune
        with self.assertRaisesRegex(RuntimeError, "total"):
            self.fetch([self.raw({"items": [{"record_id": "r1"}], "has_more": False})])

    def test_bool_total_refused(self):
        # regression: isinstance(True, int) is True, so total=true passed as 1
        with self.assertRaisesRegex(RuntimeError, "total"):
            self.fetch([self.raw({"items": [{"record_id": "r1"}], "total": True, "has_more": False})])

    def test_drifting_total_refused(self):
        # regression: only the last page's total was checked, so a total that shrank mid-read went unnoticed
        with self.assertRaisesRegex(RuntimeError, "total"):
            self.fetch([page(["r1", "r2"], 5, "p2"), page(["r3"], 3)])

    def test_null_data_refused(self):
        # regression: "data": null raised AttributeError instead of a clean read failure
        with self.assertRaises(RuntimeError):
            self.fetch([Resp({"code": 0, "data": None})])

    def test_blank_record_id_refused(self):
        for bad in ("  ", "", None, 7, ["r"]):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                s.check_complete([{"record_id": "r1"}, {"record_id": bad}], None)

    def test_require_total(self):
        with self.assertRaisesRegex(RuntimeError, "total"):
            s.check_complete([{"record_id": "r1"}], None, require_total=True)
        s.check_complete([{"record_id": "r1"}], None)  # snapshot path: no total to compare

    def test_check_complete_rejects_bad_total_and_rows(self):
        # regression: check_complete trusted its caller, so total=True passed as 1 and a non-dict row raised AttributeError
        for bad in (True, False, -1, "1", 1.0):
            with self.subTest(total=bad), self.assertRaisesRegex(RuntimeError, "total"):
                s.check_complete([{"record_id": "r1"}], bad)
        for rows in (["r1"], [None], [{"record_id": "r1"}, ["r2"]], {"r1": {}}):
            with self.subTest(rows=rows), self.assertRaisesRegex(RuntimeError, "object"):
                s.check_complete(rows, None)


class RetryPolicyTest(unittest.TestCase):
    def run_sync(self, code):
        err = s.SureApiError(code, f"Sure API PATCH /api/v1/transactions/t1 HTTP {code}: x")
        args = argparse.Namespace(from_snapshot=None, prune=False, force_prune=False, full_bootstrap=False)
        meta = {"api_key": "k2", "accounts": {}, "categories": {}, "tags": {}}
        with (
            mock.patch.object(s, "ensure_sure_env", return_value={"SURE_API_KEY": "k", "SURE_PORT": "3000"}),
            mock.patch.object(s, "fetch_feishu_records_readonly", return_value=[]),
            mock.patch.object(s, "load_state", side_effect=lambda: {"records": {}, "meta": {}}),
            mock.patch.object(s, "_meta_cache_valid", return_value=True),
            mock.patch.object(s, "save_state"),
            mock.patch.object(s, "save_sure_env"),
            mock.patch.object(s, "run_rails_bootstrap", return_value=meta) as boot,
            mock.patch.object(s, "apply_changes", side_effect=err) as apply,
        ):
            with self.assertRaises(RuntimeError):
                s._run_sync(args)
        return boot.call_count, apply.call_count

    def test_422_is_a_data_error_not_a_stale_key(self):
        # regression: 422 triggered bootstrap + recursion with no bound
        self.assertEqual(self.run_sync(422), (0, 1))

    def test_401_rebootstraps_exactly_once(self):
        self.assertEqual(self.run_sync(401), (1, 2))


META = {"api_key": "k2", "accounts": {"生意": "A1", "生活": "A2"}, "categories": {"项目收入": "c1"}, "tags": {"快捷指令": "g1"}}
REC = {"record_id": "rec1", "fields": {"账本": "生意", "时间": 1796000000000, "收支": 120, "分类": "项目收入", "来源": "快捷指令"}}


class KeyedSure(FakeSure):
    """FakeSure that answers 401 unless the client was built with the valid API key."""

    def __init__(self, valid="k2"):
        super().__init__()
        self.valid, self.key = valid, None

    def request(self, method, path, body=None):
        if self.key != self.valid:
            self.last_status = 0
            raise s.SureApiError(401, f"Sure API {method} {path} HTTP 401: denied")
        return super().request(method, path, body)


class RunSyncHarness(unittest.TestCase):
    """Drives _run_sync end to end with Feishu, Rails bootstrap, state files and the Sure client all faked."""

    def run_sync(self, sure, records, known=None, *, key="k2", balances=("120.00", "0.00"), prune=False, full=False,
                 force=False, on_boot=None, state=None):
        args = argparse.Namespace(from_snapshot=None, prune=prune, force_prune=force, full_bootstrap=full)
        if state is None:
            state = {"records": dict(known or {}), "meta": dict(META)}

        def save(current):
            self.saved = json.loads(json.dumps(current))
        self.modes = []

        def boot(env_map, mode, opening_date):
            self.modes.append(mode)
            if mode == "bootstrap":
                if on_boot:
                    on_boot()
                return dict(META)
            if balances is None:
                raise RuntimeError("finalize failed")
            return dict(META, balances={"生意": balances[0], "生活": balances[1]}, tx_counts={}, locale="zh-CN")

        def client(base_url, api_key):
            sure.key = api_key
            return sure

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(s, "ensure_sure_env", side_effect=lambda: {"SURE_API_KEY": key, "SURE_PORT": "3000"}),
            mock.patch.object(s, "fetch_feishu_records_readonly", return_value=records),
            mock.patch.object(s, "load_state", return_value=state),
            mock.patch.object(s, "_meta_cache_valid", return_value=True),
            mock.patch.object(s, "save_state", side_effect=save),
            mock.patch.object(s, "save_sure_env"),
            mock.patch.object(s, "run_rails_bootstrap", side_effect=boot),
            mock.patch.object(s, "SureApiClient", side_effect=client),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = s._run_sync(args)
        return rc, json.loads(out.getvalue()), err.getvalue()

    def ghost(self, sure, rid, fail=None):
        """A Sure entry whose Feishu record is gone; fail=HTTP code makes its DELETE fail."""
        tx = f"x{rid}"
        sure.tx[tx] = {"account_id": "A1", "source": "feishu_ledger", "external_id": rid}
        if fail:
            sure.fail[("DELETE", tx)] = fail
        return {rid: {"sure_tx_id": tx, "account_id": "A1", "fingerprint": "old"}}


class ExitCodeTest(RunSyncHarness):
    def test_decide_exit_table(self):
        cases = [  # (prune_failed, prune_blocked, skipped_invalid, balance_ok) -> rc; priority 4 > 3 > 1 > 2 > 0
            ((0, False, 0, None), 0), ((0, False, 0, True), 0), ((0, False, 0, False), 1),
            ((0, False, 1, None), 2), ((0, False, 3, True), 2), ((0, False, 1, False), 1),
            ((0, True, 0, None), 3), ((0, True, 0, True), 3), ((0, True, 0, False), 3), ((0, True, 1, False), 3),
            ((1, False, 0, None), 4), ((1, False, 0, True), 4), ((1, False, 0, False), 4), ((1, True, 1, False), 4),
        ]
        for (failed, blocked, invalid, bal), rc in cases:
            with self.subTest(failed=failed, blocked=blocked, invalid=invalid, balance_ok=bal):
                self.assertEqual(s.decide_exit({"prune_failed": failed, "prune_blocked": blocked}, bal, invalid), rc)

    def test_change_plus_prune_failed_exits_4_not_1(self):
        # regression: the ghost left by a failed DELETE broke the balance check, which exited 1 and hid exit 4
        sure = KeyedSure()
        rc, summary, err = self.run_sync(sure, [REC], self.ghost(sure, "gone", fail=500), balances=("150.00", "0.00"), prune=True)
        self.assertEqual((rc, summary["ok"], summary["created"], summary["prune_failed"]), (4, False, 1, 1))
        self.assertIn("next run retries", err)
        self.assertIn("mismatch", err)  # the ghost explains it; still named under 4, never dropped
        self.assertIs(summary["balance_ok"], False)

    def test_change_plus_prune_blocked_exits_3_with_hint(self):
        sure = KeyedSure()
        known = {**self.ghost(sure, "g1"), **self.ghost(sure, "g2")}
        rc, summary, err = self.run_sync(sure, [REC], known, balances=("170.00", "0.00"), prune=True)
        self.assertEqual((rc, summary["ok"], summary["prune_blocked"], summary["created"]), (3, False, True, 1))
        self.assertIn("--force-prune", err)

    def test_fast_path_prune_failed_is_not_ok(self):
        # regression: the fast path printed "ok": true while exiting 4
        sure = KeyedSure()
        rec_item = s.normalize_record(REC, META)
        sure.tx["trec1"] = dict(rec_item["payload"])
        known = {
            "rec1": {"sure_tx_id": "trec1", "account_id": rec_item["account_id"], "fingerprint": rec_item["fingerprint"]},
            **self.ghost(sure, "gone", fail=500),
        }
        rc, summary, _ = self.run_sync(sure, [REC], known, prune=True)
        self.assertEqual((rc, summary["ok"], summary["unchanged"], summary["fast_path_no_changes"]), (4, False, 1, True))

    def test_empty_feishu_read_blocks_prune_even_with_force_exits_3(self):
        for label, records in (
            ("empty table", []),
            ("only auto and zero rows", [auto_row("a1"), row("z1", 收支=0)]),
            ("only invalid rows", [row("bad1", 收支="abc")]),
        ):
            with self.subTest(label):
                sure = KeyedSure()
                known = self.ghost(sure, "gone")
                rc, summary, err = self.run_sync(sure, records, known, prune=True, force=True)
                self.assertEqual((rc, summary["ok"], summary["prune_blocked"], summary["pruned"]), (3, False, True, 0))
                self.assertEqual(list(sure.tx), ["xgone"])
                self.assertIn("--force-prune does not override", err)
                if label == "only invalid rows":
                    self.assertIn("bad1", err)
                    self.assertNotIn("memo-x", err)

    def test_finalize_retries_until_balances_match(self):
        sure = KeyedSure()
        with self.assertRaisesRegex(RuntimeError, "finalize failed"):
            self.run_sync(sure, [REC], balances=None)
        for balances, expected in [(("0", "0"), 1), (("0", "0"), 1), (("120", "0"), 0)]:
            self.assertTrue(self.saved["pending_finalize"])
            rc, summary, _ = self.run_sync(sure, [REC], state=self.saved, balances=balances)
            self.assertEqual((rc, summary["unchanged"], self.modes), (expected, 1, ["finalize"]))
        self.assertFalse(self.saved.get("pending_finalize"))
        self.run_sync(sure, [REC], state=self.saved)
        self.assertEqual(self.modes, [])

    def test_balance_mismatch_exits_1(self):
        rc, summary, err = self.run_sync(KeyedSure(), [REC], balances=("100.00", "0.00"))
        self.assertEqual((rc, summary["ok"]), (1, False))
        self.assertIs(summary["balance_ok"], False)
        self.assertIn("mismatch", err)

    def test_clean_run_exits_0(self):
        rc, summary, err = self.run_sync(KeyedSure(), [REC])
        self.assertEqual((rc, summary["ok"], summary["created"], err), (0, True, 1, ""))


class BootstrapOnceTest(RunSyncHarness):
    def test_stale_key_bootstraps_once_in_place(self):
        # regression: the 401 retry re-ran the whole sync recursively and could bootstrap up to three times
        sure = KeyedSure(valid="k2")
        rc, summary, _ = self.run_sync(sure, [REC], key="k")
        self.assertEqual(self.modes, ["bootstrap", "finalize"])
        self.assertEqual((rc, summary["ran_bootstrap"], summary["created"]), (0, True, 1))
        self.assertEqual(len(sure.tx), 1)

    def test_key_still_rejected_raises_after_one_bootstrap(self):
        with self.assertRaises(s.SureApiError):
            self.run_sync(KeyedSure(valid="never"), [REC], key="k")
        self.assertEqual(self.modes, ["bootstrap"])

    def test_full_bootstrap_401_raises_without_rebootstrap(self):
        with self.assertRaises(s.SureApiError):
            self.run_sync(KeyedSure(valid="never"), [REC], full=True)
        self.assertEqual(self.modes, ["bootstrap"])

    def test_full_bootstrap_runs_once(self):
        rc, _, _ = self.run_sync(KeyedSure(), [REC], full=True)
        self.assertEqual((rc, self.modes), (0, ["bootstrap", "finalize"]))

    def test_mid_run_401_keeps_create_and_finalizes(self):
        # regression: create landed, prune hit 401, the retry reset stats to zero and took the fast path without finalize
        sure = KeyedSure()
        known = self.ghost(sure, "gone", fail=401)
        tx = known["gone"]["sure_tx_id"]
        rc, summary, _ = self.run_sync(sure, [REC], known, prune=True, on_boot=lambda: sure.fail.__setitem__(("DELETE", tx), 500))
        self.assertEqual(self.modes, ["bootstrap", "finalize"])
        self.assertEqual((summary["ran_finalize"], summary["fast_path_no_changes"]), (True, False))
        self.assertEqual((rc, summary["ok"], summary["created"], summary["unchanged"], summary["prune_failed"]), (4, False, 1, 0, 1))

    def test_mid_prune_401_keeps_pruned_count(self):
        sure = KeyedSure()
        known = {**self.ghost(sure, "g1"), **self.ghost(sure, "g2", fail=401)}
        rc, summary, _ = self.run_sync(sure, [REC], known, prune=True, force=True, on_boot=lambda: sure.fail.clear())
        self.assertEqual(self.modes, ["bootstrap", "finalize"])
        self.assertEqual((rc, summary["ok"], summary["created"], summary["unchanged"], summary["pruned"], summary["prune_stale"]), (0, True, 1, 0, 2, 2))
        self.assertEqual(len(sure.tx), 1)


class SummaryTest(RunSyncHarness):
    COUNTERS = {"created", "updated", "unchanged", "recovered", "pruned", "prune_blocked", "prune_stale", "prune_failed"}

    def test_both_paths_carry_the_same_counters(self):
        # regression: the fast-path summary had no recovered key
        _, fast, _ = self.run_sync(KeyedSure(), [])
        _, slow, _ = self.run_sync(KeyedSure(), [REC])
        self.assertEqual((fast["fast_path_no_changes"], slow["fast_path_no_changes"]), (True, False))
        self.assertLessEqual(self.COUNTERS, set(fast))
        self.assertLessEqual(self.COUNTERS, set(slow))
        self.assertEqual((fast["balance_ok"], slow["balance_ok"]), (None, True))  # the fast path reconciles nothing

    def test_recovered_only_run_still_finalizes(self):
        sure = KeyedSure()
        sure.tx["t7"] = {"account_id": "A1", "source": "feishu_ledger", "external_id": "rec1"}  # a lost POST already landed
        rc, summary, _ = self.run_sync(sure, [REC])
        self.assertEqual((rc, summary["recovered"], summary["created"], self.modes), (0, 1, 0, ["finalize"]))
        self.assertEqual(list(sure.tx), ["t7"])


class NormalizeTest(unittest.TestCase):
    def test_payload_is_idempotent_on_sure(self):
        # Sure dedupes POSTs on (account, source, external_id); dropping either field reopens duplicates
        meta = {"accounts": {"生意": "A1", "生活": "A2"}, "categories": {"项目收入": "c1"}, "tags": {"快捷指令": "g1"}}
        rec = {"record_id": "rec1", "fields": {"账本": "生意", "时间": 1796000000000, "收支": 120, "分类": "项目收入", "来源": "快捷指令"}}
        p = s.normalize_record(rec, meta)["payload"]
        self.assertEqual((p["external_id"], p["source"], p["account_id"]), ("rec1", "feishu_ledger", "A1"))

    def test_client_records_status(self):
        class R(Resp):
            status = 200
        with mock.patch.object(sure_api.urllib.request, "urlopen", return_value=R({"id": "t9"})):
            c = s.SureApiClient("http://x", "k")
            self.assertEqual(c.request("POST", "/p", {}), {"id": "t9"})
            self.assertEqual(c.last_status, 200)

    def test_client_resets_status_on_error(self):
        # regression: a failed request kept the previous call's 200, which could fake an idempotent hit
        c = s.SureApiClient("http://x", "k")
        c.last_status = 200
        with mock.patch.object(sure_api.urllib.request, "urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(urllib.error.URLError):
                c.request("POST", "/p", {})
        self.assertEqual(c.last_status, 0)


class SureErrorTest(unittest.TestCase):
    def test_error_output_excludes_response_and_rails_stderr(self):
        memo = "private-memo-sentinel"
        err = urllib.error.HTTPError("http://x/p", 422, memo, {}, io.BytesIO(memo.encode()))
        done = subprocess.CompletedProcess([], 1, stdout=memo, stderr=memo)
        env = {"SURE_ADMIN_EMAIL": "admin@example.invalid", "SURE_ADMIN_PASSWORD": "dummy"}
        out = io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(out),
              mock.patch.object(sure_api.urllib.request, "urlopen", side_effect=err),
              mock.patch.object(sure_api.subprocess, "run", return_value=done)):
            with self.assertRaisesRegex(s.SureApiError, "POST /p HTTP 422") as api:
                s.SureApiClient("http://x", "k").request("POST", "/p", {})
            with self.assertRaisesRegex(RuntimeError, "rc=1") as rails:
                sure_api.run_rails_bootstrap(env, "finalize", "2026-05-01")
        self.assertNotIn(memo, out.getvalue() + str(api.exception) + str(rails.exception))

    def test_status_comes_from_http_code_not_body(self):
        # regression: is_http substring-matched the message, so a body quoting "HTTP 404:" looked like a 404
        err = urllib.error.HTTPError("http://x/api", 500, "boom", {}, io.BytesIO(b"upstream said HTTP 404: gone"))
        with mock.patch.object(sure_api.urllib.request, "urlopen", side_effect=err):
            c = s.SureApiClient("http://x", "k")
            with self.assertRaises(s.SureApiError) as cm:
                s.delete_tx(c, "t1")
        self.assertEqual(cm.exception.status, 500)
        self.assertFalse(s.is_http(RuntimeError("Sure API DELETE /x HTTP 404: x"), 404))
        self.assertTrue(s.is_http(s.SureApiError(404, "x"), 404))


class SureEnvTest(unittest.TestCase):
    CASES = [  # (env line, value sure-ctl.sh and compose read)
        ("SURE_LAN_BIND=192.168.1.100 # home", "192.168.1.100"),
        ("SURE_LAN_BIND= # off", ""),
        ("SURE_LAN_BIND=# off", ""),
        ('SURE_LAN_BIND="192.168.1.100" # lan', "192.168.1.100"),
        ("SURE_LAN_BIND='192.168.1.100'", "192.168.1.100"),
        ('SURE_SECRET="pa # ss"', "pa # ss"),
        ("SURE_SECRET='pa # ss'", "pa # ss"),
        ("SURE_SECRET=pa#ss", "pa#ss"),
        ('SURE_SECRET="pa#ss" # note "x"', "pa#ss"),
        ("SURE_SECRET='pa\"ss'", 'pa"ss'),
        ("SURE_PORT=3000   # web", "3000"),
    ]

    def test_round_trip_is_lossless(self):
        # regression: a trailing # comment was kept and save_sure_env wrote it inside quotes, breaking sure-ctl
        for line, want in self.CASES:
            key = line.split("=", 1)[0]
            with self.subTest(line=line), tempfile.TemporaryDirectory() as d:
                path = Path(d) / "sure-ledger.env"
                path.write_text(line + "\n", encoding="utf-8")
                with mock.patch.object(config, "SURE_ENV_FILE", path):
                    first = s.ensure_sure_env()  # fills defaults, so it rewrites the file
                    written = path.read_text(encoding="utf-8")
                    second = s.ensure_sure_env()
                self.assertEqual(first[key], want)
                self.assertIn(f'{key}="{want}"\n', written)
                self.assertEqual(second, first)
                self.assertEqual(path.read_text(encoding="utf-8"), written)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class AmountTest(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(s.parse_amount("-38.90"), Decimal("-38.90"))
        self.assertEqual(s.parse_amount(55), Decimal("55.00"))

    def test_rejects(self):
        for bad in (None, "", True, "abc", "1.005", "NaN", "Infinity"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                s.parse_amount(bad)


NOV = int(dt.datetime(2026, 11, 1, 12, tzinfo=s.TZ).timestamp() * 1000)


def auto_row(rid, **over):
    f = {"账本": "生活", "分类": "生意结余", "来源": "自动联动", "事件": "2026/11 生意净结余（自动联动）", "时间": NOV, "收支": 0}
    f.update(over)
    return {"record_id": rid, "fields": f}


class StrictAutoTransferTest(RunSyncHarness):
    """A 自动联动 row that needs review stops the run before bootstrap or any Sure write, as GAS refuses it."""

    BAD = {
        "title month differs from 时间": auto_row("m1", 事件="2026/10 生意净结余（自动联动）"),
        "title without the suffix": auto_row("m2", 事件="2026/11 生意净结余"),
        "月份 formula disagrees": auto_row("m3", 月份="2026/12"),
        "missing 时间": auto_row("m4", 时间=None),
        "transfer title, manual source": auto_row("s1", 来源="手工"),
        "identity only matches after strip": auto_row("s2", 来源=" 自动联动 "),
        "padded 账本 with the transfer title": auto_row("s3", 账本=" 生活"),
    }

    def test_well_formed_row_is_skipped(self):
        rc, summary, err = self.run_sync(KeyedSure(), [REC, auto_row("a1", 收支=120)])
        self.assertEqual((rc, summary["skipped_auto_transfers"], summary["created"], err), (0, 1, 1, ""))

    def test_row_needing_review_exits_5_before_any_write_or_prune(self):
        self.assertEqual(s.AUTO_REVIEW_EXIT, 5)
        for why, bad in self.BAD.items():
            with self.subTest(why):
                sure = KeyedSure()
                known = self.ghost(sure, "gone")  # a stale mapping that --prune --force-prune would delete
                rc, summary, err = self.run_sync(sure, [REC, bad], known, prune=True, force=True, full=True)
                self.assertEqual((rc, summary["ok"], summary["auto_transfer_review"]), (5, False, 1))
                self.assertEqual(summary["record_ids"], [bad["record_id"]])
                self.assertEqual(set(summary), {"ok", "auto_transfer_review", "record_ids", "feishu_total_read"})  # no amounts
                self.assertNotIn("Traceback", err)
                self.assertIn(bad["record_id"], err)
                self.assertNotIn("生意净结余", err + json.dumps(summary, ensure_ascii=False))  # record_id only
                self.assertEqual((list(sure.tx), self.modes), (["xgone"], []))  # no create, no prune, no bootstrap

    def test_every_row_needing_review_is_named_in_read_order(self):
        bad = list(self.BAD.values())
        ids = [b["record_id"] for b in bad]
        self.assertEqual(s.auto_transfers_needing_review([REC, auto_row("a1"), *bad]), ids)
        rc, summary, err = self.run_sync(KeyedSure(), [REC, *bad])
        self.assertEqual((rc, summary["auto_transfer_review"]), (5, len(bad)))
        self.assertEqual(summary["record_ids"], ids)
        self.assertIn(",".join(ids), err)

    def test_check_matches_skip_rule(self):
        s.check_auto_transfers([REC, auto_row("a1"), auto_row("a2", 时间=NOV + 86400000)])  # does not raise
        for why, bad in self.BAD.items():
            with self.subTest(why), self.assertRaises(ValueError) as cm:  # AutoTransferReview is a ValueError
                s.check_auto_transfers([bad])
            self.assertEqual(cm.exception.record_ids, [bad["record_id"]])

    def test_auto_review_outranks_every_other_exit(self):
        sure = KeyedSure()
        known = self.ghost(sure, "g1", fail=500)  # a failing delete would be exit 4
        records = [REC, row("bad1", 收支="abc"), auto_row("m1", 月份="2026/12")]  # plus an invalid row (2)
        rc, summary, _ = self.run_sync(sure, records, known, balances=("1.00", "0.00"), prune=True, force=True)
        self.assertEqual((rc, summary["record_ids"]), (5, ["m1"]))
        self.assertEqual((list(sure.tx), self.modes), (["xg1"], []))


def row(rid, **over):
    f = {"账本": "生意", "时间": REC["fields"]["时间"], "收支": 5, "分类": "项目收入", "来源": "快捷指令", "事件": "memo-x"}
    f.update(over)
    return {"record_id": rid, "fields": f}


class InvalidRecordTest(RunSyncHarness):
    """Rows normalize_record cannot map make the run exit 2, named by record_id only; zero amounts are not invalid."""

    def test_prune_removes_zeroed_and_automatic_rows(self):
        for excluded in (row("r2", 收支=0), auto_row("r2", 收支=120)):
            with self.subTest(excluded=excluded):
                sure = KeyedSure()
                self.assertEqual(self.run_sync(sure, [REC, row("r2")], balances=("125", "0"))[0], 0)
                rc, summary, _ = self.run_sync(sure, [REC, excluded], state=self.saved, prune=True)
                self.assertEqual((rc, summary["pruned"]), (0, 1))
                self.assertIs(summary["balance_ok"], True)
                self.assertEqual([(t["external_id"], t["amount"]) for t in sure.tx.values()], [("rec1", 120)])
                self.assertNotIn("r2", self.saved["records"])

    def test_prune_refuses_to_remove_only_zeroed_row(self):
        sure = KeyedSure()
        self.assertEqual(self.run_sync(sure, [REC])[0], 0)
        before = dict(sure.tx)
        rc, summary, _ = self.run_sync(sure, [row("rec1", 收支=0)], state=self.saved, prune=True)
        self.assertEqual((rc, summary["prune_blocked"], summary["pruned"]), (3, True, 0))
        self.assertEqual(sure.tx, before)

    def test_prune_keeps_present_invalid_record(self):
        sure = KeyedSure()
        self.assertEqual(self.run_sync(sure, [REC, row("r2")], balances=("125", "0"))[0], 0)
        before = dict(sure.tx)
        rc, summary, _ = self.run_sync(sure, [REC, row("r2", 时间=None)], state=self.saved, prune=True)
        self.assertEqual((rc, summary["pruned"], summary["skipped_invalid"]), (2, 0, 1))
        self.assertEqual(sure.tx, before)

    def test_zero_requires_valid_book_and_time(self):
        bad = [row("a", 收支=0, 账本="其他"), row("b", 收支=0, 时间=None), row("c", 收支=0, 时间=1e20)]
        rc, summary, _ = self.run_sync(KeyedSure(), [REC, *bad])
        self.assertEqual((rc, summary["skipped_invalid"], summary["skipped_zero_amount"]), (2, 3, 0))

    def test_amount_bounds_and_syntax(self):
        values = [1e26, "1e2", "+5", "90071992547409.92"]
        for value in values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                s.parse_amount(value)
        rc, summary, _ = self.run_sync(KeyedSure(), [REC] + [row(str(i), 收支=v) for i, v in enumerate(values)])
        self.assertEqual((rc, summary["skipped_invalid"]), (2, len(values)))

    def test_bad_timestamps_and_null_fields_are_isolated(self):
        bad = [row(str(i), 时间=v) for i, v in enumerate((1e20, float("nan"), float("inf"), True, 10**400))]
        bad.append({"record_id": "empty", "fields": None})
        rc, summary, _ = self.run_sync(KeyedSure(), [REC, *bad])
        self.assertEqual((rc, summary["skipped_invalid"], summary["created"]), (2, len(bad), 1))

    def test_invalid_rows_exit_2_naming_only_record_ids(self):
        bad = [row("bad1", 收支="1.005"), row("bad2", 账本="其他"), row("bad3", 时间=None)]
        rc, summary, err = self.run_sync(KeyedSure(), [REC, *bad])
        self.assertEqual((rc, summary["ok"], summary["skipped_invalid"], summary["created"]), (2, False, 3, 1))
        self.assertIn("bad1,bad2,bad3", err)
        for leak in ("memo-x", "1.005", "其他", "项目收入", "120"):
            self.assertNotIn(leak, err)

    def test_balance_mismatch_outranks_invalid(self):
        # regression: exit 2 hid a real mismatch, and stderr said nothing about the balance
        rc, summary, err = self.run_sync(KeyedSure(), [REC, row("bad1", 收支="abc")], balances=("100.00", "0.00"))
        self.assertEqual((rc, summary["ok"], summary["balance_ok"], summary["skipped_invalid"]), (1, False, False, 1))
        self.assertIn("mismatch", err)
        self.assertIn("bad1", err)

    def test_zero_amount_is_not_invalid(self):
        rc, summary, err = self.run_sync(KeyedSure(), [REC, row("z1", 收支=0), row("z2", 收支="0.00")])
        self.assertEqual((rc, summary["skipped_invalid"], summary["skipped_zero_amount"], err), (0, 0, 2, ""))

    def test_fast_path_invalid_exits_2(self):
        rc, summary, err = self.run_sync(KeyedSure(), [row("bad1", 收支="abc")])
        self.assertEqual((rc, summary["ok"], summary["fast_path_no_changes"], summary["skipped_invalid"]), (2, False, True, 1))
        self.assertIn("bad1", err)

    def test_prune_blocked_outranks_invalid(self):
        sure = KeyedSure()
        known = {**self.ghost(sure, "g1"), **self.ghost(sure, "g2")}
        rc, _, err = self.run_sync(sure, [REC, row("bad1", 收支="abc")], known, balances=("170.00", "0.00"), prune=True)
        self.assertEqual(rc, 3)
        self.assertIn("--force-prune", err)
        self.assertIn("bad1", err)


class RailsBootstrapTest(unittest.TestCase):
    def test_admin_password_never_in_argv(self):
        secret = "pw-" + "q" * 16  # synthetic
        env_map = {"SURE_ADMIN_EMAIL": "admin@example.invalid", "SURE_ADMIN_PASSWORD": secret}
        done = subprocess.CompletedProcess([], 0, stdout='noise\nSURE_BOOTSTRAP_JSON:{"ok": 1}\n', stderr="")
        with mock.patch.object(sure_api.subprocess, "run", return_value=done) as run:
            self.assertEqual(sure_api.run_rails_bootstrap(env_map, "finalize", "2026-05-01"), {"ok": 1})
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertFalse([a for a in argv if secret in a])
        i = argv.index("SURE_ADMIN_PASSWORD")
        self.assertEqual(argv[i - 1], "-e")
        self.assertEqual(kwargs["env"]["SURE_ADMIN_PASSWORD"], secret)
        self.assertEqual(kwargs["env"].get("PATH"), os.environ.get("PATH"))  # docker is still found
        self.assertNotIn(secret, kwargs["input"])


class ExitTableDocTest(unittest.TestCase):
    """The exit code table in sure-mirror/README.md lists every code in the priority order the code applies."""

    def test_readme_table_matches_code(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        codes = [int(c) for c in re.findall(r"^\s*\| `(\d+)` \|", readme, re.M)]
        self.assertEqual(codes, [64, 5, 4, 3, 1, 2, 0])
        self.assertEqual(s.USAGE_EXIT, codes[0])  # the command line is refused before anything runs (CliExitTest)
        self.assertEqual(s.AUTO_REVIEW_EXIT, codes[1])  # decided before any Sure call (StrictAutoTransferTest)
        hit = {4: {"prune_failed": 1}, 3: {"prune_blocked": True}, 2: {"invalid": 1}, 1: {"balance_ok": False}}

        def rc(*codes_hit):
            a = {"prune_failed": 0, "prune_blocked": False, "invalid": 0, "balance_ok": True}
            for c in codes_hit:
                a.update(hit[c])
            stats = {"prune_failed": a["prune_failed"], "prune_blocked": a["prune_blocked"]}
            return s.decide_exit(stats, a["balance_ok"], a["invalid"])

        self.assertEqual(rc(), codes[-1])
        ranked = codes[2:-1]
        for i, hi in enumerate(ranked):
            self.assertEqual(rc(hi), hi)
            for lo in ranked[i + 1:]:
                with self.subTest(hi=hi, lo=lo):
                    self.assertEqual(rc(hi, lo), hi)


SYNC_PY = Path(__file__).resolve().parents[1] / "sync_feishu_to_sure.py"


class CliExitTest(unittest.TestCase):
    """The real entry point under a throwaway HOME and a snapshot: no network, no Docker, no real config."""

    def cli(self, records, *extra):
        with tempfile.TemporaryDirectory() as home:
            snap = Path(home) / "snap.json"
            snap.write_text(json.dumps({"records": records}, ensure_ascii=False), encoding="utf-8")
            return subprocess.run([sys.executable, str(SYNC_PY), "--from-snapshot", str(snap), *extra], env={**os.environ, "HOME": home},
                                  capture_output=True, text=True, timeout=60, check=False)

    def test_auto_review_exits_5_with_json_and_no_traceback(self):
        p = self.cli([REC, auto_row("m1", 事件="2026/10 生意净结余（自动联动）")])
        self.assertEqual(p.returncode, 5)
        self.assertEqual(json.loads(p.stdout), {"ok": False, "auto_transfer_review": 1, "record_ids": ["m1"], "feishu_total_read": 2})
        self.assertEqual(p.stdout, json.dumps(json.loads(p.stdout), ensure_ascii=False, indent=2) + "\n")  # same format as other summaries
        self.assertNotIn("Traceback", p.stderr)
        self.assertIn("m1", p.stderr)

    def test_bad_argument_exits_64_not_2(self):
        p = self.cli([REC], "--no-such-flag")
        self.assertEqual((p.returncode, p.stdout), (64, ""))
        self.assertIn("unrecognized arguments", p.stderr)

    def test_snapshot_with_prune_rejected_exits_64(self):
        for flags in (("--prune",), ("--force-prune",), ("--prune", "--force-prune")):
            with self.subTest(flags=flags):
                p = self.cli([REC], *flags)
                self.assertEqual((p.returncode, p.stdout), (64, ""))
                self.assertIn("cannot be combined with --from-snapshot", p.stderr)
        with tempfile.TemporaryDirectory() as home:
            p = subprocess.run([sys.executable, str(SYNC_PY), "--from-snapshot", "", "--prune"],
                               env={**os.environ, "HOME": home}, capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual((p.returncode, p.stdout), (64, ""))
            self.assertIn("cannot be combined with --from-snapshot", p.stderr)
        with self.assertRaisesRegex(ValueError, "cannot be combined with --from-snapshot"):
            s._run_sync(argparse.Namespace(from_snapshot="", prune=True, force_prune=False, full_bootstrap=False))

    def test_unhandled_error_exits_1(self):
        p = self.cli([REC, REC])  # duplicate record_id: the read is refused before anything else
        self.assertEqual((p.returncode, p.stdout), (1, ""))
        self.assertIn("duplicate record_id", p.stderr)


if __name__ == "__main__":
    unittest.main()
