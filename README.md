# svc-runner

Start and stop named commands as transient systemd user units. You give each
command a name, and `svc start api` runs it in the background. systemd holds
all the state: every service runs as `svcrunner-<name>.service` under
`svcrunner.slice`, logs go to the journal, and stopping a service kills its
whole process tree. Python standard library only, needs Python 3.11+.

Use it from the command line, from AI agents over [MCP](https://github.com/hb-hello/svc-runner#mcp), or from the
[Noctalia bar plugin](https://github.com/hb-hello/svc-runner/tree/main/noctalia) in this repo.

## Config

The config lives at `~/.config/svc-runner/services.toml`. Set
`$SVC_RUNNER_CONFIG` to use a different file.

```toml
[api]
dir = "~/devel/api"               # optional, defaults to ~
cmd = "direnv exec . uv run api"  # run with bash -c in dir
pre = "podman start api-db"       # optional: before cmd (systemd ExecStartPre)
post = "podman stop api-db"       # optional: after cmd ends (systemd ExecStopPost)
```

`pre` and `post` take a string, or a list of strings run in order. They run
with bash in `dir`, and their output goes to the service's journal.

- `pre`: if it fails, `cmd` doesn't start and the service shows as failed.
  `svc start` waits for `pre` to finish (up to 5 minutes).
- `post`: runs after `cmd` ends, however it ends: stopped, crashed, exited on
  its own, or never started because `pre` failed. `$SERVICE_RESULT`,
  `$EXIT_CODE` and `$EXIT_STATUS` tell it what happened.

## Usage

```
svc                      list services: state, PID, uptime, command (same as svc ls)
svc ls -r | --json       only running/failed services | JSON output for scripts
svc start NAME...        start in the background
svc stop NAME... | -a    stop the named services | stop everything svc-runner started
svc restart NAME...      stop, then start
svc logs NAME [-f]       show the journal (-f follows it)
svc status NAME          systemctl status
svc add NAME 'CMD' [-d DIR] [--pre CMD] [--post CMD]
                         add a service; DIR defaults to the current directory
svc rm NAME...           remove from the config (running services keep running)
svc edit                 open the config in $EDITOR
svc mcp                  run an MCP server on stdin/stdout, for AI agents
```

`svc add` and `svc rm` edit the TOML text in place, so your comments survive.
Before writing, they parse the result again and refuse to save if it doesn't
match what they meant to write.

User units stop when you log out of your last session. To keep them running
after logout, enable lingering (`loginctl enable-linger`).

## On-change hooks

Programs that show service state, such as a bar widget, can be told when it
changes instead of polling. Put executable files in
`~/.config/svc-runner/on-change.d/` (next to the config file). Each one runs
as `HOOK EVENT NAME`:

| EVENT | when |
| --- | --- |
| `started` | the service's process has launched (not necessarily ready yet) |
| `stopped` | it was stopped: `svc stop`, `systemctl stop`, or a signal systemd counts as clean (TERM, INT, HUP, PIPE) |
| `exited` | it ended on its own with status 0 |
| `failed` | anything else: non-zero exit, crash, `kill -9`, OOM kill, `pre` failed, stop timeout |
| `config` | `svc add`, `svc rm` or `svc edit` changed its entry |

```sh
#!/bin/sh
# ~/.config/svc-runner/on-change.d/notify
[ "$1" = failed ] && notify-send "svc: $2 failed" "$SERVICE_RESULT $EXIT_STATUS"
```

- The service events run inside the unit, after the service's own `post`, so
  they fire however the change happened, even without svc. systemd's
  `$SERVICE_RESULT`, `$EXIT_CODE` and `$EXIT_STATUS` are set for them.
- The hooks folder is read at each event, so new hooks apply to services that
  are already running. Services started by an older svc have no hook lines:
  restart them once.
- A failing hook never affects the service, and each hook gets 10 seconds.
  `chmod -x` a hook to turn it off. Its output goes to the user journal.
- When the unit is still finishing (`starting`, `stopping`), a hook that
  reads `svc ls --json` right away may see that state. Check again shortly.

## MCP

`svc mcp` serves the same operations to AI agents over MCP's stdio transport,
with no extra dependencies. Its tools: `list_services`, `start_services`,
`stop_services`, `restart_services`, `service_logs`, `add_service` and
`remove_services`. Agents and people share the same config and the same units.

```sh
claude mcp add svc -- svc mcp
```

## Layout

The Python package is in [`src/svc_runner/`](https://github.com/hb-hello/svc-runner/tree/main/src/svc_runner):

```
src/svc_runner/
  config.py   the services TOML file: load, validate, edit it in place
  units.py    run services as systemd user units, read their state
  hooks.py    on-change hooks: the script units run, and running them from svc
  cli.py      the `svc` command: argument parsing and terminal output
  mcp_server.py  `svc mcp`: the MCP server
  common.py   SvcError and name validation, shared by config and units
```

`config` and `units` return data and raise `SvcError` instead of printing, so
another frontend, such as a web UI, can use them the same way the CLI does.

[`noctalia/`](https://github.com/hb-hello/svc-runner/tree/main/noctalia) is the Noctalia bar plugin, and
[`scripts/sync-plugin`](https://github.com/hb-hello/svc-runner/blob/main/scripts/sync-plugin) copies it into a
checkout of Noctalia's community plugins repo.

## Install

- From PyPI: `uv tool install svc-runner` or `pipx install svc-runner`
- With Nix: `nix profile install github:hb-hello/svc-runner`, or use
  `packages.<system>.default` from [this flake](https://github.com/hb-hello/svc-runner/blob/main/flake.nix).
- From a checkout: `uv tool install .` or `pipx install .`
- From a checkout, for development, without Nix: `python -m svc_runner` from
  `src/`, or `uv tool install -e .` / `pipx install -e .`
- From a checkout, for development, with Nix: an editable package, where
  imports come straight from `src/`, so edits apply without reinstalling:
  ```nix
  (python3Packages.mkPythonEditablePackage {
    pname = "svc-runner";
    version = "0.1.0";
    root = "/path/to/svc-runner/src";
    scripts.svc = "svc_runner.cli:main";
  })
  ```
