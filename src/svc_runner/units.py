"""Running services as transient systemd user units, and reading their state.

Each service runs as svcrunner-<name>.service under svcrunner.slice. systemd
is the only state: nothing is recorded here, so what systemd reports is the
truth, and stopping a unit kills its whole process tree.
"""

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field

from . import hooks
from .config import Service, hooks_dir

SLICE = "svcrunner.slice"
PREFIX = "svcrunner-"
STOP_TIMEOUT = 15  # seconds between SIGTERM and SIGKILL
START_TIMEOUT = 300  # seconds `pre` commands get before the start is failed
STARTUP_GRACE = 1.0  # seconds to wait before checking a start actually took


@dataclass
class Status:
    name: str
    state: str  # running | starting | stopping | stopped | failed (...)
    running: bool
    pid: int | None
    uptime: str
    dir: str | None  # None when running but no longer in the config
    cmd: str | None
    pre: list[str]
    post: list[str]
    in_config: bool


@dataclass
class Outcome:
    """Result of starting/stopping one service."""

    name: str
    ok: bool
    message: str
    logs: list[str] = field(default_factory=list)  # recent journal lines on failure


def unit(name: str) -> str:
    return f"{PREFIX}{name}.service"


def statuses(services: dict[str, Service]) -> list[Status]:
    """Every configured service, plus any svcrunner unit systemd still has
    loaded that's no longer in the config."""
    names = list(services) + [n for n in loaded_names() if n not in services]
    props = _show(names)
    out = []
    for n in names:
        p = props.get(n, {})
        svc = services.get(n)
        out.append(
            Status(
                name=n,
                state=_label(p),
                running=_is_running(p),
                pid=int(p.get("MainPID") or 0) or None,
                uptime=_uptime(p),
                dir=svc.dir if svc else None,
                cmd=svc.cmd if svc else None,
                pre=list(svc.pre) if svc else [],
                post=list(svc.post) if svc else [],
                in_config=svc is not None,
            )
        )
    return out


def start(services: list[Service]) -> list[Outcome]:
    """Start services. This blocks while their `pre` commands run, since
    systemd only counts the start as done once those have exited."""
    props = _show([s.name for s in services])
    bash = _bash()
    outcomes, launched = [], []
    for svc in services:
        if _is_running(props.get(svc.name, {})):
            outcomes.append(Outcome(svc.name, True, "already running"))
            continue
        if not svc.workdir.is_dir():
            outcomes.append(Outcome(svc.name, False, f"dir {svc.workdir} doesn't exist"))
            continue
        _systemctl("reset-failed", unit(svc.name))  # a failed unit blocks reusing the name
        hooks.stop_marker(svc.name).unlink(missing_ok=True)  # stale from an earlier stop
        on_change = [hooks.unit_argv(hooks_dir(), svc.name, p, bash) for p in ("started", "stop")]
        unit_props = [f"--property=ExecStartPre={_exec_line(bash, c)}" for c in svc.pre]
        unit_props += [f"--property=ExecStopPost={_exec_line(bash, c)}" for c in svc.post]
        # After the service's own post, so cleanup is done when hooks hear of it.
        # "-": a failing hook never marks the service failed.
        unit_props += [
            f"--property=ExecStartPost=-{_exec_argv(on_change[0])}",
            f"--property=ExecStopPost=-{_exec_argv(on_change[1])}",
        ]
        r = subprocess.run(
            [
                "systemd-run", "--user", "--quiet",
                f"--unit={unit(svc.name)}",
                f"--slice={SLICE}",
                f"--description=svc-runner: {svc.name}",
                f"--working-directory={svc.workdir}",
                "--setenv=PYTHONUNBUFFERED=1",
                f"--property=TimeoutStartSec={START_TIMEOUT}",
                f"--property=TimeoutStopSec={STOP_TIMEOUT}",
                *unit_props,
                # Leave $VAR / $$ for bash; systemd would otherwise expand them first.
                "--expand-environment=no",
                "--", bash, "-c", svc.cmd,
            ],
            text=True,
            capture_output=True,
        )
        if r.returncode:
            p = _show([svc.name]).get(svc.name, {})
            if p.get("ActiveState") == "failed":  # e.g. a `pre` command failed
                outcomes.append(
                    Outcome(svc.name, False, f"failed to start, {_label(p)}", recent_logs(svc.name))
                )
            else:
                outcomes.append(Outcome(svc.name, False, f"systemd-run failed: {r.stderr.strip()}"))
        else:
            launched.append(svc.name)

    if launched:
        time.sleep(STARTUP_GRACE)  # catch commands that die at once (typo, missing binary)
        props = _show(launched)
        for n in launched:
            p = props.get(n, {})
            if _is_running(p):
                outcomes.append(Outcome(n, True, "started"))
            else:
                outcomes.append(
                    Outcome(n, False, f"exited right away, {_label(p)}", recent_logs(n))
                )
    order = {s.name: i for i, s in enumerate(services)}
    return sorted(outcomes, key=lambda o: order[o.name])


def stop(names: list[str]) -> list[Outcome]:
    props = _show(names)
    outcomes = []
    for n in names:
        p = props.get(n, {})
        if p.get("ActiveState") == "failed":
            _systemctl("reset-failed", unit(n))
            hooks.run(hooks_dir(), "stopped", n)  # failed -> stopped, no unit hook sees it
            outcomes.append(Outcome(n, True, f"cleared {_label(p)}"))
            continue
        if not _is_running(p) and p.get("ActiveState") != "deactivating":
            outcomes.append(Outcome(n, True, "not running"))
            continue
        marker = hooks.stop_marker(n)  # the unit's stop hook reports "stopped"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        r = _systemctl("stop", unit(n))  # returns once ExecStopPost has run
        marker.unlink(missing_ok=True)  # the hook removes it; this covers old units
        # Killed services can end up "failed" (e.g. exit 143, stop timeout).
        # Clearing that changes what frontends show, so tell the hooks again.
        if _show([n]).get(n, {}).get("ActiveState") == "failed":
            _systemctl("reset-failed", unit(n))
            hooks.run(hooks_dir(), "stopped", n)
        if r.returncode:
            outcomes.append(Outcome(n, False, r.stderr.strip()))
        else:
            outcomes.append(Outcome(n, True, "stopped"))
    return outcomes


def loaded_names() -> list[str]:
    """Names of all svcrunner units systemd currently has (running or failed)."""
    r = _systemctl("list-units", "--all", "--plain", "--no-legend", "--type=service", f"{PREFIX}*")
    names = []
    for line in r.stdout.splitlines():
        u = line.split()[0] if line.split() else ""
        if u.startswith(PREFIX) and u.endswith(".service"):
            names.append(u.removeprefix(PREFIX).removesuffix(".service"))
    return names


def recent_logs(name: str, n: int = 5) -> list[str]:
    r = subprocess.run(
        ["journalctl", "--user", "-u", unit(name), "-n", str(n), "-o", "cat", "--no-pager"],
        text=True,
        capture_output=True,
    )
    return r.stdout.splitlines()


def journal_argv(name: str, lines: int = 50, follow: bool = False) -> list[str]:
    argv = ["journalctl", "--user", "-u", unit(name), "-n", str(lines), "--no-pager"]
    return argv + ["-f"] if follow else argv


def status_argv(name: str) -> list[str]:
    return ["systemctl", "--user", "status", "--no-pager", unit(name)]


# ---------------------------------------------------------------- internals


def _bash() -> str:
    # A stable path rather than whatever `bash` the caller's PATH has (a
    # devshell's store path could be garbage-collected under a running unit).
    for p in ("/run/current-system/sw/bin/bash", shutil.which("bash")):
        if p and os.access(p, os.X_OK):
            return p
    return "/bin/sh"


def _exec_line(bash: str, cmd: str) -> str:
    """A systemd Exec*= value running `cmd` with bash -c. The ":" prefix
    turns off systemd's own $VAR expansion, so bash sees `cmd` verbatim;
    the quoting is systemd's (C-style escapes inside double quotes)."""
    return _exec_argv([bash, "-c", cmd])


def _exec_argv(argv: list[str]) -> str:
    """A systemd Exec*= value running argv as-is: each word double-quoted
    with systemd's C-style escapes, and ":" so systemd doesn't expand $VARs."""
    words = [_systemd_quote(w) for w in argv]
    return ":" + " ".join(words)


def _systemd_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], text=True, capture_output=True)


def _show(names: list[str]) -> dict[str, dict]:
    """name -> systemd properties, for any names (loaded or not)."""
    if not names:
        return {}
    props = "Id,ActiveState,SubState,MainPID,ActiveEnterTimestamp,Result,ExecMainStatus"
    r = _systemctl("show", "--timestamp=unix", "-p", props, *map(unit, names))
    out = {}
    for block in r.stdout.strip().split("\n\n"):
        p = dict(l.split("=", 1) for l in block.splitlines() if "=" in l)
        if (uid := p.get("Id", "")).startswith(PREFIX):
            out[uid.removeprefix(PREFIX).removesuffix(".service")] = p
    return out


def _is_running(p: dict) -> bool:
    return p.get("ActiveState") in ("active", "activating", "reloading")


def _label(p: dict) -> str:
    active = p.get("ActiveState", "inactive")
    if active == "active":
        return "running"
    if active == "activating":
        return "starting"
    if active == "deactivating":
        return "stopping"
    if active == "failed":
        result, status = p.get("Result", ""), p.get("ExecMainStatus", "")
        if result == "exit-code" and status not in ("", "0"):
            return f"failed ({status})"
        return f"failed ({result})" if result and result != "success" else "failed"
    return "stopped"


def _uptime(p: dict) -> str:
    ts = p.get("ActiveEnterTimestamp", "")
    if not _is_running(p) or not ts.startswith("@"):
        return ""
    s = max(0, int(time.time()) - int(ts[1:]))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d{h}h"
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"
