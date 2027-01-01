# Source test inventory and disposition

Use CPython 3.14 in a disposable checkout with the [runtime requirements](../requirements.txt), FFmpeg and ffprobe from the same release, and Node.js 22 for the dashboard JavaScript. Put the media pair on PATH. Allow local loopback sockets and temporary files. Do not run tests in an active installation. The integrated suite targets Linux and macOS; PTY and POSIX ownership checks require platform support.

```sh
python -IB validation/verify_protected.py
python validation/check.py
```

The second command runs the fingerprint check, discovers the source tests and checks synthetic package layouts. The updater suite uses disposable keys and local responses; no production credentials are needed. A selected module can be run with `python -m unittest discover -s tests -p test_remote_inputs.py`.

GitHub runs the same tests in 12 slices side by side: `python -B validation/shard.py SLICE 12 3`, from 0 to 11, with three processes in each. **Re-run failed jobs** repeats only a slice that failed. Each slice prints how long its tests took, for `validation/test-times.txt`. A test that is not in that file still runs.

## Disposition ledger

| Previous contract | Disposition and replacement |
|---|---|
| CPU comparisons loaded from Git; original reader/writer loaded from a workstation | Keep the pinned observer and exact original ring AST checks in tests/oracles. Retain all 127 streaming and 42 source test identities. |
| Historical edit allowlists, old hashes and pre-Setup snapshots | Superseded by complete CPython 3.14 module fingerprints, including ownership, lifecycle, HUD and configuration. No exceptions for entire classes. |
| Whole-file version-only comparison and two-space lineup label | Retired after subsequent approved interface changes. Verify launcher parity, version consumers, protected HUD and rendered status values. |
| Segmented storage, prior publication and loss-detection prototypes | Privately archived, never loaded by the launcher. Keep shipping ring, boundary, restart and stale-owner checks. |
| Pre-fullscreen menus, obsolete Web Options, embedded dashboard and product-specific routes | Replaced by fullscreen keyboard, staged-save, disabled-route, polling and integration tests. The current dashboard is standalone. |
| Pre-consolidation events and fixed Slate description | Check displayed messages rather than counting duplicate JSON representations. Exercise initial and established outages independently, deduplicated correction totals and actual two-codec readiness. |
| Old binary publication jobs and prior releases' handoff scripts | Private historical evidence, not PR jobs. Keep archive rejection, six target pins, update verification and disposable installation checks. |
| Real 4K encode and large disk-cache library | Optional, never implied by a fast pass. Enable XCSTREAM_REAL_SLATE or XCSTREAM_REAL_CACHE with value 1 only on isolated hosts with space and CPU available. |
| Field soaks, original benchmark media and operator reports | Retained privately where available. Public documentation summarizes recorded comparisons without sharing traffic or personal data. |

The read-only source workflow cannot publish releases. For pull requests it checks the base verifier before running the proposed suite. Maintainers must separately review workflow and manifest changes; require this check in repository settings before accepting contributions.

## Live input regression

`test_kms_direct_media.py` uses ephemeral loopback origins. The HLS origin ignores Range, serves a rolling five-segment playlist and caps requests. The first playlist fetch must lead to a segment. Direct and proxied continuous TS retain EOF reconnect. The tests verify the response against committed ring bytes, codec presence, disconnect cleanup and redaction. A URL without a recognizable playlist path is not classified by inspecting its body.

For the primary M3U URL check, `test_setup_final_urls.py` requires a single download and one parser invocation. It checks the downloaded content size as well as the invocation count. Verification now consumes the validated lineup; a second parse was redundant.
