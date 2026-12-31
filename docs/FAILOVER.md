# Failover

Use **Integration → Failover → XCstream** for lineup channels. **Disable** retains
backup settings. Re-enable explicitly after editing a disabled configuration.
Save and relaunch to apply changes. A brief interruption that XCstream absorbs does
not cause a provider switch.

## XCstream

Enable M3U or HDHomeRun and configure your primary Source. Its lineup determines
which channels you can tune. A backup supplies an alternate stream, not extra
channels or a different programme guide.

1. Open **Integration → Failover → XCstream → Add Backup Source**.
2. Give the backup a unique name. Under **Source**, choose **Xtream Codes**,
   **File** or **URL**. Use provider credentials for Xtream Codes or a complete
   M3U playlist for File or URL. Setup checks the source without tuning channels.
3. Set **Connections** to the maximum number of streams XCstream may use from
   this backup at once. The default is one.
4. Add up to five backups in the order you want them tried. Select a name to
   edit or remove it. Remove and re-add a backup to put it last.

**Tuner Count** sets primary capacity and limits simultaneous sessions across
all integrations, including Direct. Backup limits do not add tuners. Counts
cover this XCstream process only.

### How channels match

No channel numbers or playlist edits are needed. XCstream compares normalized
channel names, ignoring case, extra spacing and common trailing quality or
codec tags. For example, `News West HD` can match `News West 4K`, but not
`News East` or `News West +1`. Conflicting guide IDs or explicit feed metadata
prevent a match. Repeated names need a unique, corresponding guide ID.
XCstream skips ambiguous alternatives rather than guessing by list position.

A repeated playlist produces a warning but can still be saved. Separate
providers can use identical channel layouts. XCstream skips repeated stream
URLs and sources at capacity. If no usable alternative is available, the
existing recovery policy continues. A failed refresh retains the last
successfully read backup data in memory. Recovery cannot restore footage
that was never delivered by an upstream source.
