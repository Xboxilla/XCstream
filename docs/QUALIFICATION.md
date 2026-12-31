# What was measured

These are recorded development comparisons on Apple Silicon M1 using the qualified Python 3.14 environment, not a throughput guarantee or a six-platform benchmark. The control used the earlier observer. The candidate combined three changes: memoized integer-tick cadence, avoiding redundant snapshots and caching rebased immutable markers.

| Workload | Parent CPU, cores (control → candidate) | Delivered Mbps (control → candidate) |
|---|---:|---:|
| HD | 0.516 → 0.167 | 9.05 → 8.97 |
| HEVC | 0.996 → 0.319 | 35.59 → 35.53 |
| Three HEVC sessions, disconnect case | 1.009 → 0.739 | 34.10 → 106.44 |

Each row is a single paired sample of about 16 seconds. Parent CPU fell 67.6% and 68.0% in the first two. The third pair delivered different amounts of media: CPU cost went from 248.3 to 58.2 ms per delivered MiB, **not** a 76.5% reduction in total host CPU. FFmpeg and the DVR are separate processes.

## Checks behind the numbers

- The seeded differential comparison covers 32,726 cadence results, including rate changes. Run `python -m unittest discover -s tests -p test_cpu_optimizations.py`; the historical observer is a pinned test fixture, not an alternate backend.
- Recorded replay: 15,492 jobs without a comparison mismatch. In 30 threaded and 30 five-tuner sink comparisons the recorded lengths and hashes matched. This is not proof against every provider, stall or ring overrun.
- The original 127 streaming checks included nine cross-cutting checks in addition to the focused 118. The 42 source checks used controlled providers. These counts describe different suites, not a combined pass rate.
- A short recovery recording confirmed continuity for that fixture. It is not evidence of a field soak. No private recordings, accounts or provider responses are required for the public checks.

See [contribution checks](../CONTRIBUTING.md) and [test disposition](TESTS.md).
