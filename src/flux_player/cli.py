"""CLI entrypoint for Flux Player v3.1 (supporting modern subcommands + legacy v2 flags)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from flux_player.engine import ConstantMutationError, FluxEngine, FluxError, default_state_file
from flux_player.loader import (
    CartridgeLoadError,
    bound_constants_from_session,
    export_python_to_yaml,
    load_cartridge,
    resolve_cartridge_path,
)
from flux_player.renderer import RenderStyle, render_agent_guide, render_mermaid
from flux_player.templates import TEMPLATES
from flux_player.validator import has_validation_errors, validate_cartridge

SUBCOMMANDS = frozenset(
    {
        "init",
        "start",
        "step",
        "check",
        "next",
        "prompt",
        "back",
        "goto",
        "log",
        "claim",
        "release",
        "status",
        "reset",
        "validate",
        "graph",
        "export",
        "guide",
    }
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_GUARD_BLOCKED = 2


def _parse_scalar_value(raw: str) -> Any:
    lowered = raw.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in ("null", "none"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    if (raw.startswith("{") and raw.endswith("}")) or (raw.startswith("[") and raw.endswith("]")):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass
    return raw


def parse_data_inputs(raw_json: str | None, kv_pairs: list[str] | None) -> dict[str, Any]:
    """Merge `--data '{...}'` JSON and `--set key=value` pairs into a dictionary."""
    merged: dict[str, Any] = {}
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON passed to `--data`: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"`--data` JSON must be an object/dict, got {type(parsed).__name__}.")
        merged.update(parsed)

    for pair in kv_pairs or []:
        if "=" not in pair:
            raise ValueError(f"Invalid `--set` argument '{pair}' (expected `key=value`).")
        key, val = pair.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Empty key in `--set {pair}`.")
        merged[key] = _parse_scalar_value(val)

    return merged


def _common_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-C",
        "--project-dir",
        help="Project working directory (defaults to current working directory)",
    )
    common.add_argument("-c", "--cartridge", help="Path to cartridge (.yaml, .yml, or .py)")
    common.add_argument(
        "--state-file",
        help="Custom path to session state JSON (default: <project>/.flux/state.json)",
    )
    common.add_argument(
        "--style",
        choices=["agent", "legacy"],
        default="agent",
        help="Output prompt style (default: agent)",
    )
    common.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON output",
    )
    common.add_argument(
        "-D",
        "--define",
        dest="defines",
        action="append",
        metavar="KEY=VALUE",
        help="Define an immutable cartridge constant KEY=VALUE (locked in session state on start)",
    )
    return common


def _build_subcommand_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="flux",
        description="Flux Player v3.1 — Deterministic state-machine guardrails for LLM agents",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Scaffold a starter cartridge.yaml in the current project")
    p_init.add_argument(
        "-C",
        "--project-dir",
        help="Target project directory (defaults to current directory)",
    )
    p_init.add_argument(
        "-t",
        "--template",
        choices=sorted(TEMPLATES.keys()),
        default="engineering",
        help="Starter workflow template (default: engineering)",
    )
    p_init.add_argument(
        "-o",
        "--output",
        default="cartridge.yaml",
        help="Output cartridge path (default: cartridge.yaml)",
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite output file if it already exists",
    )
    p_init.add_argument(
        "--with-agents-md",
        action="store_true",
        help="Append Flux workflow instructions to AGENTS.md",
    )

    p_start = sub.add_parser(
        "start",
        parents=[common],
        help="Initialize (or resume) a Flux session and print current state instructions",
    )
    p_start.add_argument("--reset", action="store_true", help="Reset existing session back to START")
    p_start.add_argument("-d", "--data", help="Initial/updated session data as JSON object")
    p_start.add_argument(
        "--set",
        dest="kv",
        action="append",
        metavar="KEY=VALUE",
        help="Set a session data key=value pair (repeatable)",
    )

    p_step = sub.add_parser(
        "step",
        parents=[common],
        help="Attempt a state transition, running deterministic guardrails",
    )
    p_step.add_argument("target", help="Target state or transition ID (e.g. REVIEW, .AUTO, .SELF, .BACK)")
    p_step.add_argument("-s", "--state", help="Optional expected current state check")
    p_step.add_argument("-d", "--data", help="Session data updates as JSON object")
    p_step.add_argument(
        "--set",
        dest="kv",
        action="append",
        metavar="KEY=VALUE",
        help="Set a session data key=value pair (repeatable)",
    )
    p_step.add_argument(
        "--stateless",
        action="store_true",
        help="Do not read or write .flux/state.json",
    )
    p_step.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate guardrails against active session without mutating state or retry counters",
    )
    p_step.add_argument(
        "--no-fail-exit",
        action="store_true",
        help="Exit with code 0 even when guardrails block the transition",
    )

    p_check = sub.add_parser(
        "check",
        parents=[common],
        help="Dry-run exit guardrails without incrementing retries or mutating .flux/state.json",
    )
    p_check.add_argument("target", nargs="?", default=".AUTO", help="Optional target transition to check")
    p_check.add_argument("-d", "--data", help="Hypothetical session data updates as JSON object")
    p_check.add_argument(
        "--set",
        dest="kv",
        action="append",
        metavar="KEY=VALUE",
        help="Hypothetical key=value pair (repeatable)",
    )
    p_check.add_argument(
        "--no-fail-exit",
        action="store_true",
        help="Exit with code 0 even when guardrails fail",
    )

    p_next = sub.add_parser(
        "next",
        parents=[common],
        help="Automatically select and execute the first passing forward transition (.AUTO)",
    )
    p_next.add_argument("-d", "--data", help="Session data updates as JSON object")
    p_next.add_argument(
        "--set",
        dest="kv",
        action="append",
        metavar="KEY=VALUE",
        help="Set a session data key=value pair (repeatable)",
    )
    p_next.add_argument(
        "--dry-run",
        action="store_true",
        help="Dry-run auto-routing without mutating state",
    )
    p_next.add_argument(
        "--no-fail-exit",
        action="store_true",
        help="Exit with code 0 even when guardrails block",
    )

    p_prompt = sub.add_parser(
        "prompt",
        parents=[common],
        help="Print instructions for the active (or specified) state without mutating state",
    )
    p_prompt.add_argument(
        "--raw",
        action="store_true",
        help="Emit clean worker-only instructions (omitting outer Flux protocol chrome)",
    )
    p_prompt.add_argument("-s", "--state", help="Inspect prompt for a specific state name")

    p_back = sub.add_parser(
        "back",
        parents=[common],
        help="Roll back to the previous state on the session history stack",
    )
    p_back.add_argument("-d", "--data", help="Session data updates as JSON object")
    p_back.add_argument(
        "--set",
        dest="kv",
        action="append",
        metavar="KEY=VALUE",
        help="Set a session data key=value pair (repeatable)",
    )

    p_goto = sub.add_parser(
        "goto",
        parents=[common],
        help="Jump directly to a named state as an audited operator override",
    )
    p_goto.add_argument("target", help="Destination state name")
    p_goto.add_argument(
        "--reason",
        required=True,
        help="Required audit reason explaining why the manual jump was performed",
    )
    p_goto.add_argument("-d", "--data", help="Session data updates as JSON object")
    p_goto.add_argument(
        "--set",
        dest="kv",
        action="append",
        metavar="KEY=VALUE",
        help="Set a session data key=value pair (repeatable)",
    )

    p_log = sub.add_parser(
        "log",
        parents=[common],
        help="Inspect the full append-only transition & guardrail audit history (.flux/audit.jsonl)",
    )
    p_log.add_argument("-n", "--limit", type=int, default=25, help="Max recent entries to display (0 = all)")

    p_claim = sub.add_parser(
        "claim",
        parents=[common],
        help="Claim an active-worker lease in .flux/state.json",
    )
    p_claim.add_argument("--worker", help="Human-readable worker identifier")
    p_claim.add_argument("--pid", type=int, help="Worker PID (defaults to current PID)")

    p_release = sub.add_parser(
        "release",
        parents=[common],
        help="Release an active-worker lease in .flux/state.json",
    )
    p_release.add_argument("--worker", help="Optional worker ID to match before releasing")

    sub.add_parser("status", parents=[common], help="Inspect active session state, sub-cartridge, worker lease, and data")
    sub.add_parser("reset", parents=[common], help="Delete active .flux/state.json session")

    p_val = sub.add_parser("validate", parents=[common], help="Statically lint cartridge states, sub-cartridges, placeholders, and guards")
    p_val.add_argument("--strict", action="store_true", help="Treat warnings (such as undeclared placeholders) as errors")

    sub.add_parser("graph", parents=[common], help="Render a Mermaid stateDiagram-v2 of the cartridge")

    p_export = sub.add_parser("export", parents=[common], help="Export a static Python cartridge to YAML")
    p_export.add_argument("-o", "--output", help="Destination YAML file path")

    p_guide = sub.add_parser("guide", help="Print drop-in AGENTS.md / CLAUDE.md instructions for Flux")
    p_guide.add_argument("-c", "--cartridge", default="cartridge.yaml", help="Cartridge path to reference")

    return parser


def _build_legacy_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="flux",
        parents=[common],
        description="Flux Player v3.1 — Deterministic state-machine guardrails for LLM agents",
    )
    parser.add_argument("-s", "--state", help="State transitioning from")
    parser.add_argument("-t", "--transition", help="Target state to transition to")
    parser.add_argument("-d", "--data", help="Session data updates as JSON object")
    parser.add_argument(
        "--set",
        dest="kv",
        action="append",
        metavar="KEY=VALUE",
        help="Set a session data key=value pair (repeatable)",
    )
    parser.add_argument(
        "-x",
        "--export",
        action="store_true",
        help="Export a Python cartridge to a YAML file",
    )
    parser.add_argument("--reset", action="store_true", help="Reset session to START")
    parser.add_argument(
        "--stateless",
        action="store_true",
        help="Run transition without reading or writing .flux/state.json",
    )
    parser.add_argument(
        "--no-fail-exit",
        action="store_true",
        help="Exit with code 0 even when guardrails block the transition",
    )
    return parser


def _first_positional(argv: list[str]) -> str | None:
    value_flags = {
        "-C",
        "--project-dir",
        "-c",
        "--cartridge",
        "-s",
        "--state",
        "-t",
        "--transition",
        "-d",
        "--data",
        "-D",
        "--define",
        "--set",
        "--style",
        "--state-file",
        "-o",
        "--output",
        "--reason",
        "-n",
        "--limit",
        "--worker",
        "--pid",
    }
    skip_next = False
    for token in argv:
        if skip_next:
            skip_next = False
            continue
        if token in ("-h", "--help"):
            return None
        if token.startswith("-"):
            if "=" not in token and token in value_flags:
                skip_next = True
            continue
        return token
    return None


def _resolve_dirs(
    project_dir_arg: str | None,
    state_file_arg: str | None,
) -> tuple[Path, Path | None]:
    working_dir = Path(project_dir_arg).expanduser().resolve() if project_dir_arg else Path.cwd().resolve()
    if state_file_arg:
        raw_sf = Path(state_file_arg).expanduser()
        state_file = (raw_sf if raw_sf.is_absolute() else (working_dir / raw_sf)).resolve()
    else:
        state_file = None
    return working_dir, state_file


def _make_engine(
    cartridge_arg: str | None,
    state_file_arg: str | None,
    project_dir_arg: str | None = None,
    style: RenderStyle = "agent",
    defines: dict[str, Any] | None = None,
    reset: bool = False,
) -> FluxEngine:
    working_dir, state_file = _resolve_dirs(project_dir_arg, state_file_arg)
    effective_sf = state_file or default_state_file(working_dir)
    if not reset and defines and effective_sf.is_file():
        bound = bound_constants_from_session(working_dir, state_file=effective_sf)
        for key, val in defines.items():
            if key in bound and bound[key] != val:
                raise ConstantMutationError(
                    f"Cannot redefine locked session constant '{key}={bound[key]!r}' to {val!r}. "
                    "Pass `flux start --reset -D ...` to start a fresh session."
                )
    cartridge = load_cartridge(
        cartridge_arg,
        base_dir=working_dir,
        state_file=effective_sf,
        constants=defines,
        ignore_session_constants=reset,
    )
    return FluxEngine(cartridge=cartridge, working_dir=working_dir, state_file=state_file, style=style)


def _emit_outcome(outcome: Any, as_json: bool, no_fail_exit: bool = False) -> int:
    if as_json:
        print(json.dumps(outcome.to_dict(), indent=2))
    else:
        print(outcome.rendered_output)
    if outcome.passed or no_fail_exit:
        return EXIT_OK
    return EXIT_GUARD_BLOCKED


def run_cli(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    first_pos = _first_positional(args_list)

    try:
        if first_pos in SUBCOMMANDS:
            sub_idx = args_list.index(first_pos)
            reordered = [first_pos] + args_list[:sub_idx] + args_list[sub_idx + 1 :]
            parser = _build_subcommand_parser()
            ns = parser.parse_args(reordered)
            cmd = ns.command

            if cmd == "init":
                base = Path(ns.project_dir).expanduser().resolve() if ns.project_dir else Path.cwd().resolve()
                out_raw = Path(ns.output).expanduser()
                dest = (out_raw if out_raw.is_absolute() else (base / out_raw)).resolve()
                if dest.exists() and not ns.force:
                    print(f"Error: {dest} already exists (use `--force` to overwrite).", file=sys.stderr)
                    return EXIT_ERROR
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(TEMPLATES[ns.template], encoding="utf-8")
                print(f"Created {dest} (template: {ns.template})")
                if ns.with_agents_md:
                    agents_md = dest.parent / "AGENTS.md"
                    snippet = render_agent_guide(dest.name)
                    existing = agents_md.read_text(encoding="utf-8") if agents_md.exists() else ""
                    sep = "\n\n" if existing and not existing.endswith("\n\n") else ""
                    agents_md.write_text(f"{existing}{sep}{snippet}", encoding="utf-8")
                    print(f"Updated {agents_md} with Flux workflow guide.")
                return EXIT_OK

            if cmd == "guide":
                print(render_agent_guide(ns.cartridge))
                return EXIT_OK

            defines = parse_data_inputs(None, getattr(ns, "defines", None))

            if cmd == "export":
                working_dir, state_file = _resolve_dirs(ns.project_dir, ns.state_file)
                resolved = resolve_cartridge_path(
                    ns.cartridge or "cartridge.py",
                    base_dir=working_dir,
                    state_file=state_file,
                )
                yaml_path = export_python_to_yaml(
                    resolved,
                    output_path=ns.output,
                    base_dir=working_dir,
                    constants=defines or None,
                )
                if ns.as_json:
                    print(json.dumps({"exported": str(yaml_path)}))
                else:
                    print(f"Exported YAML cartridge to {yaml_path}")
                return EXIT_OK

            if cmd == "validate":
                working_dir, state_file = _resolve_dirs(ns.project_dir, ns.state_file)
                cartridge = load_cartridge(
                    ns.cartridge,
                    base_dir=working_dir,
                    state_file=state_file,
                    constants=defines or None,
                    ignore_session_constants=bool(defines),
                )
                issues = validate_cartridge(cartridge)
                has_err = has_validation_errors(issues, strict=ns.strict)
                if ns.as_json:
                    print(
                        json.dumps(
                            {
                                "valid": not has_err,
                                "strict": ns.strict,
                                "cartridge": str(cartridge.source_path or cartridge.name),
                                "constants": cartridge.constants,
                                "state_count": len(cartridge.states),
                                "issues": [i.to_dict() for i in issues],
                            },
                            indent=2,
                        )
                    )
                else:
                    if not issues:
                        print(
                            f"✓ Cartridge '{cartridge.name}' is valid "
                            f"({len(cartridge.states)} states, schema v{cartridge.schema_version})."
                        )
                    else:
                        for issue in issues:
                            print(issue.format())
                        status_word = "FAILED" if has_err else "PASSED with warnings"
                        print(f"\nValidation {status_word} ({len(issues)} finding(s)).")
                return EXIT_ERROR if has_err else EXIT_OK

            if cmd == "graph":
                working_dir, state_file = _resolve_dirs(ns.project_dir, ns.state_file)
                cartridge = load_cartridge(
                    ns.cartridge,
                    base_dir=working_dir,
                    state_file=state_file,
                    constants=defines or None,
                    ignore_session_constants=bool(defines),
                )
                mermaid = render_mermaid(cartridge)
                if ns.as_json:
                    print(json.dumps({"mermaid": mermaid}, indent=2))
                else:
                    print(mermaid)
                return EXIT_OK

            if cmd == "reset":
                working_dir, state_file = _resolve_dirs(ns.project_dir, ns.state_file)
                state_path = state_file if state_file is not None else default_state_file(working_dir)
                removed = False
                if state_path.is_file():
                    state_path.unlink()
                    removed = True
                sub_dir = state_path.parent / "sub"
                if sub_dir.is_dir():
                    for child in sub_dir.glob("*.json"):
                        child.unlink(missing_ok=True)
                if ns.as_json:
                    print(json.dumps({"reset": removed, "state_file": str(state_path)}))
                else:
                    print(
                        f"Cleared session {state_path}"
                        if removed
                        else f"No active session at {state_path}"
                    )
                return EXIT_OK

            if cmd == "status":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                session = engine.load_session()
                if session is None:
                    payload = {
                        "active": False,
                        "cartridge": str(engine.cartridge.source_path or engine.cartridge.name),
                        "initial_state": engine.cartridge.initial_state,
                        "constants": engine.cartridge.constants,
                        "state_file": str(engine.state_file),
                    }
                    if ns.as_json:
                        print(json.dumps(payload, indent=2))
                    else:
                        print(
                            f"No active session (cartridge: {engine.cartridge.name}, "
                            f"initial state: {engine.cartridge.initial_state}). Run `flux start` to begin."
                        )
                    return EXIT_OK

                state_cfg = engine.cartridge.states.get(session.current_state)
                allowed = [t.action_id for t in state_cfg.transitions] if state_cfg else []
                resolved_outs = (
                    engine._resolved_outputs(state_cfg, session.data) if state_cfg else []
                )
                worker_spec = engine._resolved_worker(state_cfg, session.data) if state_cfg else None
                worker_lease = engine.get_worker_status(session)
                sub_summary = (
                    engine._subcartridge_summary(state_cfg, session, persist_if_missing=False)
                    if state_cfg and state_cfg.subcartridge
                    else None
                )

                if ns.as_json:
                    info = session.to_dict()
                    info["active"] = True
                    info["persona"] = state_cfg.persona if state_cfg else None
                    info["model"] = state_cfg.model if state_cfg else None
                    info["expected_outputs"] = resolved_outs
                    info["fresh_outputs"] = bool(state_cfg and state_cfg.fresh_outputs)
                    info["terminal"] = bool(state_cfg and state_cfg.terminal)
                    info["allowed_transitions"] = allowed
                    if worker_spec:
                        info["worker"] = worker_spec
                    info["active_worker"] = worker_lease
                    if sub_summary:
                        info["subcartridge"] = sub_summary
                    print(json.dumps(info, indent=2))
                else:
                    print(f"Cartridge:   {engine.cartridge.name} ({engine.cartridge.source_path})")
                    if engine.cartridge.constants:
                        print(f"Constants:   {json.dumps(engine.cartridge.constants)}")
                    print(f"State:       {session.current_state}{' (terminal)' if state_cfg and state_cfg.terminal else ''}")
                    if state_cfg and state_cfg.persona:
                        print(f"Persona:     {state_cfg.persona}")
                    if state_cfg and state_cfg.model:
                        print(f"Model:       {state_cfg.model}")
                    if sub_summary:
                        term_s = " (terminal)" if sub_summary.get("terminal") else ""
                        print(f"Sub-Machine: {sub_summary['cartridge_name']} @ {sub_summary['current_state']}{term_s}")
                    if worker_lease:
                        alive_str = "RUNNING" if worker_lease.get("alive") else "STALE (process exited)"
                        print(
                            f"Worker Lock: {worker_lease.get('worker_id')} (pid={worker_lease.get('pid')}, {alive_str})"
                        )
                    if resolved_outs:
                        print(f"Outputs:     {', '.join(resolved_outs)}")
                    print(f"Step Count:  {session.step_count}")
                    print(f"History:     {' -> '.join(session.history) if session.history else '(empty)'}")
                    print(f"Transitions: {', '.join(allowed) if allowed else '(none)'}")
                    print(f"Data:        {json.dumps(session.data)}")
                    if session.attempts:
                        print(f"Retries:     {json.dumps(session.attempts)}")
                return EXIT_OK

            if cmd == "prompt":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                text = engine.prompt(raw=ns.raw, state_override=ns.state)
                if ns.as_json:
                    print(json.dumps({"raw": ns.raw, "prompt": text}, indent=2))
                else:
                    print(text)
                return EXIT_OK

            if cmd == "log":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                limit = None if ns.limit <= 0 else ns.limit
                entries = engine.read_audit_log(limit=limit)
                if ns.as_json:
                    print(json.dumps({"entries": [e.to_dict() for e in entries]}, indent=2))
                elif not entries:
                    print("No audit log entries recorded yet.")
                else:
                    for e in entries:
                        mark = "PASS" if e.passed else "FAIL"
                        note_s = f" ({e.note})" if e.note else ""
                        dur_s = f" [{e.duration_ms}ms]" if e.duration_ms is not None else ""
                        print(
                            f"{e.timestamp}  {mark:<4}  [{e.event}]  "
                            f"{e.from_state} -> {e.resolved_state} (target={e.requested_target}){dur_s}{note_s}"
                        )
                return EXIT_OK

            if cmd == "claim":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                lease = engine.claim_worker(worker_id=ns.worker, pid=ns.pid)
                if ns.as_json:
                    print(json.dumps(lease, indent=2))
                else:
                    print(
                        f"Claimed worker lease `{lease['worker_id']}` (pid={lease['pid']}) on `{lease['state']}`."
                    )
                return EXIT_OK

            if cmd == "release":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                released = engine.release_worker(worker_id=ns.worker)
                if ns.as_json:
                    print(json.dumps({"released": released}, indent=2))
                else:
                    print("Released worker lease." if released else "No matching active worker lease.")
                return EXIT_OK

            if cmd == "goto":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                updates = parse_data_inputs(ns.data, ns.kv)
                outcome = engine.goto(target_state=ns.target, reason=ns.reason, data_updates=updates)
                return _emit_outcome(outcome, as_json=ns.as_json, no_fail_exit=True)

            if cmd == "start":
                engine = _make_engine(
                    ns.cartridge,
                    ns.state_file,
                    ns.project_dir,
                    style=ns.style,
                    defines=defines,
                    reset=ns.reset,
                )
                updates = parse_data_inputs(ns.data, ns.kv)
                outcome = engine.start(reset=ns.reset, data_updates=updates)
                return _emit_outcome(outcome, as_json=ns.as_json, no_fail_exit=True)

            if cmd == "check":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                updates = parse_data_inputs(ns.data, ns.kv)
                outcome = engine.check(target=ns.target, data_updates=updates)
                return _emit_outcome(outcome, as_json=ns.as_json, no_fail_exit=ns.no_fail_exit)

            if cmd == "next":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                updates = parse_data_inputs(ns.data, ns.kv)
                outcome = engine.step(
                    target=".AUTO",
                    data_updates=updates,
                    dry_run=ns.dry_run,
                )
                return _emit_outcome(outcome, as_json=ns.as_json, no_fail_exit=ns.no_fail_exit)

            if cmd == "step":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                updates = parse_data_inputs(ns.data, ns.kv)
                outcome = engine.step(
                    target=ns.target,
                    expected_from_state=ns.state,
                    data_updates=updates,
                    stateless=ns.stateless,
                    dry_run=ns.dry_run,
                )
                return _emit_outcome(outcome, as_json=ns.as_json, no_fail_exit=ns.no_fail_exit)

            if cmd == "back":
                engine = _make_engine(
                    ns.cartridge, ns.state_file, ns.project_dir, style=ns.style, defines=defines
                )
                updates = parse_data_inputs(ns.data, ns.kv)
                outcome = engine.step(
                    target=".BACK",
                    data_updates=updates,
                    allow_implicit_back=True,
                )
                return _emit_outcome(outcome, as_json=ns.as_json)

        # Legacy / root invocation (`flux`, `flux -c ... -x`, `flux -s START -t NEXT`)
        legacy_parser = _build_legacy_parser()
        ns = legacy_parser.parse_args(args_list)
        defines = parse_data_inputs(None, getattr(ns, "defines", None))

        if ns.export:
            working_dir, state_file = _resolve_dirs(ns.project_dir, ns.state_file)
            target_path = resolve_cartridge_path(
                ns.cartridge or "cartridge.py",
                base_dir=working_dir,
                state_file=state_file,
            )
            yaml_path = export_python_to_yaml(
                target_path, base_dir=working_dir, constants=defines or None
            )
            print(str(yaml_path))
            return EXIT_OK

        engine = _make_engine(
            ns.cartridge,
            ns.state_file,
            ns.project_dir,
            style=ns.style,
            defines=defines,
            reset=ns.reset,
        )
        updates = parse_data_inputs(ns.data, ns.kv)

        if ns.transition is None:
            outcome = engine.start(reset=ns.reset, data_updates=updates, persist=not ns.stateless)
            return _emit_outcome(outcome, as_json=ns.as_json, no_fail_exit=True)

        use_stateless = ns.stateless or (ns.state is not None and not engine.has_session())
        outcome = engine.step(
            target=ns.transition,
            expected_from_state=ns.state,
            data_updates=updates,
            stateless=use_stateless,
        )
        return _emit_outcome(outcome, as_json=ns.as_json, no_fail_exit=ns.no_fail_exit)

    except (FileNotFoundError, CartridgeLoadError, FluxError, ValueError) as exc:
        if "--json" in args_list:
            print(json.dumps({"error": str(exc), "type": type(exc).__name__}, indent=2))
        else:
            print(f"Flux Error: {exc}", file=sys.stderr)
        return EXIT_ERROR


def main() -> None:
    sys.exit(run_cli())


if __name__ == "__main__":
    main()
