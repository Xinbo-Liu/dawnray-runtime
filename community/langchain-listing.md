# LangChain integration listing

A [PyPI release](https://pypi.org/project/langchain-dawnray/) and a LangChain directory listing are separate steps. Review the [publication guide](https://docs.langchain.com/oss/python/contributing/publish-langchain) before using the [official submission form](https://github.com/langchain-ai/docs/issues/new?template=06-integration-submission.yml).

## Verify the public release

Choose a published release and replace `VERSION` below with the package version, without the tag prefix `v`. In a clean Python 3.12+ environment outside the repository, install the adapter alone. Both installed versions must match the selected release.

```sh
python -m pip install --index-url https://pypi.org/simple "langchain-dawnray==VERSION"
python -m pip check
python -I -c "from importlib.metadata import version; print(version('langchain-dawnray'), version('dawnray-runtime'))"
python -I -c "from langchain_dawnray import DawnrayToolNode; from langchain_dawnray.middleware import RecoveryMiddleware"
```

Use the same version in the documentation URL below. Open the tagged middleware guide without signing in and follow its example using the corresponding source release before confirming the form requirements.

| Form field                 | Entry                                                                                                                        |
|----------------------------|------------------------------------------------------------------------------------------------------------------------------|
| Display name               | Dawnray                                                                                                                      |
| Language                   | Python                                                                                                                       |
| Component                  | middleware                                                                                                                   |
| PyPI package               | langchain-dawnray                                                                                                            |
| Documentation              | `https://github.com/Xinbo-Liu/dawnray-runtime/blob/vVERSION/integrations/langchain/middleware.md`                            |
| Source repository          | `Xinbo-Liu/dawnray-runtime`                                                                                                  |
| Short provider description | Dawnray records tool calls, reuses saved receipts and pauses unconfirmed writes for verification in LangChain and LangGraph. |

Request an external listing. The maintainer starts the docs automation after reviewing the issue. Check the generated package name and documentation link. Avoid submitting a second issue or a manual listing pull request for the same package.
