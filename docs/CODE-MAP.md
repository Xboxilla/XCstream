# Reading the source

Start with [xcstream_main.py](../xcstream_main.py). Search by symbol rather than line number. It contains orchestration and the engine; the package contains supporting contracts. The version lives in [xcstream/__init__.py](../xcstream/__init__.py).

| Question | Follow these symbols or modules |
|---|---|
| What happens before listeners open? | `_load_launch_config`, `Config.load`, `_validate_service_config`, then the main block |
| Where are changes staged? | `setup_tui.SetupApplication`, `setup`, `source_setup`, `setup_paths` |
| Who owns an HTTP session? | `XCstreamProxyHandler._handle_stream` → `Engine.start_stream` → `TunerSession` → `Engine.stop_stream` |
| What counts as written? | `Engine._start_ts_public_writer`, `publication_timeline.PublicationTimeline`, `mux_telemetry` |
| What is observed? | `StreamValidator`, `ts_coverage.TSCoverageWorker`, `continuity`, `media_timestamps` |
| Who decides recovery? | `Engine.watchdog_loop`; follow producer-generation checks before interpreting asynchronous results |
| Which Slate can be served? | `_prepare_required_outage_slate`, `matched_slate`, `custom_slate`, `slate_resources` |
| What is published to clients? | `input_sources`, `_load_initial_lineup`, `EPGEngine`, `hdhomerun`, `direct` |
| How do movies, catch-up and Xtream logins work? | `players.Players`, then `tunercount` (who has a tuner), `passthrough` (the video), `catchup_clock` (the time in a recording), `catalog` (the lists), `sharedlive` |
| Where does Coaxial come in? | `coaxial`, then `_use_coaxial` at the start and `setup_tui.SetupApplication.use_coaxial` |
| What reaches operators? | `EmulatorState`, `terminal_hud_loop`, `DashboardHandler`, `_render_dashboard` |
| Where is update trust enforced? | `update_service`, `update_trust`, `update_package`, `update_install`, `update_handoff` |

Package paths are relative to [xcstream/](../xcstream/). For a review, trace a successful operation and the same operation after its session has been replaced. See [verification](../CONTRIBUTING.md).
