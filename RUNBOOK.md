# QuietLoops — overnight runbook (Mac, VS Code terminal)

## 0. Before bed (5 minutes)
```bash
mkdir -p ~/code/quietloops/docs ~/code/quietloops/fixtures && cd ~/code/quietloops
git init
cp ~/Downloads/quietloops/BRIEF.md docs/BRIEF.md
cp ~/Downloads/quietloops/CLAUDE.md CLAUDE.md
cp ~/Downloads/butler-loops/*.gpx fixtures/            # today's seven reference loops
printf 'data/raw/\ndata/derived/\n.venv/\n__pycache__/\n' > .gitignore
git add -A && git commit -m "Brief, CLAUDE.md and reference GPX fixtures"
caffeinate -dimsu &                                     # keep the Mac awake; plug it in
```

## 1. Start Claude Code in the repo
```bash
claude --model fable --effort high --permission-mode auto
```
Fable 5.1 is Anthropic's pick for the hardest, longest-running tasks; if you would rather conserve usage, `--model opus` at `--effort high` is the fallback. Do not use `xhigh` or `max` for an all-night build: more tokens per turn, same code.

## 2. Set the goal (this starts the run)
Paste the single line from `GOAL.txt` into the prompt. Setting a goal starts a turn immediately; the goal text is the directive, and after every turn a separate small model checks the condition and re-prompts Claude until it holds, is judged impossible, or the turn/time cap is reached.

Watch the first two or three turns (10 minutes): it should download the New Jersey PBF, create the package skeleton and commit. If it stalls on a permission prompt, approve it and consider adding the command to `/permissions`. Then go to sleep.

## 3. In the morning
```bash
cat PROGRESS.md DECISIONS.md
git log --oneline | head -40
make check && make demo && make screenshot
open docs/screenshots/
```
If the session is still running, `/goal` shows status; `/goal clear` stops it. If it hit a usage limit overnight, Claude Code waits and continues automatically at the reset (up to twice in a row); if the Mac slept more than ~30 minutes during that wait, press Enter in the session to continue.

## 4. Then start tweaking in a fresh session
```bash
/clear
```
Give it one job at a time: "the loop generator favors Union Ave too much, raise the LTS 3 multiplier and re-run make demo", "add drag-to-move for via-points", and so on.

## Plan B: run it in the cloud instead
If you don't want the Mac awake, push the repo to GitHub and start the same goal in a Claude Code cloud session (Claude Code on the web). It runs without your machine; you pull the branch in the morning. Playwright and the data downloads work there; the difference is you can't open localhost yourself until you pull.

## Getting it onto the iPhone later
It is a web page served by FastAPI, so once your Unraid box or the Mac runs it, open it over your Tailscale network from the phone and "Add to Home Screen". No native code until you want offline maps or Garmin push from the phone.
