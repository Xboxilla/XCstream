# What update discovery does

A normal launch on a recognized platform starts a background check, including when running from source. The worker checks GitHub releases for Xboxilla/XCstream, then waits 24 hours between checks. GitHub receives a network request; the release listing is not authority to install anything. Discovery uses the installed version and OS/architecture locally to select a compatible newer release.

For an advertised candidate, the client checks signed metadata under [main/updates](https://github.com/Xboxilla/XCstream/tree/main/updates) starting from the embedded public root. Target, version, size and digest must agree. Highlights come from authenticated metadata. If discovery fails, streaming continues without a trusted update notice.

An interactive frozen application can offer installation before streaming. Launch current version is the default. Source runs, headless services, Setup and detected containers do not offer interactive installation. A dashboard notice does not download or install an executable. Upgrade source checkouts and container images through their own deployment process.

## Maintainer checklist

**Prepare a release** in the Actions tab tests the source, builds and checks the six packages, and puts them with the source and checksums into a draft release. The media source archive, the signed metadata and publishing are left to you.

Keep repository identity, tag and asset naming, metadata paths and root continuity stable. Monitor expiry for every role; schedule renewal before the earliest expiry. Verify the existing public trust chain and platform artifacts, then have the authorized offline maintainers sign increasing metadata versions. Publish referenced metadata before its timestamp and verify discovery from a clean client and a previously trusted client. A root rotation requires the existing and replacement thresholds and sequential numbered roots. Never replace an embedded key as a shortcut for expiry. Never put signing credentials in a checkout, build log or issue.
