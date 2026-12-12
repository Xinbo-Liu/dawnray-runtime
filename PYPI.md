# Dawnray Runtime

Dawnray lets a Python agent pick up an interrupted task after a service restart. The model chooses which tools to call. Dawnray runs those tools, saves the results and passes them back to the model.

Python 3.12+ · Standard library only · MIT · Beta

## Where does the agent pick up?

A model can request several actions in a single turn. Dawnray saves the list before running the first tool. It records each call as it starts and saves the result when the tool returns.

When your application reloads the saved progress, Dawnray reuses the results it already has. If the worker stopped between calls, it continues with the next one.

If the worker stopped during a call, the tool might have succeeded before the worker could save the result. A code review agent can safely read a CI check again. Retrying a request to post a pull request comment could duplicate the comment.

## Choosing when to retry

If a call started but its result is unknown, Dawnray stops by default. You can allow retries for specific operations. Every agent that uses the tool follows those rules.

```python
from dawnray_runtime.tool_catalog import ToolOperation

operations = (
    ToolOperation("read_check", recovery="safe_retry"),
    ToolOperation("post_summary", recovery="block_unknown"),
)
```

With these settings, Dawnray can read a check again. If the worker lost the reply after posting a summary, Dawnray stops the job with `tool_result_unknown` so the application can check whether the comment appeared.

## Connecting your application

`RuntimeEngine` runs the agent with your model client, tools, authorization checks and a journal that saves progress. To resume a task, use the same Dawnray version that saved it. Load the latest committed snapshot with `loads_snapshot` and pass it to a new engine. The source distribution includes an integration guide in English and Simplified Chinese.

## Versions

Beta versions have a suffix such as `b1`. Stable versions use three numbers, such as `1.2.0`. Each source distribution includes the changelog for that version.
