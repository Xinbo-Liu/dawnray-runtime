# MCP client

Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the demo script. From its root, install the packages from PyPI and run the demo in a fresh Python 3.12 environment.

```sh
python -m pip install dawnray-runtime==0.1.0b2 "mcp>=2.3,<3"
python integrations/mcp/demo.py
```

The demo connects an in-process MCP server and client. Two business actions produce two writes, including one whose reply is lost. Reopening the same SQLite file returns the first receipt and blocks the uncertain write.

Reuse [call_tool](dawnray_mcp.py) with a connected `mcp.Client`. Scope each key to the authenticated tenant and server. Choose the business key before sending the request and keep it across retries. Provide `authorize` to recheck access. The journal contains private inputs and complete MCP results, including metadata.

The server receives the execution reference in `_meta["dawnray/execution-ref"]`. Only select `safe_retry` for repeatable operations or services that actually deduplicate. MCP annotations alone cannot establish this. SDK transport and elicitation behavior remain under the client's control.

Errors and incomplete replies leave the outcome unconfirmed. On re-entry a read-only `reconcile(reference)` can return the original successful `CallToolResult`, `NotApplied()` for authoritative proof of no effect, or `None` to stay blocked.
