# Security and private reports

Do not open a public issue containing a vulnerability, a provider address or customer data. Use **Report a vulnerability** in the [repository Security tab](https://github.com/Xboxilla/XCstream/security) if enabled. If unavailable, request a private contact from the maintainer without disclosing the issue. Include the version, OS, installation type, impact and a minimal reproduction using synthetic inputs. Do not send private keys or passphrases.

## Network boundary

The streaming and dashboard listeners use HTTP and default to all IPv4 interfaces. There is no user login protecting these listeners. Bind to loopback for a local DVR or restrict access to trusted clients on a private network. Do not expose either port directly to the internet. Treat Direct access as permission to ask the host to fetch network resources, including through a caller-supplied proxy.

A dashboard can reveal current viewing, channel names, client details and service status. The provider can see requests from the server. A guide is a separate network input. Use HTTPS where supported and use trusted sources; very large responses can consume substantial memory and disk.

## Local data

Protect configuration, backups, input caches, generated playlists, logs, temporary media and the application data directory. Configuration may contain plaintext secrets; URL editors intentionally display saved input. Avoid shared screenshots and shell histories. Redaction is not a guarantee that a complete log is safe to share. Run with the permissions needed for the chosen storage and listeners, not as a general administrator.

## Supply chain

[Update discovery](docs/UPDATES.md) checks GitHub and authenticates targets with the embedded public root. Failure to authenticate is not permission to use unsigned metadata. Do not accept an issue attachment as a replacement root, package or media executable. Protect access to the entire installation directory. Verify dependencies separately; see [provenance](docs/DEPENDENCIES.md).
