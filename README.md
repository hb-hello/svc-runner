# svc-runner

Start and stop named commands as transient systemd user units. You give each
command a name, and `svc start api` runs it in the background. systemd holds
all the state: every service runs as `svcrunner-<name>.service` under
`svcrunner.slice`, logs go to the journal, and stopping a service kills its
whole process tree. Python standard library only, needs Python 3.11+.

## Config

The config lives at `~/.config/svc-runner/services.toml`. Set
`$SVC_RUNNER_CONFIG` to use a different file.

```toml
[api]
dir = "~/devel/api"               # optional, defaults to ~
cmd = "direnv exec . uv run api"  # run with bash -c in dir
```

## Usage

```
svc                      list services: state, PID, uptime, command (same as svc ls)
svc ls -r | --json       only running/failed services | JSON output for scripts
svc start NAME...        start in the background
svc stop NAME... | -a    stop the named services | stop everything svc-runner started
svc restart NAME...      stop, then start
svc logs NAME [-f]       show the journal (-f follows it)
svc status NAME          systemctl status
svc add NAME 'CMD' [-d DIR]   add a service; DIR defaults to the current directory
svc rm NAME...           remove from the config (running services keep running)
svc edit                 open the config in $EDITOR
```

`svc add` and `svc rm` edit the TOML text in place, so your comments survive.
Before writing, they parse the result again and refuse to save if it doesn't
match what they meant to write.

User units stop when you log out of your last session. To keep them running
after logout, enable lingering (`loginctl enable-linger`).

## Layout

```
src/svc_runner/
  config.py   the services TOML file: load, validate, edit it in place
  units.py    run services as systemd user units, read their state
  cli.py      the `svc` command: argument parsing and terminal output
  common.py   SvcError and name validation, shared by config and units
```

`config` and `units` return data and raise `SvcError` instead of printing, so
another frontend, such as a web UI, can use them the same way the CLI does.

## Install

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
- With Nix: `nix profile install github:hb-hello/svc-runner`, or use
  `packages.<system>.default` from this flake.
- With uv or pipx: `uv tool install .` or `pipx install .`
