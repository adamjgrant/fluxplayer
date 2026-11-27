# Flux Player (v3.2)

**Deterministic state-machine guardrails and workflow engine for LLM coding agents.**

Flux keeps multi-step AI coding, research, and production workflows strictly on the rails. Instead of giving an LLM a giant prompt and hoping it doesn't skip verification or hallucinate progress, you define a **cartridge** (`cartridge.yaml` or `cartridge.py`) with explicit states, **compile-time constants that permanently specialize the state graph**, **automated "pass muster" guardrails**, **composite sub-cartridges**, **stale-output protection**, and **predetermined remediation prompts + rollback routing** when checks fail.

---

## Why Flux?

- **Persisted State & Anti-Spoofing (`.flux/state.json` + `.flux/audit.jsonl`):** Tracks the true active state, state history stack (`.BACK`), structured `data` context, retry counters, advisory file locks, active-worker leases, and a full append-only JSONL audit trail.
- **Immutable Cartridge Constants (`-D KEY=VALUE` / `--define`, `if_constant`, `build_cartridge`):** Pass `-D key=value` at `flux start` to permanently prune/reshape states and transitions for the lifetime of a session (persisted in `.flux/state.json["constants"]` and protected against mid-session mutation), reflected across `flux status`, `flux graph`, and `flux validate`.
- **Zero-Symlink Session Binding & `{cartridge_dir}`:** Start once with `flux -C <project> start -c /path/to/cartridge.py`; subsequent `flux status`, `flux check`, `flux next`, and `flux step` calls automatically bind to that cartridge without copying or symlinking files into `<project>`.
- **First-Class Sub-Cartridges (`subcartridge:`):** Attach nested Flux cartridges to any parent state with `data_in` / `data_out` wiring, automatic terminal-completion guards, recursive `flux validate`, and nested Mermaid `flux graph` diagrams.
- **Stale-Artifact Protection (`fresh_outputs: true` & `newer_than`):** Snapshots pre-existing deliverables at state entry so rolled-back or multi-iteration loops cannot coast through QA gates on stale files from an earlier pass.
- **Preflight Dry-Runs (`flux check`) & Auto-Routing (`flux next`):** Self-test exit guards with `flux check` without burning `max_retries`, auto-route conditional branches via `flux next` (`.AUTO`), and chain deterministic `run:` + `auto_advance: true` bookkeeping states without wasting extra LLM turns.
- **Clean Worker Envelopes (`flux prompt --raw` & `worker:`):** Emit clean worker-only instructions free of outer Flux transition chrome, alongside machine-readable dispatch policies (`stateless`, `max_parallel`, `context_files`, `disallowed_globs`).

---

## Quick Start (with `uv`)

Install `flux` globally as a CLI tool from this repository:

```bash
uv tool install -e ~/repos/fluxplayer
```

In any project directory, scaffold a starter `cartridge.yaml` and `AGENTS.md` instructions:

```bash
flux init --template engineering --with-agents-md
flux validate --strict
flux start
```

Available starter templates: `engineering` (default), `research`, `minimal`.

---

## CLI Reference

| Command | Description |
| --- | --- |
| `flux init [-t engineering\|research\|minimal] [--with-agents-md]` | Scaffold a starter `cartridge.yaml` (and optional `AGENTS.md` block) |
| `flux start [-C dir] [-c path] [-D k=v] [--reset] [--set k=v]` | Start or resume a session (binds `cartridge_path` & `constants` in `.flux/state.json`) |
| `flux prompt [--raw] [-s STATE]` | Emit active state instructions (`--raw` outputs clean worker-only prompt) |
| `flux check [TARGET] [--set k=v]` | Dry-run exit guardrails against active session without mutating state or retries |
| `flux step <TARGET> [--dry-run] [--set k=v] [--data JSON]` | Run guardrails and transition to `<TARGET>` (exits `0` on pass, `2` if blocked) |
| `flux next [--dry-run] [--set k=v]` | Evaluate forward transitions in order and take the first passing branch (`.AUTO`) |
| `flux back` | Pop the history stack and return to the previous state |
| `flux goto <STATE> --reason "..."` | Jump to a named state as an audited operator override |
| `flux claim [--worker ID] [--pid PID]` / `flux release` | Claim or release an active-worker lease in `.flux/state.json` |
| `flux status [--json]` | Inspect active state, sub-cartridge status, worker lease, history, and `data` |
| `flux log [-n LIMIT] [--json]` | View the append-only `.flux/audit.jsonl` transition & guardrail history |
| `flux reset` | Clear `.flux/state.json` (and `.flux/sub/*.json`) |
| `flux validate [--strict] [--json]` | Statically lint states, sub-cartridges, `{placeholders}`, reachability, and guards |
| `flux graph` | Output a Mermaid `stateDiagram-v2` diagram (including nested sub-cartridges) |
| `flux export -c cartridge.py [-o cartridge.yaml]` | Export a static Python cartridge to YAML |
| `flux guide [-c cartridge.yaml]` | Print drop-in `AGENTS.md` / `CLAUDE.md` instructions |

*(All session commands accept `-C / --project-dir <dir>`, `-c / --cartridge <path>`, and `--json`.)*

---

## Built-in Guardrail Types

| Type | Example / Keys | What It Verifies |
| --- | --- | --- |
| `command` *(or plain string)* | `- command: uv run pytest -q` (`timeout`, `cwd`, `expect_exit_code`) | Shell command exits with expected code (injects `{cartridge_dir}`, `{working_dir}`, `FLUX_*` env vars) |
| `file_exists` | `path: PLAN.md` (or `paths: [...]`), `non_empty: true`, `newer_than: [...]`, `fresh: true` | File/dir exists, is non-empty, and satisfies freshness rules |
| `file_contains` | `path: PLAN.md`, `contains: "## Verification"` (`newer_than`, `fresh`) | File matches substring or regex and is fresh |
| `file_not_contains` | `path: src`, `pattern: "TODO\|FIXME"`, `regex: true` | Scans file or directory tree and fails with `file:line` if matched |
| `json_valid` / `yaml_valid` | `path: spec.json`, `required_keys: [...]`, `expected_values: {...}`, `newer_than: [...]` | File parses cleanly as JSON/YAML, satisfies key/value assertions, and is fresh |
| `data_has` | `required_keys: [review_summary]`, `non_empty: true`, `expected_values: {...}` | Session `data` (set via `--set` or `--data`) contains required keys/values |
| `callable` *(Python cartridges)* | `guards: [my_validator_fn]` | Python function `(ctx: GuardContext)` or `(data, ctx)` -> `bool \| GuardResult \| (bool, str)` |

### Special Routing Targets
- `.SELF` — Stay in the current state (default `on_fail`).
- `.BACK` (or `.PREVIOUS`) — Pop the previous state from the persisted session history stack.
- `.AUTO` — Automatically pick the first outgoing transition whose guards pass (`flux next`).
- `<STATE_NAME>` — Route directly to any named state (supports `state_aliases` for renamed states).

---

## Development

```bash
uv sync
uv run pytest
uv run ruff check src tests
```
