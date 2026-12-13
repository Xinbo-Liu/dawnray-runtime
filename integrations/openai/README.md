# OpenAI Agents SDK

Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the demo script. From its root, install the packages from PyPI and run the demo in a fresh Python 3.12 environment.

```sh
python -m pip install dawnray-runtime==0.1.0b2 "openai-agents~=0.27.0" "pydantic>=2.12,<3"
python integrations/openai/demo.py
```

The offline demo uses the SDK's `Runner` with two local model responses that select the same `FunctionTool` under distinct call IDs. Both resolve to a single local CI read. To include a live model, configure the SDK credentials in your environment, then run `python integrations/openai/demo.py --model MODEL_ID` with a model that supports required tool use. This sends the sample prompt and tool schema to the configured provider and can incur charges. The CI tool stays local. If your HTTP client uses a SOCKS proxy, install `socksio` in this environment.

[recovery_tool](dawnray_agents.py) binds one host-selected action to a tool. Add the returned object to `Agent(tools=[...])`. Bind a new key for a new action and a separate scope for each tenant and service. Use explicit, required JSON fields in the Pydantic schema. The handler receives the stable reference and validated input. Return a string on success and raise on uncertainty. A tool failure can abort the run. In SDK 0.27 the Runner can wrap an exception in `UserError`. Inspect its `__cause__` for the original error, including `ToolOutcomeUnknown`.

Defaults block unconfirmed writes on re-entry. Use `authorize` for current permission checks and `reconcile` for read-only lookup. Model call IDs do not decide business identity. Other tools and the SDK's model loop remain independent.
