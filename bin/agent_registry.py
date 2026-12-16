#!/usr/bin/env python3
"""Persisted used-agent registry for /all fan-out.

  agent_registry.py --mark <agent>          record that this runner was used
  agent_registry.py --list                  print used agent ids, one per line
  agent_registry.py --list-json             print [{id, runner, ...}, ...] for used agents
  agent_registry.py --readonly-env <agent>  print KEY=VALUE lines to apply for /all

Known agents live in CATALOG below (and optional $RELAYBOT_HOME/agents.catalog.json).
Adding a future agent: append to CATALOG (or the override file) and have its runner
call --mark; all-run needs no code change.
"""
import json
import os
from pathlib import Path
import sys
import time

from relaybot_files import locked, replace_file

# Builtin catalog. Override/extend with $RELAYBOT_HOME/agents.catalog.json
# (object keyed by agent id). Values merge on top of builtins for the same id.
CATALOG = {
    "codex": {
        "runner": "codex-run",
        "label": "Codex",
        # Hard read-only for /all: Codex sandbox_mode=read-only (app-server + exec).
        "readonly_env": {"RELAYBOT_SANDBOX": "read-only"},
    },
    "claude": {
        "runner": "claude-run",
        "label": "Claude Code",
        # Hard read-only for /all: Claude --permission-mode plan, never skip prompts,
        # and disable auto-mode during plan so non-readonly shell prompts and stops.
        "readonly_env": {
            "RELAYBOT_CLAUDE_PERMISSION_MODE": "plan",
            "RELAYBOT_CLAUDE_SKIP_PERMISSIONS": "0",
            "RELAYBOT_CLAUDE_PLAN_STRICT": "1",
        },
    },
}

USED_FILE = "used-agents.json"
CATALOG_FILE = "agents.catalog.json"


def home():
    return Path(os.environ.get("RELAYBOT_HOME") or "~/.config/relaybot").expanduser()


def load_catalog():
    catalog = {k: dict(v) for k, v in CATALOG.items()}
    path = home() / CATALOG_FILE
    try:
        data = json.loads(path.read_bytes() or b"{}")
    except (OSError, ValueError):
        return catalog
    if not isinstance(data, dict):
        return catalog
    for agent_id, entry in data.items():
        if not isinstance(agent_id, str) or Path(agent_id).name != agent_id or agent_id in (".", ".."):
            continue
        if not isinstance(entry, dict):
            continue
        base = catalog.get(agent_id, {})
        merged = dict(base)
        for key in ("runner", "label"):
            if isinstance(entry.get(key), str) and entry[key].strip():
                merged[key] = entry[key].strip()
        env = entry.get("readonly_env")
        if isinstance(env, dict):
            merged["readonly_env"] = {
                str(k): str(v) for k, v in {**base.get("readonly_env", {}), **env}.items()
                if isinstance(k, str) and v is not None
            }
        if "runner" in merged:
            catalog[agent_id] = merged
    return catalog


def read_used(path):
    try:
        data = json.loads(path.read_bytes() or b"{}")
    except (OSError, ValueError):
        return {}
    agents = data.get("agents") if isinstance(data, dict) else None
    if not isinstance(agents, dict):
        return {}
    out = {}
    for agent_id, meta in agents.items():
        if not isinstance(agent_id, str) or Path(agent_id).name != agent_id:
            continue
        if isinstance(meta, dict):
            out[agent_id] = meta
        else:
            out[agent_id] = {}
    return out


def mark(agent_id):
    catalog = load_catalog()
    if agent_id not in catalog:
        sys.exit(f"agent_registry: unknown agent {agent_id!r}")
    base = home()
    path = base / USED_FILE
    with locked(base):
        used = read_used(path)
        meta = dict(used.get(agent_id) or {})
        meta["used_at"] = int(time.time())
        meta.setdefault("first_used_at", meta["used_at"])
        used[agent_id] = meta
        body = json.dumps({"agents": used}, ensure_ascii=False, indent=2) + "\n"
        replace_file(path, body.encode())
        try:
            path.chmod(0o600)
        except OSError:
            pass


def used_agents():
    catalog = load_catalog()
    used = read_used(home() / USED_FILE)
    # Stable order: catalog declaration order, then any extras alphabetically.
    ordered = [aid for aid in catalog if aid in used]
    extras = sorted(aid for aid in used if aid not in catalog)
    result = []
    for agent_id in ordered + extras:
        entry = dict(catalog.get(agent_id) or {})
        if "runner" not in entry:
            continue
        entry["id"] = agent_id
        entry["used_at"] = used[agent_id].get("used_at")
        result.append(entry)
    return result


def readonly_env(agent_id):
    catalog = load_catalog()
    if agent_id not in catalog:
        sys.exit(f"agent_registry: unknown agent {agent_id!r}")
    env = catalog[agent_id].get("readonly_env") or {}
    for key, value in env.items():
        print(f"{key}={value}")


def main():
    args = sys.argv[1:]
    if args == ["--list"]:
        for entry in used_agents():
            print(entry["id"])
        return
    if args == ["--list-json"]:
        print(json.dumps(used_agents(), ensure_ascii=False))
        return
    if len(args) == 2 and args[0] == "--mark":
        mark(args[1])
        return
    if len(args) == 2 and args[0] == "--readonly-env":
        readonly_env(args[1])
        return
    sys.exit(__doc__)


if __name__ == "__main__":
    main()
