# Contributing

A useful change description connects a goal to observable behavior. For recovery work, include the state before interruption, the saved progress and the expected outcome after a restart. [Security reports](SECURITY.md) use a private channel.

## Local checks

For the published packages, see [installation](README.md#installation). To test local changes, start in the repository root with a fresh Python 3.12+ virtual environment. Install the checkout in editable mode.

```sh
python -m pip install -e .
python -m unittest discover -s tests
python examples/03_crash_recovery.py
python examples/06_idempotent_retry.py
python examples/07_lost_reply.py
```

For changes to the adapter, install both local projects in the same environment. The final command runs the cross-process example with its optional checkpoint backend.

```sh
python -m pip install -e . -e ./integrations/langchain "langgraph-checkpoint-sqlite>=3.2,<4"
python -m unittest discover -s integrations/langchain/tests
python integrations/langchain/examples/disk_recovery.py
```

## Pull requests

- Base public contributions on `main` and mention the version you tested. Maintainers review changes for a scheduled Beta or stable release and credit contributors in the release notes.
- Describe the change and the checks you ran. Use synthetic inputs for reproductions.
- For recovery changes, serialize and reload a snapshot in a test. Check the recorded attempts, actual tool invocations, saved result and job status.
- For read-only inspection, compare the journal before and after the lookup. Use independent provider records to distinguish registration, dispatch, acceptance and delivery. Do not include private receipts or business keys in failure reports.
- Keep the [English](README.md) and [Chinese](README.zh-CN.md) READMEs, both integration guides, the [runtime](PYPI.md) and [adapter](integrations/langchain/README.md) package descriptions and the [changelog](CHANGELOG.md) consistent with the APIs and installation commands. Use the [release checklist](RELEASING.md#prepare-a-version) for version updates.
- The runtime uses only the Python standard library. Install type checking and packaging tools separately for local checks.

For each pull request and push to `main`, CI builds the core and adapter together. Linux, Windows and macOS (ARM64) verify the same files. Each system checks the core offline, including the restart scenarios, examples and documentation snippets, then installs the adapter and runs framework tests and a cross-process graph. Only a successful `main` push can supply the files for a release. See the [release guide](RELEASING.md) for local checks and publication.

## Integration feedback

The [roadmap](docs/roadmap.md) lists the practical questions behind each trial. Use the Integration feedback form for setup friction or a redacted example. Use the bug form for a specific regression. If you contribute an adapter, include one replay against a provider that can record a write before losing the reply.
