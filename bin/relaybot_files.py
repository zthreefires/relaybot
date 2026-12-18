"""Directory locks, atomic file publication and run/session binding."""
from contextlib import contextmanager
import fcntl
import json
import os
import re
from pathlib import Path
import sys
import tempfile


class BindingError(ValueError):
    """A public diagnostic for a refused resume."""


@contextmanager
def locked(home):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def replace_file(path, data, first=False):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        try:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            if first:
                try:
                    os.link(temp.name, path)
                except FileExistsError:
                    pass
            else:
                os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def owned_run(directory, root):
    path = Path(directory)
    run = path.resolve()
    if (not re.fullmatch(r"(codex|claude|all)-run-[a-zA-Z0-9_-]+", run.name)
            or path.is_symlink() or run.parent != root or not run.is_dir()
            or run.stat().st_uid != os.getuid()
            or not all((run / f).is_file() and not (run / f).is_symlink()
                       for f in ("task.md", "prompt.md", "pause"))):
        raise ValueError("Expected an owned run directory in the configured root.")
    return run


@contextmanager
def idle_run(run):
    fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def read_file(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""


def config_value(config, name):
    for line in config.splitlines():
        key, _, value = line.partition(b"=")
        if key.strip() == name.encode() and value.strip().strip(b'"'):
            return value.strip().strip(b'"').decode()
    return ""


def read_json(path):
    try:
        value = json.loads(path.read_bytes())
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object.")
        return value
    except FileNotFoundError:
        return {}


def note_turn(turn, outcome, failure_kind=None, detail=""):
    """Record why a turn stopped. The first backend note wins (a timeout stays a timeout)."""
    data = dict(outcome=outcome, failure_kind=failure_kind, detail=str(detail)[:500])
    replace_file(Path(turn) / "backend.json", json.dumps(data, ensure_ascii=False).encode(), first=True)


def bind(run, workdir):
    """Check an existing binding before changing the current turn. Caller holds the run lock."""
    binding = read_json(run / "binding.json")
    wd = os.path.realpath(workdir)
    allowed = {binding.get("workdir")}
    checkout = read_file(run / "worktree").decode().strip()
    if checkout:
        allowed.add(os.path.realpath(checkout))
    if binding.get("workdir") and wd not in allowed:
        raise BindingError("resume_mismatch: this run uses a different workdir.")
    session = read_file(run / "session").decode().strip()
    if binding.get("session") and session != binding["session"]:
        raise BindingError("resume_mismatch: saved session changed.")
    if not binding.get("workdir"):
        replace_file(run / "binding.json", json.dumps(dict(binding, workdir=wd)).encode())


def bind_session(run):
    binding = read_json(run / "binding.json")
    session = read_file(run / "session").decode().strip()
    if binding.get("workdir") and session and not binding.get("session"):
        replace_file(run / "binding.json", json.dumps(dict(binding, session=session)).encode())


if __name__ == "__main__":
    if sys.argv[1:2] != ["--bind-session"] or len(sys.argv) != 3:
        sys.exit("Expected --bind-session <run>")
    bind_session(Path(sys.argv[2]))
