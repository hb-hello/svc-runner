"""on-change hooks: tell other programs (a bar widget, a notifier) that a
service changed, so they don't have to poll.

Every executable file in the hooks folder (config.hooks_dir(), next to the
config file) runs as `HOOK EVENT NAME` when:

    started   the service's process has launched (systemd ExecStartPost)
    stopped   it was stopped: `svc stop`, or killed by a signal systemd counts
              as clean (TERM, INT, HUP, PIPE)
    exited    it ended on its own with status 0
    failed    anything else: non-zero exit, crash, OOM kill, `pre` failed,
              stop timeout
    config    `svc add`, `svc rm` or `svc edit` changed the service's entry

started/stopped/exited/failed run inside the unit, so they fire however the
change happened, even when svc isn't running. For those, systemd's
$SERVICE_RESULT, $EXIT_CODE and $EXIT_STATUS are in the environment, and
hook output goes to the user journal (often not tagged with the unit, since
hooks exit before journald looks them up). A failing or hanging hook can't
affect the service: failures are ignored and each hook gets HOOK_TIMEOUT
seconds.
"""

import os
import subprocess
from pathlib import Path

HOOK_TIMEOUT = 10  # seconds

# Runs in the unit as: sh -c SCRIPT svc-on-change HOOKS_DIR NAME PHASE MARKER
# PHASE is "started" or "stop"; for "stop" the event comes from the marker
# file (left by `svc stop`) or else systemd's result variables.
UNIT_SCRIPT = """\
e=$3
if [ "$e" = stop ]; then
  if [ -e "$4" ]; then
    e=stopped
  else
    case "$SERVICE_RESULT/$EXIT_CODE/$EXIT_STATUS" in
      success/exited/0) e=exited ;;
      success/*) e=stopped ;;
      *) e=failed ;;
    esac
  fi
  rm -f "$4"
fi
t=
command -v timeout >/dev/null 2>&1 && t="timeout HOOK_TIMEOUT"
for h in "$1"/*; do
  [ -f "$h" ] && [ -x "$h" ] && $t "$h" "$e" "$2" </dev/null
done
exit 0
""".replace("HOOK_TIMEOUT", str(HOOK_TIMEOUT))


def stop_marker(name: str) -> Path:
    """File `svc stop` creates so the unit's hook reports "stopped" even when
    the process exits 0 or non-zero on SIGTERM. Lives in the runtime dir, so
    a stale one can't outlive the login session."""
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(base) / "svc-runner" / f"stopping-{name}"


def unit_argv(directory: Path, name: str, phase: str, shell: str) -> list[str]:
    """The command a unit runs for phase "started" (ExecStartPost) or
    "stop" (ExecStopPost)."""
    return [shell, "-c", UNIT_SCRIPT, "svc-on-change", str(directory), name, phase,
            str(stop_marker(name))]


def run(directory: Path, event: str, name: str) -> None:
    """Run the hooks from svc itself, for changes no unit sees (config edits,
    clearing a failed service). Output is discarded; failures are ignored."""
    try:
        hooks = sorted(p for p in directory.iterdir() if not p.name.startswith("."))
    except (FileNotFoundError, NotADirectoryError):
        return
    for h in hooks:
        if h.is_file() and os.access(h, os.X_OK):
            try:
                subprocess.run(
                    [str(h), event, name],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=HOOK_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError):
                pass
