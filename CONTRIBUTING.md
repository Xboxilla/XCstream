# Contributing to XCstream

Before proposing a behavior change, describe the recording that fails, the observed result and the narrowest reproducible scenario. Use generated media and a loopback provider. Never include a real account, playlist, guide, personal path or recording.

1. Follow [installation](docs/INSTALL.md) in a clean checkout. Read the [code map](docs/CODE-MAP.md).
2. Run `python -IB validation/verify_protected.py` with CPython 3.14, then `python validation/check.py`. See the [test ledger](docs/TESTS.md) for prerequisites.
3. Add a regression test for the contract affected. For concurrency, include delayed completion after tuner reuse. Explain what owns each resource and when publication becomes visible.
4. Submit a focused diff with commands, results, platform and limitations. Disclose AI assistance and check the rights to any material supplied.

The AST check covers entire production modules. It ignores comments, location and genuine docstrings, not executable constants or control flow. A match cannot prove runtime or performance equivalence. Review against **trusted base** copies of the verifier and manifest. A protected change needs maintainer review of the precise delta and separate qualification. Do not regenerate the manifest just to make a failure disappear.

## Required sign-off

By submitting a contribution you agree to license it under [GPL-3.0-only](LICENSE-XCSTREAM.md). Read the [Developer Certificate of Origin 1.1](https://developercertificate.org/). If you can certify it, sign off **each commit** with `git commit -s`. This adds a `Signed-off-by: Name <email>` trailer. Use your own name and an email you can publish. This is a certification of origin, not a cryptographic signature or a transfer of copyright.

Keep existing credits and license notices. Identify any imported code, its source and license. AI assistance does not replace your own review or sign-off. Commits without the required sign-off cannot be merged.

Recommended protection for `main`: require pull requests, maintainer review of the final revision, the Source verification workflow (including sign-off and trusted-base checks), and resolved review threads. Block force pushes and deletion. A deliberate protected change needs a reviewed baseline transition and its qualification evidence, not a blanket exception. Release builds and signing stay outside untrusted pull-request jobs.

Report sensitive findings [privately](SECURITY.md).
