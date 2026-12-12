# AGENTS.md

Symphony is an autonomous Linear coding orchestrator with a per-repository Antigravity coordinator, configurable 2-tier (Tier 1 / Tier 2) worker pipeline, web UI, webhooks, and Tailscale voice intake.

## Rules

- **Keep this repo KISS as fuck: stupid easy to use and boring to maintain. Complexity alone is enough to veto an idea.**
  - **Push back before coding:** If a requested feature introduces disproportionate architectural complexity or state, flag it and propose the simplest viable alternative before writing code.
  - **No legacy support:** Replace old behavior cleanly—never keep fallback paths, shims, or backwards-compatibility layers. If compatibility is actually needed, ask me first.
  - **Prefer stdlib and existing dependencies:** Do not introduce a new package for something solvable in under 50 lines of straightforward code.
  - **Flat and explicit over clever:** Use plain functions, direct control flow, and concrete types. Do not create wrappers, factories, or interfaces that only have one implementation.
  - **No speculative extensibility:** Do not add config flags, plugin hooks, or abstraction layers for hypothetical future use cases.
- **Fail fast—never ship time-wasting hangs, silent stalls, or unbounded waits.**
  - **Bound every external call and test:** Always set explicit timeouts on subprocesses, HTTP/network calls, locks, and test runners so broken code fails in seconds instead of hanging silently.
  - **Clean up background timers and loops:** In tests, stubs, and app code, stop or mock polling loops, intervals, child processes, and servers so nothing keeps a process alive past completion.
  - **Surface stalls early:** Never wait indefinitely on a background command or job without a timeout or progress check; if something takes far longer than expected, inspect and kill it rather than letting it burn time.
- **Trusted supply chain only—never download or execute unvetted third-party code on this machine or in our trusted environments.**
  - **Allowed sources:** Only pull Docker images, GitHub repositories, binaries, scripts, plugins, and packages (npm, Python/PyPI, etc.) published by a reputable, accountable company (e.g., Google, Cloudflare, Microsoft, Anthropic) or an established governance foundation/cooperative (e.g., CNCF, Linux Foundation, Apache, Python Software Foundation, Mozilla).
  - **No indie or unbacked third-party code:** Do not install, clone to execute, or pull containers, repos, or packages from individual or indie developers—even open-source projects—unless backed by an accountable company or major foundation, or explicitly approved by the user.
  - **Ask before making exceptions:** If a task requires code, a package, a binary, or a container outside these trusted sources, stop and ask the user rather than downloading or executing it.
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
