# Dawnray releases

Day-to-day development and Alpha testing stay in the private repository. Each public update is a reviewed Beta or stable version with its own source, documentation, installation files and release notes. The first public commit is the first approved Beta.

## Prepare a version

Set `project.version` and the development status classifier in `pyproject.toml`. Update the stage next to the license in both READMEs and [the package description](PYPI.md). Put the current version first in the [changelog](CHANGELOG.md), using a heading such as `## 0.1.0b1 · Beta`. The first entry supplies the GitHub release notes. Include upgrade guidance and contributor credits there.

| Stage  | Version pattern | Development status      | Distribution      |
|--------|-----------------|-------------------------|-------------------|
| Alpha  | `X.Y.ZaN`       | `3 - Alpha`             | Internal checks   |
| Beta   | `X.Y.ZbN`       | `4 - Beta`              | GitHub prerelease |
| Stable | `X.Y.Z`         | `5 - Production/Stable` | GitHub release    |

Review the integration guides, examples, supported Python versions and [security policy](SECURITY.md) alongside any change in behavior. Finish outstanding tasks on the runtime version that saved their snapshots.

## Build locally

Start in a clean Git checkout with Python 3.12 or later and an empty `dist/` directory. Run `python -I scripts/build_release.py --check-only` to check the committed version and documentation without producing any files. Installing the build tools can use the network.

```sh
python -m pip install build mypy twine
python -m mypy --python-version 3.12 src scripts
python -I scripts/build_release.py
python -I scripts/verify_release.py
```

The build reads `HEAD` and writes four files to `dist/`.

| File                | Contents                                                             |
|---------------------|----------------------------------------------------------------------|
| Source ZIP          | Tracked files from the Git tree, without commit history              |
| Source distribution | Package sources, license, documentation, scripts, tests and examples |
| Wheel               | Installable runtime built from the source distribution               |
| `SHA256SUMS.txt`    | SHA-256 digests of the three archives                                |

The default build omits project URLs. For a Beta or stable build, `--repository OWNER/dawnray-runtime` adds the confirmed public links to the exported package metadata. The checkout stays unchanged. Pass `--tag` with the exact version prefixed with `v` to pin the documentation and changelog links to that release. Untagged public builds link to `main`.

## Verify a candidate

The verifier checks the digests and compares the source ZIP with the checkout and, when Git is available, the committed tree. It checks the source distribution against the ZIP and the wheel against the package sources and license.

Before installation, it compares the summary, Python requirement and other package metadata in both distributions with `pyproject.toml`. It reads the project description from the file named by `project.readme` and compares it with both `METADATA` and `PKG-INFO`. Windows and Unix line endings are equivalent. The public project links must agree across the two distributions.

For an offline check outside Git, match the download digest to the CI artifact record. Extract the source ZIP, put all four files in `dist/` under the extracted root and run `python -I scripts/verify_release.py` there. The verifier installs the wheel in a temporary environment and runs the tests, examples and documentation snippets from the source distribution.

Use `python -m twine check --strict` with the wheel and source distribution paths to check the package description.

## Prepare the public repository

Maintain `dawnray-runtime` under the maintainer’s personal GitHub account. Keep the development repository private. Use an independent Git history for public releases.

Set the public repository's `PUBLIC_REPOSITORY` Actions variable to its full `OWNER/dawnray-runtime` name. Enable private vulnerability reporting. Protect `main` and release tags matching `v*`. Configure reviewers and restrict deployments to release tags in the `github-release` environment.

## Promote a reviewed version

1. Freeze the candidate commit. Check the version, source ZIP, license, attribution, public commit identity, documentation and test data. Inspect the full tree for private information. Verify the same pair of wheels on Linux, Windows and macOS.
2. Export the reviewed source ZIP. For the first release, commit its contents as a new root. For later releases, start from public `main`, reconcile contributions and review the complete diff, including removed files. Each release adds one commit to the public history. Keep the mapping between the private candidate and public commit in the private repository.
3. Compare the proposed public Git tree with the approved tree before pushing. Resolve any differences in development and repeat verification. After the public build passes, tag the approved public commit `v<VERSION>`. Pushing a tag runs verification only.
4. Run **Verify runtime** manually on the protected tag. Leave `publish_tag` blank for verification only. Repeat the exact tag in `publish_tag` to request a GitHub release. Leave `publish_pypi` off for GitHub alone.
5. The manual run builds both packages once. Each platform first checks the runtime offline and then installs the adapter with framework dependencies. Review both artifacts, links, checksums and release notes before approving `github-release`. GitHub receives the four core files plus the adapter wheel, source distribution and `LANGCHAIN-SHA256SUMS.txt`. A Beta is marked as a prerelease and leaves the latest stable release in place.

## Optional PyPI upload

Configure a PyPI trusted publisher for the personal owner, public repository, `verify.yml` and the `pypi` environment. Restrict that environment to release tags and configure its own reviewers.

When planning a release to both destinations, select `publish_pypi` during the manual run. After the GitHub release succeeds, check its digests before approving `pypi`. The job uploads the same wheel and source distribution using OIDC. Verify the version on the package index. If this step fails, check the index and rerun only the failed upload job with the original artifacts.

## Optional LangChain distribution

The [adapter](integrations/langchain/README.md) has the same version as the runtime and declares an exact dependency on it. The release check validates both declarations against the committed source. To reproduce CI, use these commands in place of the core-only build and verification above. Start with empty output directories.

```sh
python -I scripts/build_release.py --adapter-dir ../adapter-dist
python -m twine check --strict dist/*.whl dist/*.tar.gz ../adapter-dist/*.whl ../adapter-dist/*.tar.gz
python -I scripts/verify_release.py --adapter-dir ../adapter-dist
```

On shells without glob expansion, pass the four distribution paths to Twine explicitly. All pull requests, including stacked changes, run the checks. The verifier compares both packages to the same source archive, checks the adapter digests and metadata, installs the matching wheels and runs the framework tests and cross-process recovery. Framework dependencies require index access or a configured wheel cache. The core verification runs first in a clean environment.

Register a separate [PyPI trusted publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/) for `langchain-dawnray` with the public owner, repository, workflow and protected environment used for the core. To release both packages, confirm the protected tag and opt into both `publish_pypi` and `publish_langchain`. The second upload waits for the runtime upload and uses only the verified `langchain-candidate` files. Review the adapter digests before approval. A private checkout cannot select a public release destination.

## LangChain directory

Once both distributions and the tagged guide are publicly available, follow the [listing checklist](community/langchain-listing.md). The form points to the public middleware guide. Confirm installation from the index in a new environment before making a submission.
