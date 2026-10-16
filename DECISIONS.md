# Decisions

Judgment calls made during the unattended build, newest at the bottom.

1. **Windows host, not the Mac from the runbook.** The run is on Windows 10 with Python 3.12
   (`py -3.12`), Git Bash available. `uv` is not installed, so `python -m venv .venv` is used.
   GNU make was missing; installed `GnuWin32.Make` (3.81) via winget and added it to the user
   PATH so `make check` etc. work as specified. The Makefile picks `.venv/Scripts/python.exe`
   on Windows and `.venv/bin/python` elsewhere.
2. **No fixture GPX folder.** `~/Downloads/butler-loops/` does not exist on this machine, so
   `fixtures/` is empty and the fixture map-match tests are written to skip when no
   `fixtures/*.gpx` files are present (as the brief allows).
3. **BRIEF.md moved to `docs/BRIEF.md`** to match the path referenced by CLAUDE.md and GOAL.txt.
4. **pyrosm 0.20 works on Python 3.12**, so the primary ingest path is used; no osmnx XML
   fallback. osmnx is still a dependency, used only for `simplify_graph` (merging degree-2
   chains into single edges) instead of hand-writing simplification.
5. **NJ 23 ban is a tag rule, not a polygon.** The ban feature has `geometry: null` and
   matches by `ref` (`NJ 23`) anywhere in the graph, because the rule is "along NJ 23
   anywhere". The Hamburg Turnpike ban is a corridor polyline (buffer + name/ref match).
6. **Elevation from USGS 3DEP tiles** `n41w075` and `n42w075` (HEAD-checked: 200 OK,
   ~496 MB and ~477 MB); cached in `data/raw/`. Only the bbox window is read into memory.
