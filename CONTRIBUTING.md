# Contributing

A useful change description connects a goal to observable behavior. For recovery work, include the state before interruption, the saved progress and the expected outcome after a restart. [Security reports](SECURITY.md) use a private channel.

## Local checks

Use Python 3.12 or later in a clean checkout. Set `PYTHONPATH` to `src` with `export PYTHONPATH=src` in Bash or zsh, or `$env:PYTHONPATH = "src"` in PowerShell. The same commands then work in either shell.

```sh
python -m unittest discover -s tests
python examples/03_crash_recovery.py
python examples/06_idempotent_retry.py
```

## Pull requests

- Base public contributions on `main` and mention the version you tested. Maintainers review changes with the development branch and include accepted work in a scheduled Beta or stable release. Release notes credit contributors.
- Describe the change and the checks you ran. Use synthetic inputs for reproductions.
- For recovery changes, serialize and reload a snapshot in a test. Check the recorded attempts, actual tool invocations, saved result and job status.
- Keep the [English](README.md) and [Chinese](README.zh-CN.md) READMEs, both integration guides, the [package description](PYPI.md) and the [changelog](CHANGELOG.md) consistent with changes to the API or runtime behavior.
- The runtime uses the standard library. Type checking and packaging tools run in the development environment.

CI checks types, builds a single wheel and installs it offline on Linux, Windows and macOS. Each system runs the tests, source examples and documentation snippets. The [release guide](RELEASING.md) describes the same checks for a local build.
