"""The services file: loading, validating, and editing it in place.

    [api]
    dir = "~/devel/api"            # optional, defaults to ~
    cmd = "direnv exec . uv run api"
    pre = "podman start api-db"    # optional, string or list: before cmd
    post = "podman stop api-db"    # optional, string or list: after it ends

Default location ~/.config/svc-runner/services.toml, override with
$SVC_RUNNER_CONFIG. Edits are made to the text (so comments survive) and are
only written if the result parses back to exactly what was intended.
"""

import os
import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from . import hooks
from .common import NAME_RE, SvcError, check_name

HEADER = """\
# svc-runner services. One table per service:
#
#   [name]
#   dir = "~/path/to/project"   # optional, defaults to ~
#   cmd = "direnv exec . uv run app"
#   pre = "podman start app-db"  # optional: runs first; if it fails, cmd doesn't start
#   post = "podman stop app-db"  # optional: runs after cmd ends, however it ends
#
# Commands run with bash in `dir`; pre/post can also be lists, run in order.
# Manage with `svc add`, `svc rm`, `svc edit`.
"""


@dataclass(frozen=True)
class Service:
    name: str
    cmd: str
    dir: str = "~"
    pre: tuple[str, ...] = ()  # systemd ExecStartPre: before cmd, failure aborts the start
    post: tuple[str, ...] = ()  # systemd ExecStopPost: after cmd ends, however it ends

    @property
    def workdir(self) -> Path:
        p = Path(self.dir).expanduser()
        return p if p.is_absolute() else Path.home() / p


def path() -> Path:
    if env := os.environ.get("SVC_RUNNER_CONFIG"):
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "svc-runner" / "services.toml"


def hooks_dir() -> Path:
    """The on-change hooks folder, next to the config file."""
    return path().parent / "on-change.d"


def raw_config() -> dict:
    """The config as parsed TOML, or {} when it's missing or doesn't parse.
    For comparing before and after an edit."""
    try:
        return _read()[1]
    except SvcError:
        return {}


def notify_changes(before: dict, after: dict) -> None:
    """Run the hooks with "config" for every service whose entry changed."""
    for name in sorted(before.keys() | after.keys()):
        if before.get(name) != after.get(name):
            hooks.run(hooks_dir(), "config", name)


def load() -> dict[str, Service]:
    _, raw = _read()
    return {name: _parse(name, spec) for name, spec in raw.items()}


def add(
    name: str,
    cmd: str,
    workdir: Path,
    pre: Sequence[str] = (),
    post: Sequence[str] = (),
    force: bool = False,
) -> tuple[Service, bool]:
    """Add (or with force, replace in place) a service. Returns it and whether
    it replaced an existing one."""
    check_name(name)
    cmd = cmd.strip()
    if not cmd:
        raise SvcError("give the command to run")
    pre, post = tuple(c.strip() for c in pre), tuple(c.strip() for c in post)
    if not all(pre) or not all(post):
        raise SvcError("pre/post commands can't be empty")
    if not workdir.is_dir():
        raise SvcError(f"dir {workdir} doesn't exist")

    text, raw = _read()
    for n, spec in raw.items():
        _parse(n, spec)  # don't edit a file that's already broken
    replaced = name in raw
    if replaced and not force:
        raise SvcError(f"{name} already exists (use -f to replace it)")

    svc = Service(name, cmd, contract_home(workdir), pre, post)
    fields = {"dir": svc.dir, "cmd": svc.cmd}
    for key, cmds in (("pre", pre), ("post", post)):
        if cmds:
            fields[key] = cmds[0] if len(cmds) == 1 else list(cmds)
    block = f"[{name}]\n" + "".join(f"{k} = {toml_value(v)}\n" for k, v in fields.items())
    if replaced:
        new = replace_table(text, name, block)
        if new is None:
            raise SvcError(f"couldn't find a [{name}] header to replace, use `svc edit`")
    else:
        base = text if text.strip() else HEADER
        new = base.rstrip("\n") + "\n\n" + block

    expected = {k: v for k, v in raw.items() if k != name}
    expected[name] = fields
    _write(new, expected)
    notify_changes(raw, expected)
    return svc, replaced


def remove(names: list[str]) -> None:
    for n in names:
        check_name(n)
    text, raw = _read()
    if missing := [n for n in names if n not in raw]:
        raise SvcError(f"not in config: {', '.join(missing)}")
    for n in names:
        new = remove_table(text, n)
        if new is None:
            raise SvcError(f"couldn't find a [{n}] header to remove, use `svc edit`")
        text = new
    after = {k: v for k, v in raw.items() if k not in names}
    _write(text, after)
    notify_changes(raw, after)


def ensure_exists() -> Path:
    """Create the file with the explanatory header if it doesn't exist yet."""
    p = path()
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(HEADER)
    return p


# ---------------------------------------------------------------- internals


def _read() -> tuple[str, dict]:
    p = path()
    try:
        text = p.read_text()
    except FileNotFoundError:
        return "", {}
    try:
        return text, tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SvcError(f"{p}: {e}") from None


def _parse(name: str, spec) -> Service:
    where = f"{path()}: [{name}]"
    if not NAME_RE.match(name):
        raise SvcError(f"{where}: invalid name, use letters, digits, '-' and '_'")
    if not isinstance(spec, dict):
        raise SvcError(f"{where}: must be a table with a `cmd`")
    cmd, d = spec.get("cmd"), spec.get("dir", "~")
    if not isinstance(cmd, str) or not cmd.strip():
        raise SvcError(f"{where}: `cmd` must be a non-empty string")
    if not isinstance(d, str):
        raise SvcError(f"{where}: `dir` must be a string")
    hooks = {}
    for key in ("pre", "post"):
        v = spec.get(key, [])
        cmds = [v] if isinstance(v, str) else v
        if not isinstance(cmds, list) or not all(isinstance(c, str) and c.strip() for c in cmds):
            raise SvcError(f"{where}: `{key}` must be a command string or a list of them")
        hooks[key] = tuple(cmds)
    return Service(name, cmd, d, **hooks)


def _write(text: str, expected: dict) -> None:
    """Write `text` atomically, but only if it parses back to `expected`."""
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        parsed = None
    if parsed != expected:
        raise SvcError(f"couldn't safely edit {path()} (unusual formatting?), use `svc edit`")
    p = path().resolve()  # write through a symlink rather than replacing it
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


def contract_home(p: Path) -> str:
    try:
        rel = p.relative_to(Path.home())
    except ValueError:
        return str(p)
    return "~" if rel == Path(".") else f"~/{rel}"


def toml_value(v: str | list[str]) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(map(toml_str, v)) + "]"
    return toml_str(v)


def toml_str(s: str) -> str:
    """A TOML string literal: '...' when possible (no escaping needed), else "..."."""
    has_ctrl = any(ord(c) < 0x20 or ord(c) == 0x7F for c in s)
    if "'" not in s and not has_ctrl:
        return f"'{s}'"
    out = []
    for c in s:
        if c in '"\\':
            out.append("\\" + c)
        elif c == "\n":
            out.append("\\n")
        elif c == "\t":
            out.append("\\t")
        elif ord(c) < 0x20 or ord(c) == 0x7F:
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def table_span(lines: list[str], name: str) -> tuple[int, int] | None:
    """[start, end) line range of the [name] table: its header line up to the
    next header, minus trailing comments/blank lines (those usually belong to
    the next table). None if there's no plain `[name]` header line."""
    header = re.compile(rf"^\s*\[\s*{re.escape(name)}\s*\]\s*(#.*)?$")
    any_header = re.compile(r"^\s*\[")
    start = next((i for i, l in enumerate(lines) if header.match(l.rstrip("\r\n"))), None)
    if start is None:
        return None
    end = next(
        (j for j in range(start + 1, len(lines)) if any_header.match(lines[j])), len(lines)
    )
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
        end -= 1
    return start, end


def remove_table(text: str, name: str) -> str | None:
    """Text with the [name] table (and comment lines directly above it) removed."""
    lines = text.splitlines(keepends=True)
    if (span := table_span(lines, name)) is None:
        return None
    start, end = span
    while start > 0 and lines[start - 1].lstrip().startswith("#"):
        start -= 1
    if start > 0 and not lines[start - 1].strip():
        start -= 1  # drop the blank line that separated it from the table above
    return "".join(lines[:start] + lines[end:])


def replace_table(text: str, name: str, block: str) -> str | None:
    """Text with the [name] table swapped for `block`, in place."""
    lines = text.splitlines(keepends=True)
    if (span := table_span(lines, name)) is None:
        return None
    start, end = span
    return "".join(lines[:start] + [block] + lines[end:])
