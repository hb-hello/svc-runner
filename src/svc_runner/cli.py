"""The `svc` command: argument parsing and terminal output."""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from . import config, units
from .common import SvcError, check_name

# ---------------------------------------------------------------- output


class C:
    on = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    @staticmethod
    def wrap(code: str, s: str) -> str:
        return f"\033[{code}m{s}\033[0m" if C.on else s


def colour_state(label: str) -> str:
    if label == "running":
        return C.wrap("32", label)
    if label.startswith("failed"):
        return C.wrap("31", label)
    if label in ("starting", "stopping"):
        return C.wrap("33", label)
    return C.wrap("2", label)


def warn(msg: str) -> None:
    print(f"svc: {msg}", file=sys.stderr)


def report(outcomes: list[units.Outcome], started: bool = False) -> int:
    rc = 0
    for o in outcomes:
        if not o.ok:
            warn(f"{o.name}: {o.message}")
            for line in o.logs:
                print(f"    {line}", file=sys.stderr)
            rc = 1
        elif started and o.message == "started":
            print(f"{o.name}: {colour_state('running')}  (svc logs {o.name} -f)")
        else:
            print(f"{o.name}: {o.message}")
    return rc


def print_table(rows: list[units.Status]) -> None:
    headers = ["NAME", "STATE", "PID", "UP", "COMMAND"]
    table = [
        [
            r.name,
            r.state,
            str(r.pid or ""),
            r.uptime,
            f"{r.dir}: {r.cmd}" if r.in_config else "(not in config)",
        ]
        for r in rows
    ]
    widths = [max(len(h), *(len(t[i]) for t in table)) for i, h in enumerate(headers[:-1])]
    room = max(20, shutil.get_terminal_size((120, 20)).columns - sum(widths) - 2 * len(widths))

    def line(cells: list[str], state: str | None = None) -> str:
        out = [c.ljust(w) for c, w in zip(cells, widths)]
        if state is not None:
            out[1] = colour_state(state) + " " * (widths[1] - len(state))
        last = cells[-1] if len(cells[-1]) <= room else cells[-1][: room - 1] + "…"
        return "  ".join(out) + "  " + last

    print(C.wrap("1", line(headers)))
    for t in table:
        print(line(t, state=t[1]))


# ---------------------------------------------------------------- commands


def cmd_ls(args) -> int:
    rows = units.statuses(config.load())
    if args.running:
        rows = [r for r in rows if r.running or r.state.startswith("failed")]
    if args.json:
        print(json.dumps([asdict(r) for r in rows], indent=2))
    elif not rows:
        print("no running services" if args.running else f"no services in {config.path()}")
    else:
        print_table(rows)
    return 0


def cmd_start(args) -> int:
    services = config.load()
    unknown = [n for n in args.names if n not in services]
    for n in unknown:
        warn(f"{n}: not in {config.path()}")
    known = [services[n] for n in dict.fromkeys(args.names) if n in services]
    return report(units.start(known), started=True) or int(bool(unknown))


def cmd_stop(args) -> int:
    if args.all:
        names = units.loaded_names()
        if not names:
            print("nothing running")
            return 0
    elif not args.names:
        raise SvcError("give service names, or --all")
    else:
        names = [check_name(n) for n in dict.fromkeys(args.names)]
    return report(units.stop(names))


def cmd_restart(args) -> int:
    names = [check_name(n) for n in dict.fromkeys(args.names)]
    rc = report(units.stop(names))
    args.names = names
    return cmd_start(args) or rc


def cmd_logs(args) -> int:
    argv = units.journal_argv(check_name(args.name), args.lines, args.follow)
    os.execvp(argv[0], argv)


def cmd_status(args) -> int:
    argv = units.status_argv(check_name(args.name))
    os.execvp(argv[0], argv)


def cmd_add(args) -> int:
    # One arg is a shell string as-is ('a && b'); several are an argv to run
    # exactly as typed, so quote them back into a shell string.
    cmd = args.cmd[0] if len(args.cmd) == 1 else shlex.join(args.cmd)
    workdir = Path(args.dir).expanduser().resolve() if args.dir else Path.cwd()
    svc, replaced = config.add(
        args.name, cmd, workdir, pre=args.pre, post=args.post, force=args.force
    )
    print(f"{svc.name}: {'replaced' if replaced else 'added'}  ({svc.dir}: {svc.cmd})")
    for label, cmds in (("pre", svc.pre), ("post", svc.post)):
        for c in cmds:
            print(f"  {label}: {c}")
    return 0


def cmd_rm(args) -> int:
    names = list(dict.fromkeys(args.names))
    config.remove(names)
    running = {s.name for s in units.statuses({}) if s.running}
    for n in names:
        print(f"{n}: removed" + (f" (still running, `svc stop {n}`)" if n in running else ""))
    return 0


def cmd_edit(args) -> int:
    path = config.ensure_exists()
    before = config.raw_config()
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nvim"
    subprocess.run([*shlex.split(editor), str(path)])
    config.load()  # report mistakes now rather than at the next start
    config.notify_changes(before, config.raw_config())
    return 0


def cmd_mcp(args) -> int:
    from . import mcp_server

    return mcp_server.serve()


def cmd_names(args) -> int:
    try:
        configured = list(config.load())
    except SvcError:
        configured = []
    for n in dict.fromkeys([*configured, *units.loaded_names()]):
        print(n)
    return 0


# ---------------------------------------------------------------- main


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="svc",
        description="Start/stop named commands as systemd user units.",
        epilog=f"config: {config.path()}",
    )
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    s = sub.add_parser("ls", help="list services and their state (default)")
    s.add_argument("-r", "--running", action="store_true", help="only running/failed")
    s.add_argument("--json", action="store_true", help="machine-readable output")
    s.set_defaults(func=cmd_ls)

    s = sub.add_parser("start", help="start services")
    s.add_argument("names", nargs="+", metavar="NAME")
    s.set_defaults(func=cmd_start)

    s = sub.add_parser("stop", help="stop services")
    s.add_argument("names", nargs="*", metavar="NAME")
    s.add_argument("-a", "--all", action="store_true", help="stop everything svc-runner started")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("restart", help="stop then start services")
    s.add_argument("names", nargs="+", metavar="NAME")
    s.set_defaults(func=cmd_restart)

    s = sub.add_parser("logs", help="show a service's journal")
    s.add_argument("name", metavar="NAME")
    s.add_argument("-f", "--follow", action="store_true")
    s.add_argument("-n", "--lines", type=int, default=50)
    s.set_defaults(func=cmd_logs)

    s = sub.add_parser("status", help="systemctl status for a service")
    s.add_argument("name", metavar="NAME")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("add", help="add a service (dir defaults to the current dir)")
    s.add_argument("name", metavar="NAME")
    s.add_argument("cmd", nargs="+", metavar="CMD", help="command; quote it, or put it after --")
    s.add_argument("-d", "--dir", help="working directory (default: current dir)")
    s.add_argument("--pre", action="append", default=[], metavar="CMD",
                   help="run before CMD; if it fails, CMD doesn't start (repeatable)")
    s.add_argument("--post", action="append", default=[], metavar="CMD",
                   help="run after CMD ends, however it ends (repeatable)")
    s.add_argument("-f", "--force", action="store_true",
                   help="replace an existing service (its old pre/post are dropped)")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("rm", help="remove services from the config")
    s.add_argument("names", nargs="+", metavar="NAME")
    s.set_defaults(func=cmd_rm)

    s = sub.add_parser("edit", help="open the config in $EDITOR")
    s.set_defaults(func=cmd_edit)

    s = sub.add_parser("names", help="print service names (for completion/scripts)")
    s.set_defaults(func=cmd_names)

    s = sub.add_parser("mcp", help="run an MCP server on stdin/stdout, for AI agents")
    s.set_defaults(func=cmd_mcp)
    return p


def main() -> None:
    p = parser()
    args = p.parse_args()
    if args.command is None:
        args = p.parse_args(["ls"])
    try:
        sys.exit(args.func(args))
    except SvcError as e:
        warn(str(e))
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
