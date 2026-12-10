# AGENTS.md

Symphony is an autonomous Linear coding orchestrator with a per-repository Antigravity coordinator, configurable 2-tier (Tier 1 / Tier 2) worker pipeline, web UI, webhooks, and Tailscale voice intake.

## Rules

- **Keep this repo KISS as fuck: stupid easy to use and boring to maintain. Complexity alone is enough to veto an idea.**
  - **No legacy support:** Replace old behavior cleanly—never keep fallback paths, shims, or backwards-compatibility layers.
  - **Prefer stdlib and existing dependencies:** Do not introduce a new package for something solvable in under 50 lines of straightforward code.
  - **Flat and explicit over clever:** Use plain functions, direct control flow, and concrete types.
- **Fail fast—never ship time-wasting hangs, silent stalls, or unbounded waits.**
  - **Bound every external call and test:** Always set explicit timeouts on subprocesses, HTTP/network calls, locks, and test runners.
  - **Clean up background timers and loops:** Stop polling loops, intervals, child processes, and servers in tests and app code.
- **Commit and push every repository change** after running the relevant checks.
- **Issue metadata:** Set an explicit priority (`1`–`4`) and an estimate from the team's configured scale when creating Linear issues, including follow-ups.

## Local validation

```bash
env -u NO_COLOR uv run --no-project --with playwright \
  --with-requirements symphony/requirements.txt \
  python -m unittest discover -s tests -v
```

## Documentation

- Start at [docs/README.md](docs/README.md) and [docs/symphony.md](docs/symphony.md) before making non-trivial changes.
- Keep `agents/AGENTS.md` as the shared default instructions shipped into Symphony's container image.
- `CLAUDE.md` is a symlink to this file.
