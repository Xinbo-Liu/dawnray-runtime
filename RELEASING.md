# Dawnray releases

The [runtime](https://pypi.org/project/dawnray-runtime/) and [adapter](https://pypi.org/project/langchain-dawnray/) each ship as a wheel and a source distribution. A [GitHub release](https://github.com/Xinbo-Liu/dawnray-runtime/releases) also includes the complete source ZIP and a checksum file for each package.

Use the release tag to identify the source and guides for a published version. Documentation on `main` can change between releases. PyPI displays the descriptions packaged with each distribution.

## Prepare a version

1. Set the same `project.version` in the [runtime](pyproject.toml) and [adapter](integrations/langchain/pyproject.toml). Pin the adapter's `dawnray-runtime` dependency to that exact version.
2. Set the development status classifier in both packages to the stage determined by the version pattern below.
3. Start the [changelog](CHANGELOG.md) with `## VERSION · STAGE`, substituting the exact package version and stage. The workflow uses the first section as the GitHub release notes. Include upgrade guidance and contributor credits.
4. Check the installation commands in both READMEs, the integration guides, the [runtime description](PYPI.md), the [adapter description](integrations/langchain/README.md) and the listing checklist. Verify any published package references against the index and use the corresponding release files for installation tests.

| Stage  | Version pattern | Development status      | GitHub channel    |
|--------|-----------------|-------------------------|-------------------|
| Alpha  | `X.Y.ZaN`       | `3 - Alpha`             | Internal checks   |
| Beta   | `X.Y.ZbN`       | `4 - Beta`              | GitHub prerelease |
| Stable | `X.Y.Z`         | `5 - Production/Stable` | GitHub release    |

Review the integration guides, examples, supported Python versions and [security policy](SECURITY.md) alongside any change in behavior. Finish outstanding tasks on the runtime version that saved their snapshots.

For a format change, verify the fixed snapshot fixtures in the source distribution and exercise failed reads against an existing journal. Check both thread-local and business handoffs with the matching wheels. Keep the previous runtime, adapter and corresponding journals available for unfinished operations. A package rollback cannot reverse an external write.

## Build locally

Start in a clean Git checkout with Python 3.12 or later and an empty `dist/` directory. Run `python -I scripts/build_release.py --check-only` to check the versions, adapter dependency, both classifiers and first changelog heading in `HEAD` without creating release files. Installing build tools can use the network.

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

The default build omits project URLs. For a Beta or stable build, `--repository OWNER/dawnray-runtime` adds public links to each package's exported metadata. Each **Documentation** link opens that package's README, and both **Changelog** links open the shared changelog. These links use `v<VERSION>` from the package version and resolve once the tag exists. Use `--tag` to check a proposed tag name without creating it. The checkout stays unchanged.

## Verify a candidate

Each output directory must contain exactly its checksum manifest and the expected archives. The verifier rejects missing or extra files, checks every digest and compares the source ZIP with the checkout and, in Git, the committed tree. It checks the source distribution against the ZIP and the wheel against the package sources and license.

Before installation, it compares the summary, Python requirement and other package metadata in both distributions with `pyproject.toml`. It reads the project description from the file named by `project.readme` and compares it with both `METADATA` and `PKG-INFO`. Windows and Unix line endings are equivalent. The public project links must agree across the two distributions.

For an offline check outside Git, match the download digest to the CI artifact record. Extract the source ZIP, put all four files in `dist/` under the extracted root and run `python -I scripts/verify_release.py` there. The verifier installs the wheel in a temporary environment and runs the tests, examples and documentation snippets from the source distribution.

Use `python -m twine check --strict` with the wheel and source distribution paths to check the package description.

## Prepare the public repository

Maintain `dawnray-runtime` under the maintainer's personal GitHub account. Keep the candidate repository private and the public release history independent.

Set the public repository's `PUBLIC_REPOSITORY` Actions variable to its full `OWNER/dawnray-runtime` name. Enable private vulnerability reporting. Protect `main` and release tags matching `v*`. Configure reviewers and restrict deployments to release tags in the `github-release` environment.

## Promote a reviewed version

1. Freeze the candidate commit. Check the version, source ZIP, license, attribution, public commit identity, documentation and test data. Inspect the full tree for private information. Verify the same pair of wheels on Linux, Windows and macOS.
2. Export the reviewed source ZIP. For the first release, commit its contents as a new root. For later releases, start from public `main`, reconcile contributions and review the complete diff, including removed files. Each version has one reviewed source commit. Keep subsequent documentation corrections separate from that commit. Keep the mapping between the private candidate and public commit in the private repository.
3. Compare the proposed public Git tree with the approved tree before pushing. Resolve any differences in the candidate and repeat verification. Push the reviewed commit to public `main`.

## Publish the verified files

A push to `main` builds both packages once. Linux, Windows and macOS (ARM64) check the same artifact. The configured public repository produces `release-candidate`. Builds without public links produce `verification-only` and remain ineligible for publication even if the repository settings change later. Pull requests run the same checks and cannot supply release files.

1. Wait for **Verify runtime** to succeed on the public `main` commit. Review the seven files in `dist/` and `adapter/`, including both checksum manifests. Confirm the version, package links and first changelog entry.
2. Tag that exact commit `v<VERSION>` and push the protected tag. Pushing a tag starts no additional build.
3. Run **Verify runtime** manually on that tag. Repeat the tag in `publish_tag` to request a GitHub release. Leave both upload options off for GitHub alone. For both PyPI packages, enable `publish_pypi` and `publish_langchain` in the same run.
4. Compare the commit, artifact ID and archive digest in the candidate job summary with the reviewed build before approving `github-release`. The release job downloads that artifact by ID, checks both manifests and confirms the tag still points to the reviewed commit. A Beta becomes a prerelease and leaves the latest stable release in place.

For a read-only preview before tagging, run **Verify runtime** on `main` with `publish_tag` blank and both upload options off. The candidate job downloads the artifact and checks both manifests. Compare its commit, artifact ID and digest with the successful push run. The release and PyPI jobs must be skipped. The same preview also works on a matching tag. Manual runs never rebuild the packages or repeat the platform tests.

The selected commit must have a single successful `main` push run in this workflow and repository. Selection stops if the run changes during lookup or the artifact is missing, ambiguous, expired or built with a different publication setting. Artifacts are retained for 14 days.

If a runner was unavailable, retry only the affected job. If selection overlapped a rerun, wait for that run to finish and request a new preview. A full rebuild produces a new artifact that requires a fresh review and publication request.

## Publish to PyPI

Both projects use [Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/). Each trusts `verify.yml` in `Xinbo-Liu/dawnray-runtime` with the `pypi` environment. Restrict deployments to protected version tags and require approval. The workflow obtains short-lived credentials through GitHub OIDC.

After each PyPI approval, the job downloads the same CI artifact by ID and compares all seven filenames and SHA-256 digests with the published GitHub release. A missing or changed asset stops the upload. Each job submits only its own wheel and source distribution.

- `publish_pypi` requests the runtime upload after the GitHub release succeeds. Approve only after comparing the wheel and source distribution with the release checksums.
- `publish_langchain` also requires `publish_pypi`. Confirm the matching runtime is available on PyPI, then approve the adapter upload.
- Download both distributions for each package from PyPI and compare SHA-256 digests with the GitHub files. In separate clean environments, install the runtime and the adapter by exact version. Check that the adapter resolves the matching runtime automatically. Run `python -m pip check` in each environment.

If an upload fails, inspect which files reached PyPI. Retry only the failed job in the same run if neither file for that package was accepted and the original artifact is available. If either file reached PyPI, compare its digest and investigate before taking further action. PyPI [does not allow filenames to be reused](https://docs.pypi.org/publishing/troubleshooting/). A new publication request creates a new GitHub release. Preserve the existing tag and verified files.

## Verify the adapter locally

The [adapter](integrations/langchain/README.md) has the same version as the runtime and declares an exact dependency on it. The release check validates both declarations against the committed source. To reproduce CI, use these commands in place of the core-only build and verification above. Start with empty output directories.

```sh
python -I scripts/build_release.py --adapter-dir ../adapter-dist
python -m twine check --strict dist/*.whl dist/*.tar.gz ../adapter-dist/*.whl ../adapter-dist/*.tar.gz
python -I scripts/verify_release.py --adapter-dir ../adapter-dist
```

On shells without glob expansion, pass the four distribution paths to Twine explicitly. The verifier runs the core checks first in a clean environment. It verifies the adapter's digests, sources and metadata against the same source ZIP, installs the matching wheels and runs the framework tests, guide examples and both cross-process recovery scenarios. Framework dependencies require index access or a configured wheel cache.

## LangChain directory

Use the [listing checklist](community/langchain-listing.md) to verify installation from PyPI and the public middleware guide before requesting a directory entry.
