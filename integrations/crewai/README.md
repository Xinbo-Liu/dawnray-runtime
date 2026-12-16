# CrewAI tool

Run the demo from the repository root in a fresh Python 3.12 environment. The command installs the local runtime and the optional dependencies for this example.

```sh
python -m pip install . "crewai~=1.15.52"
python integrations/crewai/demo.py
```

The offline demo commits a simulated comment before losing its reply. A fresh tool recovers the ID by reading the simulated service. A third call uses the stored result. It exercises CrewAI's sync, async and structured tool entry points without a model.

Bind [RecoveryTool](dawnray_crew.py) once per host-owned action. Give it a Pydantic `args_schema` with JSON fields, an async handler taking the execution reference and validated keyword arguments, and a stable service and tenant scope. Return text on success. Raise on failure. Pass `authorize` to recheck access.

Add the tool to the agent and use `Crew(..., cache=False)` so a framework cache hit cannot bypass authorization or cross business keys. Recreate bindings from trusted host configuration on restart. The journal protects one tool operation. CrewAI handles its own workflow and exception policies.
