# Security policy

## Reporting a vulnerability

Select **Security → Report a vulnerability** in the repository. If that option is unavailable, use a public issue to request a private channel. Share technical details in the private channel.

Include the installed versions of [dawnray-runtime](https://pypi.org/project/dawnray-runtime/0.1.0b2/) and, if applicable, [langchain-dawnray](https://pypi.org/project/langchain-dawnray/0.1.0b2/). Add the Python version, operating system, expected behavior and steps to reproduce with synthetic data. Replace credentials, private inputs and real event or snapshot contents with placeholders.

## Supported versions

Security fixes target the latest stable release and any active Beta. [Beta 2](https://github.com/Xinbo-Liu/dawnray-runtime/releases/tag/v0.1.0b2) (`0.1.0b2`) is the current prerelease and the first version available on PyPI. Beta 1 is available from GitHub.

Compare downloaded files with the SHA-256 checksums on the corresponding GitHub release.

Resume in-progress tasks with the Dawnray version that saved their snapshots. When upgrading, start new tasks on the new version.

## Security controls

| Resource             | Control                                                                                                                                                                   |
|----------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Snapshots and events | Store records in a trusted journal. They can contain messages, tool arguments and model continuation data. Apply the same access controls as for the original data.       |
| Shared journals      | Check writer ownership and version in the transaction that commits the snapshot and event.                                                                                |
| Tool access          | The authorization adapter checks the job before dispatch. The service checks access to the requested resource. The local `AllowAllAccess` adapter approves every request. |
| Repeated writes      | The default policy blocks a job when the result is unknown. For retryable writes, the service can deduplicate attempts using the execution ID.                            |
| Streaming            | Buffer model fragments until validation and authorization complete.                                                                                                       |
