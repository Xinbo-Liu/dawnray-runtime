# Dawnray releases

[Beta 2](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2) is the first Dawnray version on PyPI. The [runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/) and [adapter](https://pypi.org/project/langchain-dawnray/0.1.0b2/) each provide a wheel and a source distribution. GitHub also hosts the complete source ZIP and a checksum file for each package.

Development and Alpha testing stay private. The public repository has its own Git history. Release tags identify the exact source used to build a version. Documentation on `main` can be updated between releases. The descriptions on PyPI come from the uploaded distributions and stay with that release.

## Prepare a version

1. Set the same `project.version` in the [runtime](pyproject.toml) and [adapter](integrations/langchain/pyproject.toml). Pin the adapter's `dawnray-runtime` dependency to that exact version.
2. Set the runtime's development status classifier. Keep the stage next to the license in both READMEs and both package descriptions. The runtime uses [PYPI.md](PYPI.md) and the adapter uses [its README](integrations/langchain/README.md).
3. Put the version and stage first in the [changelog](CHANGELOG.md), using a heading such as `## 0.1.0b2 · Beta`. The first entry supplies the GitHub release notes. Include upgrade guidance and contributor credits there.
4. Audit the English and Chinese guides, example commands and listing checklist. Verify each public package pin, wheel filename and versioned URL against its distribution. Keep historical instructions with the release they describe. Document a PyPI release once its files are available on the index.

| Stage  | Version pattern | Development status      | GitHub channel    |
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
2. Export the reviewed source ZIP. For the first release, commit its contents as a new root. For later releases, start from public `main`, reconcile contributions and review the complete diff, including removed files. Each version has one reviewed source commit. Keep subsequent documentation corrections separate from that commit. Keep the mapping between the private candidate and public commit in the private repository.
3. Compare the proposed public Git tree with the approved tree before pushing. Resolve any differences in development and repeat verification. After the public build passes, tag the approved public commit `v<VERSION>`. Pushing a tag runs verification only.
4. Run **Verify runtime** manually on the protected tag. Leave `publish_tag` blank for verification only. Repeat the exact tag in `publish_tag` to request a GitHub release. Leave both upload options off for GitHub alone. For both PyPI packages, enable `publish_pypi` and `publish_langchain` in this same run.
5. The manual run builds both packages once. Each platform first checks the runtime offline and then installs the adapter with framework dependencies. Review both artifacts, links, checksums and release notes before approving `github-release`. GitHub receives the four core files plus the adapter wheel, source distribution and `LANGCHAIN-SHA256SUMS.txt`. A Beta is marked as a prerelease and leaves the latest stable release in place.

## Publish to PyPI

Both projects use [Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/). Each trusts `verify.yml` in `Xinbo-Liu/dawnray-runtime` with the `pypi` environment. Restrict deployments to protected version tags and require approval. The workflow obtains short-lived credentials through GitHub OIDC.

- `publish_pypi` requests the runtime upload after the GitHub release succeeds. Approve only after comparing the wheel and source distribution with the release checksums.
- `publish_langchain` also requires `publish_pypi`. Confirm the matching runtime is available on PyPI, then approve the adapter upload.
- Download both distributions for each package from PyPI and compare SHA-256 digests with the GitHub files. In separate clean environments, install the runtime and the adapter by exact version. Check that the adapter resolves the matching runtime automatically. Run `python -m pip check` in each environment.

If an upload fails, inspect which files reached PyPI before retrying the failed job. PyPI [does not allow filenames to be reused](https://docs.pypi.org/publishing/troubleshooting/). The standard workflow creates a new GitHub release before any upload. For an existing release, preserve the original tag and verified artifacts.

### Beta 2 publication record

The [GitHub release build](https://github.com/Xinbo-Liu/dawnray-runtime/actions/runs/49132260858) produced all seven assets. A [separate PyPI run](https://github.com/Xinbo-Liu/dawnray-runtime/actions/runs/49137962419) published the four Python distributions from those assets. The `pypi/v0.1.0b2` tag identifies that workflow. The source tag is `v0.1.0b2`.

## Verify the adapter locally

The [adapter](integrations/langchain/README.md) has the same version as the runtime and declares an exact dependency on it. The release check validates both declarations against the committed source. To reproduce CI, use these commands in place of the core-only build and verification above. Start with empty output directories.

```sh
python -I scripts/build_release.py --adapter-dir ../adapter-dist
python -m twine check --strict dist/*.whl dist/*.tar.gz ../adapter-dist/*.whl ../adapter-dist/*.tar.gz
python -I scripts/verify_release.py --adapter-dir ../adapter-dist
```

On shells without glob expansion, pass the four distribution paths to Twine explicitly. All pull requests, including stacked changes, run the checks. The verifier compares both packages to the same source archive, checks the adapter digests and metadata, installs the matching wheels and runs the framework tests and cross-process recovery. Framework dependencies require index access or a configured wheel cache. The core verification runs first in a clean environment.

## LangChain directory

Use the [listing checklist](community/langchain-listing.md) to verify installation from PyPI and the public middleware guide before requesting a directory entry.
