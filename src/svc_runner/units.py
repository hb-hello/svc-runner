"""Running services as transient systemd user units, and reading their state.

Each service runs as svcrunner-<name>.service under svcrunner.slice. systemd
is the only state: nothing is recorded here, so what systemd reports is the
truth, and stopping a unit kills its whole process tree.
"""

import shutil
import subprocess
import time
from dataclasses import dataclass, field

from .config import Service

SLICE = "svcrunner.slice"
PREFIX = "svcrunner-"
STOP_TIMEOUT = 15  # seconds between SIGTERM and SIGKILL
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
                in_config=svc is not None,
            )
        )
    return out


def start(services: list[Service]) -> list[Outcome]:
    props = _show([s.name for s in services])
    bash = shutil.which("bash") or "/bin/sh"
    outcomes, launched = [], []
    for svc in services:
        if _is_running(props.get(svc.name, {})):
            outcomes.append(Outcome(svc.name, True, "already running"))
            continue
        if not svc.workdir.is_dir():
            outcomes.append(Outcome(svc.name, False, f"dir {svc.workdir} doesn't exist"))
            continue
        _systemctl("reset-failed", unit(svc.name))  # a failed unit blocks reusing the name
        r = subprocess.run(
            [
                "systemd-run", "--user", "--quiet",
                f"--unit={unit(svc.name)}",
                f"--slice={SLICE}",
                f"--description=svc-runner: {svc.name}",
                f"--working-directory={svc.workdir}",
                "--setenv=PYTHONUNBUFFERED=1",
                f"--property=TimeoutStopSec={STOP_TIMEOUT}",
                "--", bash, "-c", svc.cmd,
            ],
            text=True,
            capture_output=True,
        )
        if r.returncode:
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
            outcomes.append(Outcome(n, True, f"cleared {_label(p)}"))
            continue
        if not _is_running(p) and p.get("ActiveState") != "deactivating":
            outcomes.append(Outcome(n, True, "not running"))
            continue
        r = _systemctl("stop", unit(n))
        _systemctl("reset-failed", unit(n))  # killed services can end up "failed"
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
