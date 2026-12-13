# CrewAI tool

Extract the [Beta 2 source ZIP](https://github.com/Xinbo-Liu/dawnray-runtime/releases/download/v0.1.0b2/dawnray-runtime-0.1.0b2-source.zip) for the demo script. From its root, install the packages from PyPI and run the demo in a fresh Python 3.12 environment.

```sh
python -m pip install dawnray-runtime==0.1.0b2 "crewai~=1.15.52"
python integrations/crewai/demo.py
```

The offline demo commits a simulated comment before losing its reply. A fresh tool recovers the ID by reading the simulated service. A third call uses the stored result. It exercises CrewAI's sync, async and structured tool entry points without a model.

Bind [RecoveryTool](dawnray_crew.py) once per host-owned action. Give it a Pydantic `args_schema` with JSON fields, an async handler taking the execution reference and validated keyword arguments, and a stable service and tenant scope. Return text on success. Raise on failure. Pass `authorize` to recheck access.

Add the tool to the agent and use `Crew(..., cache=False)` so a framework cache hit cannot bypass authorization or cross business keys. Recreate bindings from trusted host configuration on restart. The journal protects one tool operation. CrewAI handles its own workflow and exception policies.
