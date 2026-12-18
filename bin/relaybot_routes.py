"""Local webhook resolution. Only the HTTP sender needs Route.config."""
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

from relaybot_files import (BindingError, bind, config_value, idle_run, locked, owned_run,
                            read_file, read_json, replace_file)


class RouteError(ValueError):
    """Safe diagnostics only. Never include raw configuration, exceptions or caller input."""


def home():
    return Path(os.environ.get("RELAYBOT_HOME") or "~/.config/relaybot").expanduser().resolve()


def setting(name, default):
    return os.environ.get(name) or config_value(read_file(home() / "config.env"), name) or default


def run_root():
    return Path(setting("RELAYBOT_RUN_ROOT", "/tmp")).expanduser().resolve()


def alert():
    """No task data, user input or credentials in the system notification."""
    if sys.platform != "darwin":
        return
    try:
        if setting("RELAYBOT_LOCAL_ALERTS", "1") != "0":
            subprocess.run(["/usr/bin/osascript", "-e",
                            'display notification "Webhook delivery failed. Check relaybot-doctor --pending '
                            'or retry desktop sync." with title "relaybot"'],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


def valid_slug(s):
    return isinstance(s, str) and bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", s))


def valid_name(s):
    return (isinstance(s, str) and bool(s.strip()) and s == s.strip() and "://" not in s
            and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", s))


def agent_uuid(value):
    try:
        if isinstance(value, str) and str(uuid.UUID(value)) == value.lower():
            return value.lower()
    except ValueError:
        pass
    raise RouteError("Invalid agent_id. Use the UUID from this bot's own profile path.")


def validate_credentials(cfg):
    address, credential = cfg.get("url"), cfg.get("key")
    if not isinstance(credential, str) or not credential.strip() or not credential.isascii() or not credential.isprintable():
        raise RouteError("Missing or invalid webhook key.")
    try:
        if isinstance(address, str) and address.isascii() and not re.search(r"[\s\x00-\x1f\x7f]", address):
            parts = urlsplit(address)
            if (parts.scheme in ("https", "http") and parts.hostname and parts.port != 0
                    and parts.username is None and not parts.fragment and not parts.netloc.endswith(":")):
                return
    except ValueError:
        pass
    raise RouteError("Missing or invalid webhook URL.")


@dataclass(frozen=True)
class Route:
    base: Path
    slug: str
    name: str
    agent_id: str
    config: dict = field(repr=False, compare=False)

    def origin(self):
        data = dict(bot=self.slug, home=str(self.base), route_version=2)
        if self.agent_id:
            data["agent_id"] = self.agent_id
        return data


def webhook_directory(base):
    """Allow an owned directory link. Validate and use its physical target for reads and locks."""
    path = base / "webhooks"
    if path.is_symlink() and path.lstat().st_uid != os.getuid():
        raise RouteError("Expected an owned webhooks directory link.")
    try:
        directory = path.resolve(strict=True)
        info = directory.stat()
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError):
        raise RouteError("Cannot resolve webhooks directory.") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RouteError("Expected a private, owned webhooks directory (mode 700).")
    return directory


class Registry:
    """Read a fresh snapshot per operation, including the credentials used for that POST."""
    def __init__(self, base=None):
        self.base = base or home()
        self.routes = {}
        self.errors = {}
        self.ids = {}
        self.names = {}
        self.directory = webhook_directory(self.base)
        if self.directory is None:
            return
        for path in sorted(self.directory.glob("*.json")):
            slug = path.stem
            if not valid_slug(slug):
                self.errors["<invalid filename>"] = "Invalid slug."
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise RouteError("Expected a private, owned regular file (mode 600).")
                cfg = json.loads(path.read_bytes())
                if not isinstance(cfg, dict):
                    raise RouteError("Expected a JSON object.")
                ident = agent_uuid(cfg["agent_id"]) if "agent_id" in cfg else ""
                if ident:
                    self.ids.setdefault(ident, set()).add(slug)
                name, aliases = cfg.get("bot"), cfg.get("aliases", [])
                if not valid_name(name) or not isinstance(aliases, list) or not all(map(valid_name, aliases)):
                    raise RouteError("Invalid bot display name or aliases.")
                for label in [name] + aliases:
                    self.names.setdefault(label, set()).add(slug)
                validate_credentials(cfg)
                self.routes[slug] = Route(self.base, slug, name, ident, cfg)
            except RouteError as exc:
                self.errors[slug] = str(exc)
            except (ValueError, OSError, RecursionError):
                self.errors[slug] = "Unreadable or invalid JSON."
        for slugs in self.ids.values():
            if len(slugs) > 1:
                for slug in slugs:
                    self.errors[slug] = "Duplicate agent_id."
        for slug in self.errors:
            self.routes.pop(slug, None)

    def listing(self):
        rows = ["slug\tagent_id\tdisplay name"]
        rows.extend(f"{r.slug}\t{r.agent_id or '-'}\t{r.name}" for r in self.routes.values())
        rows.extend(f"{s}: {reason}" for s, reason in self.errors.items())
        for slugs in self.names.values():
            if len(slugs) > 1:
                rows.append("Ambiguous display name or alias in " + ", ".join(sorted(slugs)))
        return "\n".join(rows)

    def fail(self, reason):
        raise RouteError(f"{reason} Check /relaybot-setup. Available routes:\n{self.listing()}")

    def resolve(self, selector):
        if selector.startswith("id:"):
            try:
                ident = agent_uuid(selector[3:])
            except RouteError as exc:
                self.fail(str(exc))
            matches = self.ids.get(ident, set())
        elif selector.startswith("name:"):
            matches = self.names.get(selector[5:], set())
        else:
            matches = {selector} if valid_slug(selector) else set()
        if len(matches) > 1:
            self.fail("Ambiguous webhook identity.")
        slug = next(iter(matches), None)
        if slug not in self.routes:
            self.fail("Webhook route not found or invalid.")
        return self.routes[slug]


def bind_agent(slug, value):
    """Setup only, after the user confirms the existing routine reaches this chat."""
    if not valid_slug(slug):
        raise RouteError("Expected the confirmed webhook slug.")
    ident = agent_uuid(value)
    directory = webhook_directory(home())
    if directory is None:
        raise RouteError("Missing private webhook directory.")
    with locked(directory):
        registry = Registry()
        if registry.directory != directory:
            raise RouteError("Webhook directory changed during setup.")
        route = registry.resolve(slug)
        if route.agent_id == ident:
            return
        if route.agent_id or ident in registry.ids:
            raise RouteError("Identity conflict. Refusing to replace an existing binding.")
        data = dict(route.config, agent_id=ident)
        replace_file(directory / (slug + ".json"), (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def read_origin(run):
    path = run / "origin.json"
    if path.is_symlink():
        raise RouteError("Invalid saved webhook route.")
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_bytes())
        if (isinstance(data, dict) and valid_name(data.get("bot")) and "/" not in data["bot"]
                and isinstance(data.get("home"), str) and Path(data["home"]).is_absolute()):
            if "agent_id" in data:
                agent_uuid(data["agent_id"])
            return data
    except (OSError, ValueError, RecursionError):
        pass
    raise RouteError("Invalid saved webhook route.")


def verify(origin, route):
    if not origin:
        raise RouteError("No saved webhook route. Confirm the original bot before /repair-route.")
    if (origin["bot"] != route.slug or Path(origin["home"]).resolve() != route.base
            or ("agent_id" in origin and origin["agent_id"].lower() != route.agent_id)):
        raise RouteError("Webhook route mismatch. Check the original bot, installation and agent_id.")


def legacy_destination_verified(run, slug):
    """A reappearing slug needs a successful delivery after its last missing-file error."""
    missing_at = 0
    receipts = []
    for path in run.glob("turn-*/delivery.json"):
        turn = path.parent
        if turn.is_symlink() or path.is_symlink():
            continue
        data = read_json(path)
        if data.get("last_error") == "FileNotFoundError":
            attempted = data.get("last_attempt_at")
            if type(attempted) is not int or attempted <= 0:
                return False
            missing_at = max(missing_at, attempted)
            continue
        # A failed forced resend preserves delivered and delivered_at, but updates last_attempt_at.
        sent = data.get("delivered_at")
        if (data.get("delivered") is True and type(sent) is int
                and data.get("turn_id") == turn.name and data.get("bot", slug) == slug):
            receipts.append((sent, turn))
    if not missing_at:
        return True

    # Legacy turns inherit the run's bot. A refused resume could send its failure
    # to the caller's mismatched bot, so that receipt cannot verify the origin.
    for sent, turn in receipts:
        path = turn / "event.json"
        if sent <= missing_at or path.is_symlink() or not path.is_file():
            continue
        event = read_json(path)
        if (event.get("run_id") == run.name and event.get("turn_id") == turn.name
                and event.get("event_id") == f"{run.name}/{turn.name}"
                and event.get("bot", slug) == slug and event.get("failure_kind") != "resume_mismatch"):
            return True
    return False


def origin_route(run, selector=None, *, current_home=False):
    """Never reinterpret a historical slug as an id: or name: selector."""
    origin = read_origin(run)
    if not origin:
        raise RouteError("No saved route. Confirm the original bot and use /repair-route --from -.")
    base = Path(origin["home"]).resolve()
    if current_home and base != home():
        raise RouteError("Webhook route mismatch. Use the original relaybot installation.")
    registry = Registry(base)
    if origin["bot"] not in registry.routes:
        registry.fail("Saved webhook route unavailable. Check /repair-route.")
    route = registry.routes[origin["bot"]]
    if selector is not None and registry.resolve(selector).slug != route.slug:
        registry.fail("Webhook route mismatch. Use the original bot.")
    verify(origin, route)
    if "route_version" not in origin and not legacy_destination_verified(run, route.slug):
        raise RouteError("Unverified historical destination. Confirm with /repair-route.")
    return route


def save_origin(run, route):
    path = run / "origin.json"
    replace_file(path, json.dumps(route.origin()).encode(), first=True)
    verify(read_origin(run), route)


def prepare(run, selector, workdir, expected=None):
    """Called with the runner's exclusive directory lock before rotating any turn files."""
    if expected is not None:
        route = Registry().resolve(selector)
        if route.slug != expected:
            raise RouteError("Webhook route changed during launch.")
        save_origin(run, route)
    else:
        run = owned_run(run, run_root())
        route = origin_route(run, selector, current_home=True)
    bind(run, workdir)
    if route.agent_id:
        origin = read_origin(run)
        if "agent_id" not in origin:
            replace_file(run / "origin.json", json.dumps(dict(origin, **route.origin())).encode())
    print(route.slug)


def repair(directory, old, selector):
    run = owned_run(directory, run_root())
    if (run / "handoff").is_symlink():
        raise RouteError("Invalid handoff directory.")
    with idle_run(run), locked(run / "handoff"):
        prior = read_origin(run)
        if (prior["bot"] if prior else "-") != old:
            raise RouteError("Saved route differs from --from. Nothing changed.")
        if prior and Path(prior["home"]).resolve() != home():
            raise RouteError("Use the original relaybot installation.")
        registry = Registry()
        route = registry.resolve(selector)
        if prior and prior.get("agent_id") and prior["agent_id"].lower() != route.agent_id:
            raise RouteError("Cannot change a pinned agent_id.")
        if read_json(run / "handoff/state.json").get("job"):
            raise RouteError("Disable the pending desktop sync before repairing the route.")
        if prior and old != route.slug:
            if prior.get("route_version") and old in registry.routes:
                raise RouteError("Cannot redirect a valid bound route.")
            for turn in run.glob("turn-*"):
                if turn.is_symlink() or (turn / "delivery.json").is_symlink():
                    raise RouteError("Invalid turn directory.")
                if read_json(turn / "delivery.json").get("delivered"):
                    raise RouteError("Cannot redirect a run with a delivered event.")
        data = route.origin()
        history = list((prior or {}).get("repairs", []))
        history.append(dict(previous_bot=old, at=int(time.time())))
        data["repairs"] = history
        replace_file(run / "origin.json", json.dumps(data).encode())
    print("Saved webhook route:", route.slug, "(no events sent)")


def pending():
    """Read each live turn once. The append-only outbox can contain superseded attempts."""
    count = 0
    retained = set()
    root = run_root()
    for path in sorted(root.glob("*-run-*")):
        try:
            run = owned_run(path, root)
            origin = read_origin(run)
            if not origin or Path(origin["home"]).resolve() != home():
                continue
            for turn in sorted(run.glob("turn-*")):
                if (turn.is_symlink() or not re.fullmatch(r"turn-[\w.-]+", turn.name)
                        or not (turn / "event.json").is_file() or (turn / "delivery.json").is_symlink()):
                    continue
                retained.add(f"{run.name}/{turn.name}")
                data = read_json(turn / "delivery.json")
                if data.get("delivered"):
                    continue
                error = data.get("last_error")
                if not isinstance(error, str) or not re.fullmatch(r"HTTP \d{3}|[A-Za-z]+Error|[A-Za-z]+Exception", error):
                    error = "unconfirmed"
                slug = origin["bot"] if valid_slug(origin["bot"]) else "<legacy>"
                attempts = data.get("attempts")
                print(slug, run.name, turn.name, f"attempts={attempts if type(attempts) is int else 0}", error)
                count += 1
        except (OSError, ValueError):
            continue
    print(f"{count} pending turn(s) in retained runs.")
    # The outbox has no receipts. Do not report an old attempt as a pending delivery.
    history = home() / "outbox.jsonl"
    if history.is_file() and not history.is_symlink():
        unknown, untracked = set(), 0
        with history.open("rb") as stream:
            for raw in stream:
                try:
                    row = json.loads(raw)
                except (ValueError, RecursionError):
                    row = None
                event = row.get("event_id") if isinstance(row, dict) else None
                if not isinstance(event, str):
                    untracked += 1
                elif event not in retained:
                    unknown.add(event)
        if unknown or untracked:
            print(f"History only, delivery unknown: {len(unknown)} unmatched event(s), "
                  f"{untracked} row(s) without event IDs.")


def main(args):
    if len(args) == 3 and args[0] == "--bind-agent":
        bind_agent(args[1], args[2])
        print("Agent binding confirmed.")
    elif args == ["--pending"]:
        pending()
    elif args == ["--list-bots"]:
        registry = Registry()
        print(registry.listing())
        return int(bool(registry.errors) or any(len(s) > 1 for s in registry.names.values()))
    elif len(args) == 2 and args[0] == "--resolve":
        print(Registry().resolve(args[1]).slug)
    elif len(args) in (4, 5) and args[0] == "--prepare":
        prepare(Path(args[1]), *args[2:])
    elif len(args) == 6 and args[0] == "/repair-route" and args[2] == "--from" and args[4] == "--to":
        repair(args[1], args[3], args[5])
    else:
        sys.exit("Expected --list-bots, --resolve <route>, --pending or /repair-route <run> --from <old|-> --to <route>")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (BindingError, RouteError) as exc:
        sys.exit(f"relaybot: {exc}")
    except BlockingIOError:
        sys.exit("relaybot: run in progress. Wait for completion before repair.")
    except (OSError, ValueError, TypeError, RuntimeError):
        sys.exit("relaybot: invalid run or unreadable route state.")
