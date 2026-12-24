"""Local paths, private 0600 files and the one parser for ~/.config/sure-ledger.env.

CLI for sure-ctl: `python3 config.py get KEY [--env-file PATH]` prints KEY's value, or nothing (exit 0) when KEY is
unset or the file is missing. A file that cannot be read is an error, never "unset".
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile


HOME = Path.home()
FEISHU_CONFIG = HOME / ".config/feishu-bookkeeping.json"
SURE_ENV_FILE = HOME / ".config/sure-ledger.env"
SURE_STATE_DIR = HOME / ".local/share/sure-ledger"
SURE_STATE_FILE = SURE_STATE_DIR / "sync-state.json"
FEISHU_TOKEN_CACHE = SURE_STATE_DIR / "feishu-token.json"


MIRROR_DIR = Path(__file__).resolve().parent
COMPOSE_FILE = MIRROR_DIR / "compose.yml"
BOOTSTRAP_RB = MIRROR_DIR / "bootstrap_sure.rb"


def atomic_write_0600(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(fd, 0o600)
            f.write(content)
            f.flush()
            os.fsync(fd)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def env_value(raw: str) -> str:
    """Value of a KEY=value env line, read like sure-ctl.sh and docker compose.

    A value in matching quotes is taken verbatim (a `#` inside stays) and a trailing `# comment`
    after the closing quote is dropped. Unquoted, `#` starts a comment only at the start or after
    whitespace, so `a#b` stays whole while `1.2.3.4 # home` and ` # off` lose the comment.
    """
    v = raw.strip()
    m = re.fullmatch(r"([\"'])(.*?)\1\s*(?:#.*)?", v)
    if m:
        return m.group(2)
    return re.sub(r"(?:^|\s)#.*", "", v).strip()


def read_env(path: Path) -> dict[str, str]:
    """Every KEY=value in an env file, each value read by env_value; the last line for a key wins. Missing file: {}."""
    env_map: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, val = line.split("=", 1)
            env_map[k.strip()] = env_value(val)  # last one wins, like docker compose
    return env_map


def ensure_sure_env() -> dict[str, str]:
    SURE_ENV_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    env_map = read_env(SURE_ENV_FILE)

    changed = False
    defaults = {
        "SECRET_KEY_BASE": lambda: secrets.token_hex(64),
        "POSTGRES_USER": lambda: "sure_user",
        "POSTGRES_PASSWORD": lambda: secrets.token_urlsafe(24),
        "POSTGRES_DB": lambda: "sure_production",
        "SURE_PORT": lambda: "3000",
        "SURE_ADMIN_EMAIL": lambda: "ledger@local.sure",
        "SURE_ADMIN_PASSWORD": lambda: "Sure-" + secrets.token_urlsafe(12),
    }
    for k, gen in defaults.items():
        if not env_map.get(k):
            env_map[k] = gen()
            changed = True

    if changed or not SURE_ENV_FILE.exists():
        save_sure_env(env_map)
    else:
        os.chmod(SURE_ENV_FILE, 0o600)
    return env_map


def save_sure_env(env_map: dict[str, str]) -> None:
    lines = [
        "# Private local configuration for Sure mirror (0600, never commit to git)",
        *[f'{k}="{v}"' for k, v in env_map.items()],
        "",
    ]
    atomic_write_0600(SURE_ENV_FILE, "\n".join(lines))


def load_state() -> dict:
    if not SURE_STATE_FILE.exists():
        return {"records": {}}
    return json.loads(SURE_STATE_FILE.read_text(encoding="utf-8"))


def save_state(state: dict) -> None:
    atomic_write_0600(SURE_STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read the Sure env file with the parser the sync uses.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    get = sub.add_parser("get", help="print KEY's value; nothing, exit 0, when KEY is unset or the file is missing")
    get.add_argument("key")
    get.add_argument("--env-file", type=Path, help="default: ~/.config/sure-ledger.env")
    args = parser.parse_args(argv)
    if not _KEY.fullmatch(args.key):
        parser.error("KEY must be an env variable name")
    sys.stdout.write(read_env(args.env_file or SURE_ENV_FILE).get(args.key, ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
