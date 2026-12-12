# Security policy

## Reporting a vulnerability

Select **Security → Report a vulnerability** in the repository. If that option is unavailable, use a public issue to request a private channel. Share technical details in the private channel.

Include the Dawnray version, Python version, operating system, expected behavior and steps to reproduce with synthetic data. Replace credentials, private inputs and real event or snapshot contents with placeholders.

## Supported versions

Security fixes target the latest stable release and any active Beta. The first supported public version is `0.1.0b1`.

Resume in-progress tasks with the Dawnray version that saved their snapshots. When upgrading, start new tasks on the new version.

## Security controls

| Resource             | Control                                                                                                                                                                   |
|----------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| Snapshots and events | Store records in a trusted journal. They can contain messages, tool arguments and model continuation data. Apply the same access controls as for the original data.       |
| Shared journals      | Check writer ownership and version in the transaction that commits the snapshot and event.                                                                                |
| Tool access          | The authorization adapter checks the job before dispatch. The service checks access to the requested resource. The local `AllowAllAccess` adapter approves every request. |
| Repeated writes      | The default policy blocks a job when the result is unknown. For retryable writes, the service can deduplicate attempts using the execution ID.                            |
| Streaming            | Buffer model fragments until validation and authorization complete.                                                                                                       |
