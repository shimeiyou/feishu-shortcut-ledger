"""Read-only Feishu Bitable adapter: cached tenant token, paginated GET, completeness check. Never writes Feishu."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request

import config


def _is_placeholder(val: object) -> bool:
    return not isinstance(val, str) or not val.strip() or val.strip().startswith("YOUR_")


def load_feishu_config(config_path: Path | None = None, env: dict[str, str] | None = None) -> dict[str, str]:
    """Load Feishu credentials from env vars and/or ~/.config/feishu-bookkeeping.json (env overrides file)."""
    path = config_path if config_path is not None else config.FEISHU_CONFIG
    environ = os.environ if env is None else env
    raw: dict = {}
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
    unified = raw.get("unified") if isinstance(raw.get("unified"), dict) else {}
    cfg = {
        "app_id": (environ.get("FEISHU_APP_ID") or raw.get("app_id") or "").strip(),
        "app_secret": (environ.get("FEISHU_APP_SECRET") or raw.get("app_secret") or "").strip(),
        "app_token": (environ.get("FEISHU_APP_TOKEN") or unified.get("app_token") or raw.get("app_token") or "").strip(),
        "table_id": (environ.get("FEISHU_TABLE_ID") or unified.get("table_id") or raw.get("table_id") or "").strip(),
    }
    missing = [k for k, v in cfg.items() if _is_placeholder(v)]
    if missing:
        raise RuntimeError(
            "Missing or placeholder Feishu config (" + ", ".join(missing) + "). "
            "Set FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_APP_TOKEN, FEISHU_TABLE_ID "
            "or configure ~/.config/feishu-bookkeeping.json (mode 0600)."
        )
    expected = (environ.get("FEISHU_EXPECTED_TABLE_ID") or "").strip()
    if expected and cfg["table_id"] != expected:
        raise RuntimeError("Configured unified table_id does not match FEISHU_EXPECTED_TABLE_ID")
    return cfg


def get_feishu_tenant_token(cfg: dict, force_refresh: bool = False) -> str:
    now = time.time()
    if not force_refresh and config.FEISHU_TOKEN_CACHE.exists():
        try:
            cached = json.loads(config.FEISHU_TOKEN_CACHE.read_text(encoding="utf-8"))
            if cached.get("app_id") == cfg["app_id"] and cached.get("token") and float(cached.get("expires_at", 0)) - now > 600:
                return str(cached["token"])
        except Exception:
            pass

    auth_req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": cfg["app_id"], "app_secret": cfg["app_secret"]}).encode(),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(auth_req, timeout=25) as res:
        auth_data = json.loads(res.read())
    if auth_data.get("code") != 0:
        raise RuntimeError(f"Feishu auth failed: code={auth_data.get('code')}")
    token = auth_data["tenant_access_token"]
    expire = int(auth_data.get("expire", 7200))
    config.atomic_write_0600(
        config.FEISHU_TOKEN_CACHE,
        json.dumps({"app_id": cfg["app_id"], "token": token, "expires_at": now + expire}),
    )
    return token


def check_complete(rows: list[dict], total: int | None, *, require_total: bool = False) -> None:
    """Refuse partial reads: a short or broken page must never look like deletions to --prune."""
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise RuntimeError("Feishu read returned a record that is not an object")
    if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
        raise RuntimeError("Feishu read returned an invalid total")
    rids = [r.get("record_id") for r in rows]
    if not all(isinstance(r, str) and r.strip() for r in rids):
        raise RuntimeError("Feishu read returned a record without record_id")
    if len(set(rids)) != len(rids):
        raise RuntimeError("Feishu read returned duplicate record_id")
    if total is None and require_total:
        raise RuntimeError("Feishu read did not report a total")
    if total is not None and len(rows) != total:
        raise RuntimeError(f"Feishu read incomplete: got {len(rows)} of {total}")


def fetch_feishu_records_readonly(snapshot_path: str | None = None) -> list[dict]:
    if snapshot_path:
        data = json.loads(Path(snapshot_path).expanduser().read_text(encoding="utf-8"))
        check_complete(data["records"], None)
        return data["records"]

    cfg = load_feishu_config()
    prefix = (
        f"https://open.feishu.cn/open-apis/bitable/v1/apps/"
        f"{urllib.parse.quote(cfg['app_token'], safe='')}/tables/"
        f"{urllib.parse.quote(cfg['table_id'], safe='')}/records"
    )

    for attempt in range(2):
        token = get_feishu_tenant_token(cfg, force_refresh=(attempt > 0))
        rows: list[dict] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        token_expired = False
        total: int | None = None

        while True:
            url = f"{prefix}?page_size=500"
            if page_token:
                url += "&page_token=" + urllib.parse.quote(page_token, safe="")
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=25) as res:
                    payload = json.loads(res.read())
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:
                    token_expired = True
                    break
                raise RuntimeError(f"Feishu read HTTP {e.code}") from None

            code = payload.get("code")
            if code in (99991663, 99991664, 99991661) and attempt == 0:
                token_expired = True
                break
            if code != 0:
                raise RuntimeError(f"Feishu read failed: code={code}")
            data = payload.get("data") or {}
            rows.extend(data.get("items") or [])
            t = data.get("total")
            if not (isinstance(t, int) and not isinstance(t, bool) and t >= 0):
                raise RuntimeError("Feishu read returned a missing or invalid total")
            if total is not None and t != total:
                raise RuntimeError(f"Feishu total changed between pages: {total} -> {t}")
            total = t
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token or page_token in seen_tokens:
                raise RuntimeError("Invalid pagination cursor from Feishu")
            seen_tokens.add(page_token)

        if not token_expired:
            check_complete(rows, total, require_total=True)
            return rows

    raise RuntimeError("Feishu read failed after token refresh")
