"""Golden normalize_record output.

Production keeps one fingerprint per mirrored record; any byte change in a fingerprint re-PATCHes every record on the
next hourly run. Never regenerate FINGERPRINTS casually to make a test pass. If the payload changes on purpose, edit
the fixture intentionally and explain why in the commit.
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sync_feishu_to_sure as s  # noqa: E402

FIXTURE = json.loads(Path(__file__).with_name("golden_normalize.json").read_text(encoding="utf-8"))
FINGERPRINTS = {
    "g01": "99b5f932f484a9e1ff7eecb2565a9ecaf5f325e03324d210f1b1cf9f9fd120de",
    "g02": "b15c38fc06a2506916a7fc0a30c4d96607cad4e333d6503c9abbc8f62b601c9f",
    "g03": "ff6ae96f4f73795de0c8f90e81406df8828d8e101cc92affaa9945a4dfe8df50",
    "g04": "af6c38bc456d3e8fcd76d9ef8a86979bb3f67ce6e4f621e8cf12364979974ee0",
    "g05": "7ba3ee2aa791d15c95467e09f1f9e5bef0a9e7ebfa8e6bca79068a55818c2397",
    "g06": "31d853278a7af0d0d21d23f16bbe3dd576717a838f72b0477922b82da070bf76",
    "g07": "5bb2c98adda1c7755cf1fefa194eef7b16608abfac8579a9871bb5c038bc0679",
    "g08": "064c5eb215efaa63f027d5a6511ac7073d11c52096bf1e2627f005e77327d459",
    "g09": None,
    "g10": None,
    "g11": None,
    "g12": None,
    "g13": None,
}


def normalized(case):
    n = s.normalize_record(case["record"], FIXTURE["meta"])
    return None if n is None else {**n, "signed_amount": str(n["signed_amount"])}


class GoldenNormalizeTest(unittest.TestCase):
    def test_fingerprints_are_byte_identical(self):
        got = {}
        for case in FIXTURE["cases"]:
            n = normalized(case)
            got[case["record"]["record_id"]] = None if n is None else n["fingerprint"]
        self.assertEqual(got, FINGERPRINTS)

    def test_normalized_output(self):
        for case in FIXTURE["cases"]:
            with self.subTest(rid=case["record"]["record_id"], why=case["why"]):
                self.assertEqual(normalized(case), case["expected"])


if __name__ == "__main__":
    unittest.main()
