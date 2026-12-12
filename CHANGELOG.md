# Changelog

## 0.1.0b1 · Beta

Dawnray's first public Beta lets Python agents resume a task after a restart, even when the model requested several tool calls in one turn.

### Recovery

- Dawnray saves the plan before the first call. After a restart, it reuses saved results and continues with the next unfinished call.
- If a call started but its result is unknown, the job stops for review by default. Set `safe_retry` on operations that can run again. Retries keep the execution ID so a service can recognize a repeated request.
- Child jobs share the parent's deadline and call limits. The engine rechecks access before resuming work.

### Installation

Use Python 3.12 or later. Download the wheel from the release assets and run the following command in the download directory.

```sh
python -m pip install --no-index --no-deps ./dawnray_runtime-0.1.0b1-py3-none-any.whl
```

Import the package as `dawnray_runtime`. The source archive includes integration guides in English and Simplified Chinese. Finish existing tasks with the version that saved their snapshots.

## 0.1.0a6 · Alpha

### Recovery

- When a retry is rejected before dispatch, the job retains the unconfirmed call, records `tool_result_unknown` and leaves later calls pending.
- If a child tool loses its reply, `run()` propagates the connection error. On recovery, the engine checks the original plan, current access and remaining budget before reusing the execution ID. Closing the parent leaves unresolved child calls blocked for reconciliation.
- If a child is cancelled independently, `run()` raises `asyncio.CancelledError` even when the parent only checks progress. Normal parent completion still closes its children.

### Model requests and packaging

- Ordinary and structured requests share a UTF-8 byte check before model dispatch. Model adapters check provider limits.
- Stream observers allow cancellation to reach the caller. Nested content receivers propagate the original error.
- Release verification compares the checkout, source ZIP, source distribution and wheel before installation. It checks both distributions against the committed package description, including when the version stays the same.
- The build checks the release stage in both READMEs, the package description, the development status classifier and this changelog. Public releases start with Beta. Publishing to PyPI requires a separate opt-in.

### Documentation

- The guides and six offline examples follow a pull request review, from reading CI checks to recovering a comment after a lost reply.

## 0.1.0a5 · Alpha

### Runtime

- A model turn's tool calls are saved as a batch before dispatch. Recovery reuses confirmed results and blocks on an unknown outcome by default.
- Structured requests retain their schema when history is folded. The engine rejects tool calls in structured answers and checks the request size before charging an attempt.
- Recovery can validate a saved answer again if its terminal state is pending. Regression coverage includes cancellation during a child save and loss of the final commit acknowledgment.

### Package

- The distribution is `dawnray-runtime` and the Python import is `dawnray_runtime`. Upgrading from earlier previews involves reinstalling the package in a clean environment and updating imports.
- The source distribution includes offline demonstrations of cross-process recovery and deduplication of repeated writes.

## Version compatibility

Dawnray supports Python 3.12 and later. Resume each task with the version that wrote its snapshot.
