"""`svc mcp`: a Model Context Protocol server on stdin/stdout, for AI agents.

Standard library only: newline-delimited JSON-RPC 2.0, as MCP's stdio
transport specifies. It offers tools and nothing else (no resources or
prompts), and calls the same config and units functions as the CLI, so an
agent and a person see and change the same services.

stdout carries protocol messages only: nothing else in this process may print.
"""

import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from . import __version__, config, units
from .common import SvcError, check_name

# Newest first; an unknown version from the client gets the newest.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = """\
svc-runner runs named commands (dev servers, workers, watchers) in the
background as systemd user units. Services are defined in a TOML file and
keep running after this session ends; `pre` commands run before a service
and `post` commands after it ends. Use list_services to see what exists and
what is running, start_services/stop_services/restart_services to control
them, and service_logs to read their output (the systemd journal)."""

NAMES = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Service names, as list_services shows them.",
}
COMMANDS = {"type": "array", "items": {"type": "string"}}


# ---------------------------------------------------------------- tools


def list_services(args: dict) -> dict:
    rows = units.statuses(config.load())
    if _bool(args, "running_only"):
        rows = [r for r in rows if r.running or r.state.startswith("failed")]
    return {"config": str(config.path()), "services": [asdict(r) for r in rows]}


def start_services(args: dict) -> dict:
    names = _names(args)
    services = config.load()
    outcomes = [units.Outcome(n, False, f"not in {config.path()}") for n in names
                if n not in services]
    outcomes += units.start([services[n] for n in names if n in services])
    return _outcomes(outcomes)


def stop_services(args: dict) -> dict:
    if _bool(args, "all"):
        return _outcomes(units.stop(units.loaded_names()))
    return _outcomes(units.stop(_names(args)))


def restart_services(args: dict) -> dict:
    names = _names(args)
    stopped = units.stop(names)
    started = start_services({"names": names})["results"]
    return {"stopped": _outcomes(stopped)["results"], "started": started,
            "ok": all(o.ok for o in stopped) and all(o["ok"] for o in started)}


def service_logs(args: dict) -> dict:
    name = check_name(_str(args, "name"))
    lines = args.get("lines", 100)
    if not isinstance(lines, int) or not 1 <= lines <= 5000:
        raise SvcError("lines must be a whole number from 1 to 5000")
    argv = units.journal_argv(name, lines) + ["-o", "short-iso"]
    r = subprocess.run(argv, text=True, capture_output=True)
    if r.returncode:
        raise SvcError(r.stderr.strip() or f"journalctl exited with {r.returncode}")
    return {"name": name, "logs": r.stdout}


def add_service(args: dict) -> dict:
    d = args.get("dir")
    if d is not None and not isinstance(d, str):
        raise SvcError("dir must be a string")
    workdir = Path(d).expanduser().resolve() if d else Path.cwd()
    svc, replaced = config.add(
        _str(args, "name"), _str(args, "cmd"), workdir,
        pre=_strs(args, "pre"), post=_strs(args, "post"), force=_bool(args, "replace"),
    )
    return {"replaced": replaced, "service": asdict(svc)}


def remove_services(args: dict) -> dict:
    names = _names(args)
    config.remove(names)
    running = {s.name for s in units.statuses({}) if s.running}
    return {"removed": names, "still_running": [n for n in names if n in running]}


TOOLS = {
    "list_services": (
        list_services,
        "List every configured service with its state (running, stopped, starting, "
        "stopping, failed (...)), PID, uptime, directory, command and pre/post "
        "commands. Also lists svc-runner units still loaded but no longer in the config.",
        {"running_only": {"type": "boolean", "description": "Only running or failed services."}},
        [],
    ),
    "start_services": (
        start_services,
        "Start services in the background. Waits for their `pre` commands, then about a "
        "second to catch commands that exit at once; a failure includes recent log lines.",
        {"names": NAMES},
        ["names"],
    ),
    "stop_services": (
        stop_services,
        "Stop services, killing each one's whole process tree. Also clears a failed state.",
        {"names": NAMES,
         "all": {"type": "boolean", "description": "Stop everything svc-runner started."}},
        [],
    ),
    "restart_services": (
        restart_services,
        "Stop, then start services.",
        {"names": NAMES},
        ["names"],
    ),
    "service_logs": (
        service_logs,
        "Recent output of a service from the systemd journal, with timestamps. Covers its "
        "earlier runs too, and the output of its pre and post commands.",
        {"name": {"type": "string"},
         "lines": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 100}},
        ["name"],
    ),
    "add_service": (
        add_service,
        "Add a service to the config. It is not started.",
        {"name": {"type": "string", "description": "Letters, digits, '-' and '_'."},
         "cmd": {"type": "string", "description": "Shell command, run with bash -c in dir."},
         "dir": {"type": "string",
                 "description": "Working directory; defaults to this server's directory."},
         "pre": {**COMMANDS, "description": "Run in order before cmd; if one fails, "
                 "cmd doesn't start."},
         "post": {**COMMANDS, "description": "Run in order after cmd ends, however it ends."},
         "replace": {"type": "boolean",
                     "description": "Replace an existing service of that name."}},
        ["name", "cmd"],
    ),
    "remove_services": (
        remove_services,
        "Remove services from the config. Running ones keep running until stopped.",
        {"names": NAMES},
        ["names"],
    ),
}


# ---------------------------------------------------------------- protocol


def serve() -> int:
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            _send({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": f"parse error: {e}"}})
            continue
        reply = handle(msg)
        if reply is not None:
            _send(reply)
    return 0


def handle(msg) -> dict | None:
    """The reply to one message, or None for notifications and responses."""
    if not isinstance(msg, dict) or "method" not in msg:
        if isinstance(msg, dict) and "id" in msg:
            return None  # a response to a request we never send
        return _error(None, -32600, "invalid request")
    if "id" not in msg:
        return None  # notification, e.g. notifications/initialized
    mid, method, params = msg["id"], msg["method"], msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(mid, {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "svc-runner", "version": __version__},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": [
            {"name": name, "description": desc,
             "inputSchema": {"type": "object", "properties": props, "required": req}}
            for name, (_, desc, props, req) in TOOLS.items()
        ]})
    if method == "tools/call":
        tool = TOOLS.get(params.get("name"))
        if tool is None:
            return _error(mid, -32602, f"unknown tool {params.get('name')!r}")
        args = params.get("arguments") or {}
        try:
            if not isinstance(args, dict):
                raise SvcError("arguments must be an object")
            data = tool[0](args)
        except SvcError as e:
            return _result(mid, {"content": [{"type": "text", "text": str(e)}], "isError": True})
        except Exception as e:  # keep serving; the agent sees what went wrong
            text = f"internal error: {type(e).__name__}: {e}"
            return _result(mid, {"content": [{"type": "text", "text": text}], "isError": True})
        return _result(mid, {
            "content": [{"type": "text", "text": json.dumps(data, indent=2)}],
            "structuredContent": data,
            "isError": data.get("ok") is False,
        })
    return _error(mid, -32601, f"method not found: {method}")


# ---------------------------------------------------------------- helpers


def _send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def _result(mid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _outcomes(outcomes: list[units.Outcome]) -> dict:
    return {"ok": all(o.ok for o in outcomes), "results": [asdict(o) for o in outcomes]}


def _str(args: dict, key: str) -> str:
    v = args.get(key)
    if not isinstance(v, str) or not v.strip():
        raise SvcError(f"{key} must be a non-empty string")
    return v


def _strs(args: dict, key: str) -> list[str]:
    v = args.get(key, [])
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise SvcError(f"{key} must be a list of strings")
    return v


def _bool(args: dict, key: str) -> bool:
    v = args.get(key, False)
    if not isinstance(v, bool):
        raise SvcError(f"{key} must be true or false")
    return v


def _names(args: dict) -> list[str]:
    names = _strs(args, "names")
    if not names:
        raise SvcError("give at least one service name")
    return [check_name(n) for n in dict.fromkeys(names)]
