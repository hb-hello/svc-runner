"""svc-runner: start/stop named commands as transient systemd user units.

Modules:
    config  the services TOML file: loading, validating, editing it in place
    units   running services as systemd user units and reading their state
    cli     the `svc` command: argument parsing and terminal output

config and units return data and raise SvcError rather than printing, so
other frontends can use them the same way the CLI does.
"""

__version__ = "0.1.0"
