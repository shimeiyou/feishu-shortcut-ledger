"""common/ledger_core.py against testdata/ledger-cases.json.

Run: python3 -m unittest discover -s common/tests -v
"""
import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from common import ledger_core as core  # noqa: E402

CASES = json.loads((ROOT / "testdata" / "ledger-cases.json").read_text(encoding="utf-8"))
KIND = {"malformed": "Malformed", "ambiguous": "Ambiguous"}


class AmountTest(unittest.TestCase):
    def test_valid(self):
        for c in CASES["amounts"]["valid"]:
            with self.subTest(v=c["in"]):
                self.assertEqual(core.cents(c["in"]), c["cents"])
                self.assertEqual(core.amount(c["in"]), Decimal(c["cents"]) / 100)
                self.assertEqual(core.amount(c["in"]).as_tuple().exponent, -2)

    def test_invalid(self):
        for v in CASES["amounts"]["invalid"] + [float("nan"), float("inf"), 1e16, 1e-05]:
            with self.subTest(v=v), self.assertRaises(ValueError):
                core.cents(v)


class MonthTest(unittest.TestCase):
    def test_cases(self):
        for c in CASES["months"]:
            with self.subTest(c["why"]):
                if c.get("error"):
                    self.assertRaises(ValueError, core.month, c["fields"])
                else:
                    self.assertEqual(core.month(c["fields"]), c["month"])

    def test_out_of_range(self):
        for ts in (1e20, -1e20, float("nan"), float("inf")):
            with self.subTest(ts=ts), self.assertRaises(ValueError):
                core.month({"时间": ts})


class AutoTest(unittest.TestCase):
    def test_cases(self):
        for c in CASES["auto"]:
            with self.subTest(c["why"]):
                e = c["expect"]
                if e in KIND:
                    self.assertRaisesRegex(ValueError, KIND[e], core.auto_month, c["record"])
                    self.assertRaises(ValueError, core.plan, [c["record"]])
                else:
                    self.assertEqual(core.auto_month(c["record"]), e)
                    core.plan([c["record"]])

    def test_error_names_only_the_record(self):
        bad = next(c["record"] for c in CASES["auto"] if c["expect"] == "malformed")
        with self.assertRaises(ValueError) as cm:
            core.auto_month(bad)
        self.assertEqual(str(cm.exception), "Malformed automatic transfer: " + bad["record_id"])


class PlanTest(unittest.TestCase):
    def test_life_rows_require_valid_month_and_amount(self):
        case = next(c for c in CASES["plans"] if c["why"] == "invalid life amount")
        self.assertTrue(case["error"])
        life = case["records"][1]
        for changes in ({}, {"收支": 1, "时间": None}, {"收支": 1, "月份": "2026/10"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                core.plan([dict(life, fields={**life["fields"], **changes})])

    def test_cases(self):
        for c in CASES["plans"]:
            with self.subTest(c["why"]):
                if c.get("error"):
                    self.assertRaises(ValueError, core.plan, c["records"])
                else:
                    self.assertEqual(core.plan(c["records"]), c["expect"])


class TextTest(unittest.TestCase):
    def test_shapes(self):
        self.assertEqual(core.text(None), "")
        self.assertEqual(core.text([{"text": "a"}, {"value": ["b", {"name": "c"}]}, 1]), "abc1")
        self.assertEqual(core.text({"other": 1}), "")


if __name__ == "__main__":
    unittest.main()
