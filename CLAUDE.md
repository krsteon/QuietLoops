# QuietLoops

Personal cycling route planner for one rider in Butler, NJ. The full build brief is in @docs/BRIEF.md. Read it before doing anything.

## Commands
- `make build` rebuilds the graph from cached data in `data/raw/` (never re-download if the file exists)
- `make check` runs `pytest` and `ruff`; it must exit 0 before any phase is called done
- `make demo` prints ranked 10-mile loop candidates
- `make screenshot` runs the Playwright capture into `docs/screenshots/`

## Rules
- Unattended run: never wait for a human. Decide, log the decision in `DECISIONS.md`, continue.
- Commit after every working increment. Never `git push`.
- No paid APIs, no API keys, no Overpass dependency in the core pipeline.
- Home coordinates and radius live only in `config/settings.toml`.
- Bans are data (`config/bans.geojson` + `config/lts_rules.yaml`), never hardcoded in code.
- Lengths and buffers in EPSG:32618; WGS84 only for display and GPX.
- Keep `PROGRESS.md` accurate: how to run, what works, what is missing, next five steps.
- When compacting, preserve: the list of modified files, the current phase, open failures, and the `make` commands.
