"""Sure adapter: the REST API client and the `bin/rails runner` bootstrap inside the web container."""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request

import config


def run_rails_bootstrap(env_map: dict[str, str], mode: str, opening_date: str) -> dict:
    cmd = [
        "docker",
        "compose",
        "-f",
        str(config.COMPOSE_FILE),
        "--env-file",
        str(config.SURE_ENV_FILE),
        "exec",
        "-T",
        "-e",
        f"SURE_MODE={mode}",
        "-e",
        f"SURE_OPENING_DATE={opening_date}",
        "-e",
        f"SURE_ADMIN_EMAIL={env_map['SURE_ADMIN_EMAIL']}",
        "-e",
        "SURE_ADMIN_PASSWORD",  # bare name: compose takes the value from env= below, never from argv
        "web",
        "bin/rails",
        "runner",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        input=config.BOOTSTRAP_RB.read_text(encoding="utf-8"),
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, "SURE_ADMIN_PASSWORD": env_map["SURE_ADMIN_PASSWORD"]},
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Sure rails bootstrap ({mode}) failed: rc={proc.returncode}\n{proc.stderr[-800:]}")
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("SURE_BOOTSTRAP_JSON:"):
            return json.loads(line.split("SURE_BOOTSTRAP_JSON:", 1)[1])
    raise RuntimeError("Sure bootstrap did not emit SURE_BOOTSTRAP_JSON")


class SureApiError(RuntimeError):
    """Sure API HTTP error; `status` is the HTTP code, so callers never parse the message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class SureApiClient:
    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.last_status = 0  # 201 created; 200 = Sure matched an existing (account, source, external_id)

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        self.last_status = 0  # never let a previous call's status describe this one
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "X-Api-Key": self.api_key,
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                self.last_status = res.status
                raw = res.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:300]
            raise SureApiError(e.code, f"Sure API {method} {path} HTTP {e.code}: {err_body}") from None
