# Security policy

## Reporting a vulnerability

Select **Security → Report a vulnerability** in the repository. If that option is unavailable, use a public issue to request a private channel. Share technical details in the private channel.

Include the installed versions of [dawnray-runtime](https://pypi.org/project/dawnray-runtime/) and, if applicable, [langchain-dawnray](https://pypi.org/project/langchain-dawnray/). Add the Python version, operating system, expected behavior and steps to reproduce with synthetic data. Replace credentials, private inputs and real event or snapshot contents with placeholders.

## Supported versions

Security fixes target the latest stable release and any active Beta. Check the [release history](https://github.com/Xinbo-Liu/dawnray-runtime/releases) for versions and source archives.

Compare downloaded files with the SHA-256 checksums on the corresponding GitHub release.

Resume in-progress tasks with the Dawnray version that saved their snapshots. When upgrading, start new tasks on the new version.

The SQLite commit digest detects accidental changes to a snapshot or its latest event. Protect the database and its directory against unauthorized writes. An actor who can replace both the data and the digest can also replace the recorded outcome.

Authorize each history page and expired lookup separately. Restrict access to execution references and external IDs. Use trusted checkpoints and read-only provider credentials. Arbitrary application callbacks can still cause side effects. Earlier events can be archived and cannot be verified from the latest snapshot alone.

Never retry a failed journal read as a new action. Preserve unversioned snapshots for their original build. For cross-thread handoffs, bind the application, tenant and injected target resources to a trusted scope or key. Check current access to the full receipt, including artifacts, even if the provider already accepted the write. Keep each tenant's graph checkpoints isolated.

## Security controls

| Resource             | Control                                                                                                                                                                   |
|----------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Snapshots and events | Store records in a trusted journal. They can contain messages, tool arguments and model continuation data. Apply the same access controls as for the original data.       |
| Shared journals      | Check writer ownership and version in the transaction that commits the snapshot and event.                                                                                |
| Tool access          | The authorization adapter checks the job before dispatch. The service checks access to the requested resource. The local `AllowAllAccess` adapter approves every request. |
| Repeated writes      | The default policy blocks a job when the result is unknown. For retryable writes, the service can deduplicate attempts using the execution ID.                            |
| Streaming            | Buffer model fragments until validation and authorization complete.                                                                                                       |
