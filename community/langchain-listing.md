# LangChain integration listing

[langchain-dawnray](https://pypi.org/project/langchain-dawnray/0.1.0b2/) is available on PyPI. A LangChain directory listing is a separate step. Review the [publication guide](https://docs.langchain.com/oss/python/contributing/publish-langchain) before using the [official submission form](https://github.com/langchain-ai/docs/issues/new?template=06-integration-submission.yml).

## Verify the public release

In a clean Python 3.12+ environment outside the repository, install the adapter alone. Both packages should report `0.1.0b2`.

```sh
python -m pip install --index-url https://pypi.org/simple "langchain-dawnray==0.1.0b2"
python -m pip check
python -I -c "from importlib.metadata import version; print(version('langchain-dawnray'), version('dawnray-runtime'))"
python -I -c "from langchain_dawnray import DawnrayToolNode; from langchain_dawnray.middleware import RecoveryMiddleware"
```

Open the [tagged middleware guide](https://github.com/Xinbo-Liu/dawnray-runtime/blob/v0.1.0b2/integrations/langchain/middleware.md) without signing in. Follow its example using the corresponding source release before confirming the form requirements.

| Form field                 | Entry                                                                                                                        |
|----------------------------|------------------------------------------------------------------------------------------------------------------------------|
| Display name               | Dawnray                                                                                                                      |
| Language                   | Python                                                                                                                       |
| Component                  | middleware                                                                                                                   |
| PyPI package               | langchain-dawnray                                                                                                            |
| Documentation              | `https://github.com/Xinbo-Liu/dawnray-runtime/blob/v0.1.0b2/integrations/langchain/middleware.md`                            |
| Source repository          | `Xinbo-Liu/dawnray-runtime`                                                                                                  |
| Short provider description | Dawnray records tool calls, reuses saved receipts and pauses unconfirmed writes for verification in LangChain and LangGraph. |

Request an external listing. The maintainer starts the docs automation after reviewing the issue. Check the generated package name and documentation link. Avoid submitting a second issue or a manual listing pull request for the same package.
