# Architecture decisions

## 1. Keep the public session independent of its producer

A provider reconnect is not a new DVR recording. Retain a session writer and replace the producer under generation checks. This adds ownership bookkeeping, but a late callback or disconnect cannot be allowed to operate by tuner number alone.

## 2. Use a bounded working ring

An append-only segmented store can simplify retention of slow readers, but introduces reclamation, pressure and resource decisions across sessions. Moving unread bytes during wrap adds work on the delivery path. Neither alternative is the shipping store. Keep the bounded ring and treat the downstream recorder as the archive. Before the ring starts over, the writer waits up to 2 seconds for the reader, so one that keeps up loses nothing. Exhausted storage and arbitrarily slow readers are not lossless operating conditions.

## 3. Prefer credible evidence over a single timer

A producer may be alive without useful output. A busy observer may lag while delivery is healthy. Keep telemetry separate from recovery authority. Optimize observation cost by estimating cadence in integer ticks, eliminating repeated snapshots and reusing immutable rebased markers. Frame-rate changes and generation boundaries must invalidate stale assumptions.

## 4. Prepare compatible Slate off the live path

Encoding competes with active tuners. A single prioritized worker and validated disk reuse make default matches available before queued custom work. An encode already in progress is not preempted. Use the default when there is no qualified match.

## 5. Accept imperfect catalogs without losing the last usable publication

Rejecting an entire provider response for one bad row can disable thousands of channels. Keep usable stream URLs, including duplicates. Report aggregate corrections. Do not guess at channel identities, probe every stream or replace good data with an unusable refresh.
