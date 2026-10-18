# QuietLoops. Works with GNU make on macOS/Linux and GnuWin32 make on Windows.
ifeq ($(OS),Windows_NT)
PY ?= .venv/Scripts/python.exe
else
PY ?= .venv/bin/python
endif

.PHONY: build layers carfree check demo screenshot serve stats test lint install import library

install:
	$(PY) -m pip install -e ".[dev]"

build:
	$(PY) -m quietloops.cli build

layers:
	$(PY) -m quietloops.cli layers $(if $(REFRESH),--refresh,)

# make import FILES="~/Downloads/ride.gpx ~/Downloads/export_123.zip" [KIND=club_route]
import:
	$(PY) -m quietloops.cli import $(FILES) $(if $(KIND),--kind $(KIND),)

library:
	$(PY) -m quietloops.cli library

carfree:
	$(PY) -m quietloops.cli carfree

stats:
	$(PY) -m quietloops.cli stats

test:
	$(PY) -m pytest

lint:
	$(PY) -m ruff check .

check: test lint

demo:
	$(PY) -m quietloops.cli loops --distance 10

serve:
	$(PY) -m quietloops.cli serve

screenshot:
	$(PY) scripts/screenshot.py
