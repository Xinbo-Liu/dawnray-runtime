# LangChain integration listing

Use the [official submission form](https://github.com/langchain-ai/docs/issues/new?template=06-integration-submission.yml) **after** the matching adapter package and documentation are publicly available. Check the [current publication guide](https://docs.langchain.com/oss/python/contributing/publish-langchain) first.

## Verify the public release

Use a clean Python 3.12 environment outside the checkout. Select the published adapter version and confirm that its exact runtime dependency resolves from the public index. The following commands apply to the Beta 2 candidate once published.

```sh
python -m pip install --index-url https://pypi.org/simple "langchain-dawnray==0.1.0b2"
python -m pip check
python -I -c "from langchain_dawnray import DawnrayToolNode; from langchain_dawnray.middleware import RecoveryMiddleware"
```

Open the public version of the middleware guide without signing in. Follow its example from the matching release. Use the tagged public URL if the default branch has moved. Leave confirmations unchecked until these checks succeed.

| Form field | Entry |
| --- | --- |
| Display name | Dawnray |
| Language | Python |
| Component | middleware |
| PyPI package | langchain-dawnray |
| Documentation after promotion | `https://github.com/Xinbo-Liu/dawnray-runtime/blob/v0.1.0b2/integrations/langchain/middleware.md` |
| Source repository | `Xinbo-Liu/dawnray-runtime` |
| Short provider description | Dawnray records tool calls, reuses saved receipts and pauses unconfirmed writes for verification in LangChain and LangGraph. |

Request an external listing. The maintainer starts the docs automation after reviewing the issue. Check the generated package name and documentation link. Avoid submitting a second issue or a manual listing pull request for the same package.
