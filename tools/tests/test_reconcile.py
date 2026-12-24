"""tools/ledger-reconcile.py: config loading, read-only client, shared ledger cases, private snapshot. No network.

Run: python3 -m unittest discover -s tools/tests -v
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ledger_reconcile", ROOT / "tools" / "ledger-reconcile.py")
r = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r)
CASES = json.loads((ROOT / "testdata" / "ledger-cases.json").read_text(encoding="utf-8"))


def cents(y):
    return None if y is None else int(Decimal(y) * 100)


def offline_client():
    c = r.Client.__new__(r.Client)  # skip __init__: it reads config and fetches a token
    c.prefix = "/bitable/v1/apps/app_example/tables/tbl_example"
    c.token = "t"
    return c


class ConfigLoadTest(unittest.TestCase):
    def test_loads_from_env_vars(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = r.load_feishu_config(
                config_path=Path(d) / "missing.json",
                env={
                    "FEISHU_APP_ID": "app_demo",
                    "FEISHU_APP_SECRET": "sec_demo",
                    "FEISHU_APP_TOKEN": "tok_demo",
                    "FEISHU_TABLE_ID": "tbl_demo",
                },
            )
        self.assertEqual(cfg, {"app_id": "app_demo", "app_secret": "sec_demo", "app_token": "tok_demo", "table_id": "tbl_demo"})

    def test_loads_from_nested_and_flat_json_with_env_override(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "feishu.json"
            p.write_text(json.dumps({
                "app_id": "file_app",
                "app_secret": "file_sec",
                "unified": {"app_token": "file_tok", "table_id": "file_tbl"},
            }), encoding="utf-8")
            cfg = r.load_feishu_config(config_path=p, env={"FEISHU_TABLE_ID": "env_tbl"})
            self.assertEqual(cfg["table_id"], "env_tbl")
            self.assertEqual(cfg["app_token"], "file_tok")

            p.write_text(json.dumps({
                "app_id": "flat_app",
                "app_secret": "flat_sec",
                "app_token": "flat_tok",
                "table_id": "flat_tbl",
            }), encoding="utf-8")
            cfg2 = r.load_feishu_config(config_path=p, env={})
            self.assertEqual(cfg2["table_id"], "flat_tbl")

    def test_rejects_missing_or_placeholder_config(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ValueError, "FEISHU_APP_ID"):
                r.load_feishu_config(config_path=Path(d) / "missing.json", env={})
            with self.assertRaisesRegex(ValueError, "app_id"):
                r.load_feishu_config(
                    config_path=Path(d) / "missing.json",
                    env={
                        "FEISHU_APP_ID": "YOUR_FEISHU_APP_ID",
                        "FEISHU_APP_SECRET": "sec_demo",
                        "FEISHU_APP_TOKEN": "tok_demo",
                        "FEISHU_TABLE_ID": "tbl_demo",
                    },
                )

    def test_expected_table_id_guard(self):
        with tempfile.TemporaryDirectory() as d:
            env = {
                "FEISHU_APP_ID": "a", "FEISHU_APP_SECRET": "s",
                "FEISHU_APP_TOKEN": "t", "FEISHU_TABLE_ID": "tbl_actual",
                "FEISHU_EXPECTED_TABLE_ID": "tbl_other",
            }
            with self.assertRaisesRegex(ValueError, "FEISHU_EXPECTED_TABLE_ID"):
                r.load_feishu_config(config_path=Path(d) / "missing.json", env=env)


class ReadOnlyClientTest(unittest.TestCase):
    def test_write_methods_rejected_before_network(self):
        c = offline_client()
        rec = c.prefix + "/records/rec1"
        refused = [("PUT", rec), ("PATCH", rec), ("DELETE", rec), ("POST", c.prefix + "/records"),
                   ("POST", c.prefix + "/records/batch_create"), ("POST", c.prefix + "/records/batch_update"),
                   ("POST", c.prefix + "/records/search"), ("POST", "/auth/v3/app_access_token/internal"),
                   ("GET", r.AUTH_PATH), ("GET", "/bitable/v1/apps/other/tables/x/records"),
                   ("GET", c.prefix + "x/records"), ("get", rec)]
        with mock.patch.object(r.urllib.request, "urlopen", side_effect=AssertionError("network")) as op:
            for method, path in refused:
                with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                    c.request(method, path, {"fields": {}})
        op.assert_not_called()

    def test_reads_and_token_auth_allowed(self):
        c = offline_client()
        res = mock.MagicMock()
        res.__enter__.return_value.read.return_value = b'{"code":0,"data":{}}'
        with mock.patch.object(r.urllib.request, "urlopen", return_value=res) as op:
            c.request("GET", c.prefix + "/records?page_size=500")
            c.request("GET", c.prefix)
            c.request("POST", r.AUTH_PATH, {"app_id": "x"})
        self.assertEqual([call.args[0].get_method() for call in op.call_args_list], ["GET", "GET", "POST"])

    def test_runs_through_a_symlink(self):
        # deploy may link ~/.local/bin/ledger-reconcile.py -> repo; common/ must still resolve from the repo
        import os, subprocess
        with tempfile.TemporaryDirectory() as d:
            link = Path(d) / "ledger-reconcile.py"
            link.symlink_to(ROOT / "tools" / "ledger-reconcile.py")
            out = subprocess.run([sys.executable, str(link), "--help"], capture_output=True, text=True, cwd=d,
                                 env={**os.environ, "HOME": d, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("--snapshot", out.stdout)
        self.assertNotIn("--apply", out.stdout)

    def test_apply_flag_is_gone(self):
        with mock.patch.object(sys, "argv", ["ledger-reconcile.py", "--apply"]), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            r.main()
        self.assertEqual(cm.exception.code, 2)


class SharedCasesTest(unittest.TestCase):
    def test_plans(self):
        for c in CASES["plans"]:
            with self.subTest(c["why"]):
                if c.get("error"):
                    self.assertRaises(ValueError, r.plan, c["records"])
                    continue
                got = r.plan(c["records"])
                self.assertEqual([{"month": x["month"], "record_id": x["record_id"], "before": cents(x["before"]),
                                   "after": cents(x["after"])} for x in got], c["expect"])
                self.assertEqual([x["action"] for x in got], ["update" if x["record_id"] else "create" for x in c["expect"]])

    def test_auto_rows(self):
        for c in CASES["auto"]:
            with self.subTest(c["why"]):
                if c["expect"] in ("malformed", "ambiguous"):
                    self.assertRaises(ValueError, r.plan, [c["record"]])
                else:
                    r.plan([c["record"]])


class FakeClient:
    prefix = "/p"

    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def listing(self, kind, **params):
        self.calls.append(("GET", kind))
        return {"records": self.rows, "fields": [{"field_id": "f1"}], "views": [{"view_id": "v1"}]}[kind]

    def request(self, method, path, body=None):
        self.calls.append((method, path))
        return {"data": {"view": {"view_id": "v1"}}}


class ExecuteTest(unittest.TestCase):
    def test_preview_only_reads_and_writes_no_snapshot(self):
        client = FakeClient(CASES["plans"][1]["records"])
        with tempfile.TemporaryDirectory() as d:
            res = r.execute(client, Path(d))
            self.assertFalse((Path(d) / "snapshots").exists())
        self.assertEqual(len(res["changes"]), 1)
        self.assertNotIn("snapshot", res)
        self.assertTrue(all(m == "GET" for m, _ in client.calls))

    def test_private_atomic_and_lock(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d)
            path, old, sentinel = state / "data", state / "data.tmp", state / "sentinel"
            sentinel.write_text("untouched")
            old.write_text("old")
            old.chmod(0o644)
            for symlink in (False, True):
                if symlink:
                    old.unlink()
                    old.symlink_to(sentinel)
                r.atomic(path, {"ok": True})
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(json.loads(path.read_text()), {"ok": True})
                self.assertEqual(sentinel.read_text(), "untouched")
            with self.assertRaises(TypeError):
                r.atomic(path, object())
            self.assertEqual(list(state.glob("data.*.tmp")), [])
            with mock.patch.object(sys, "argv", ["ledger-reconcile.py", "--state-dir", d]), \
                    mock.patch.object(r, "Client", return_value=FakeClient([])), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(r.main(), 0)
            self.assertEqual((state / "reconcile.lock").stat().st_mode & 0o777, 0o600)

    def test_snapshot_is_private(self):
        rows = CASES["plans"][1]["records"]
        client = FakeClient(rows)
        with tempfile.TemporaryDirectory() as d:
            res = r.execute(client, Path(d), snapshot=True)
            p = Path(res["snapshot"])
            self.assertEqual(p.parent, Path(d) / "snapshots")
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            saved = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(saved["records"], rows)
        self.assertEqual(saved["views"], [{"view_id": "v1"}])
        self.assertTrue(all(m == "GET" for m, _ in client.calls))

    def test_snapshot_kept_when_ledger_needs_review(self):
        bad = next(c for c in CASES["plans"] if c.get("error"))
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                r.execute(FakeClient(bad["records"]), Path(d), snapshot=True)
            self.assertEqual(len(list((Path(d) / "snapshots").iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
