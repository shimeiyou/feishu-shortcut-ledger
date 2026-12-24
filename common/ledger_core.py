"""Ledger rules shared by the Sure sync and the reconcile preview; they mirror the ledger*_ helpers in apps-script/Code.gs.

Stdlib only, no I/O. Invalid input raises ValueError. testdata/ledger-cases.json pins the Python implementation
(common/tests/test_ledger_core.py, tools/tests/test_reconcile.py).
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal
import math
import re

TZ = dt.timezone(dt.timedelta(hours=8))  # Asia/Shanghai: UTC+8, no DST since 1991
MAX_CENTS = 2**53 - 1  # Number.MAX_SAFE_INTEGER, the bound ledgerCents_ enforces
AUTO_IDENTITY = ("生活", "生意结余", "自动联动")  # 账本, 分类, 来源 of a monthly transfer row; GAS writes it exactly
_AMOUNT = re.compile(r"(-?)(\d+)(?:\.(\d{1,2}))?", re.ASCII)
_AUTO_TITLE = re.compile(r"(\d{4}/\d{2}) 生意净结余（自动联动）", re.ASCII)


def text(v) -> str:
    if isinstance(v, list):
        return "".join(text(x) for x in v)
    if isinstance(v, dict):
        return text(v.get("text", v.get("value", v.get("name", ""))))
    return "" if v is None else str(v)


def cents(v) -> int:
    """Exact cents of a Feishu amount: an int, a float or a plain decimal string with at most two decimals."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ValueError("Missing or invalid amount")
    m = _AMOUNT.fullmatch(repr(v) if isinstance(v, float) else str(v))
    if not m:
        raise ValueError("Amount must be a finite number with at most 2 decimals")
    n = int(m[2]) * 100 + int((m[3] or "").ljust(2, "0"))
    if n > MAX_CENTS:
        raise ValueError("Amount out of range")
    return -n if m[1] else n


def amount(v) -> Decimal:
    """cents(v) as a Decimal with exactly two places."""
    return (Decimal(cents(v)) / 100).quantize(Decimal(".01"))


def local_time(ts) -> dt.datetime:
    """Convert epoch milliseconds to ledger time, raising ValueError for unusable dates."""
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        raise ValueError("Missing or invalid timestamp")
    try:
        if not math.isfinite(ts):
            raise ValueError
        return dt.datetime.fromtimestamp(ts / 1000, TZ)
    except (OverflowError, OSError, ValueError):
        raise ValueError("Timestamp out of range") from None


def month(fields: dict) -> str:
    """Asia/Shanghai yyyy/MM of 时间 (epoch ms). A non-empty 月份 formula must agree with it."""
    m = local_time(fields.get("时间")).strftime("%Y/%m")
    formula = text(fields.get("月份"))
    if formula and formula != m:
        raise ValueError("Month formula differs from timestamp")
    return m


def auto_month(record: dict) -> str | None:
    """yyyy/MM of a monthly 生意净结余 transfer row, None for every other row.

    Raises for a row with the transfer identity (账本/分类/来源) whose title or date is off, and for a 生活 row with the
    transfer title but not the identity. Both need a human; GAS refuses them the same way.
    """
    f = record.get("fields") or {}
    rid = record.get("record_id")
    title = _AUTO_TITLE.fullmatch(text(f.get("事件")))
    if (text(f.get("账本")), text(f.get("分类")), text(f.get("来源"))) != AUTO_IDENTITY:
        if title and text(f.get("账本")) == "生活":
            raise ValueError(f"Ambiguous automatic transfer identity: {rid}")
        return None
    try:
        ok = title is not None and month(f) == title[1]
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(f"Malformed automatic transfer: {rid}")
    return title[1]


def plan(rows: list[dict]) -> list[dict]:
    """Each month's 生意 net against its transfer row: [{month, record_id, before, after}] in cents, months sorted.

    record_id and before are None when the month has no transfer row yet. Raises on an invalid 生意 or 生活 amount or date and on
    a malformed, ambiguous or duplicate transfer row, so nothing is planned from a ledger that needs review.
    """
    nets: dict[str, int] = {}
    autos: dict[str, dict] = {}
    for r in rows:
        f = r.get("fields") or {}
        book = text(f.get("账本"))
        if book == "生活":
            month(f)
            cents(f.get("收支"))
        if book == "生意":
            m = month(f)
            nets[m] = nets.get(m, 0) + cents(f.get("收支"))
            if abs(nets[m]) > MAX_CENTS:
                raise ValueError("Monthly total out of range")
        m = auto_month(r)
        if m:
            if m in autos:
                raise ValueError(f"Duplicate automatic monthly transfer: {m}")
            autos[m] = r
    changes = []
    for m in sorted(set(nets) | set(autos)):
        r = autos.get(m)
        before = cents(r["fields"].get("收支")) if r else None
        after = nets.get(m, 0)
        if before != after:
            changes.append({"month": m, "record_id": r["record_id"] if r else None, "before": before, "after": after})
    return changes
