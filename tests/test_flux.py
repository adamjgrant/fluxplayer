"""Comprehensive test suite for Flux Player v3.1."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from flux import Flux
from flux_player.cli import EXIT_ERROR, EXIT_GUARD_BLOCKED, EXIT_OK, run_cli
from flux_player.engine import (
    ConstantMutationError,
    FluxEngine,
    InvalidTransitionError,
    StateMismatchError,
    StateNotFoundError,
)
from flux_player.loader import (
    CartridgeLoadError,
    export_python_to_yaml,
    load_cartridge,
    normalize_cartridge,
)
from flux_player.models import GuardContext, GuardResult
from flux_player.renderer import render_mermaid
from flux_player.validator import has_validation_errors, validate_cartridge

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestLoaderAndSchema:
    def test_resolves_relative_to_cwd_not_install_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cart_file = tmp_path / "cartridge.yaml"
        cart_file.write_text(
            "states:\n  START:\n    terminal: true\n    prompt: Hello from tmp_path\n",
            encoding="utf-8",
        )
        cart = load_cartridge()
        assert cart.source_path == cart_file.resolve()
        assert cart.schema_version == "3.0"
        assert "START" in cart.states

    def test_python_cartridges_do_not_collide_in_sys_modules(self, tmp_path: Path) -> None:
        dir_a = tmp_path / "proj_a"
        dir_b = tmp_path / "proj_b"
        dir_a.mkdir()
        dir_b.mkdir()

        (dir_a / "cartridge.py").write_text(
            "cartridge = {'START': {'prompt': 'From A', 'events': []}}\n",
            encoding="utf-8",
        )
        (dir_b / "cartridge.py").write_text(
            "cartridge = {'START': {'prompt': 'From B', 'events': []}}\n",
            encoding="utf-8",
        )

        cart_a = load_cartridge(dir_a / "cartridge.py")
        cart_b = load_cartridge(dir_b / "cartridge.py")
        assert cart_a.states["START"].prompt == "From A"
        assert cart_b.states["START"].prompt == "From B"

    def test_legacy_v2_cartridge_loads_cleanly(self) -> None:
        raw_v2 = {
            "START": {
                "role": "Friendly coach",
                "prompt": "Say hi",
                "events": [{"target": "NEXT", "if_the_user": "replies"}],
            },
            "NEXT": {
                "prompt": "Follow up",
                "events": [{"target": ".SELF", "if_the_user": "continues"}],
            },
        }
        cart = normalize_cartridge(raw_v2)
        assert cart.schema_version == "2.0"
        assert cart.role == "Friendly coach"
        assert cart.states["START"].transitions[0].when == "If the user replies"

    def test_export_python_to_yaml(self, tmp_path: Path) -> None:
        py_file = tmp_path / "cartridge.py"
        py_file.write_text(
            "cartridge = {'states': {'START': {'prompt': 'Hi', 'terminal': True}}}\n",
            encoding="utf-8",
        )
        yaml_path = export_python_to_yaml(py_file)
        assert yaml_path == tmp_path / "cartridge.yaml"
        loaded = load_cartridge(yaml_path)
        assert loaded.states["START"].prompt == "Hi"
        assert loaded.states["START"].terminal is True

    def test_export_rejects_unserializable_callable(self, tmp_path: Path) -> None:
        py_file = tmp_path / "cartridge.py"
        py_file.write_text(
            "cartridge = {'states': {'START': {'prompt': lambda d: 'dynamic', 'terminal': True}}}\n",
            encoding="utf-8",
        )
        with pytest.raises(CartridgeLoadError, match="callable"):
            export_python_to_yaml(py_file)

    @pytest.mark.parametrize(
        "rel_path",
        [
            "examples/life_coach/cartridge.yaml",
            "examples/rock_paper_scissors/cartridge.yaml",
            "examples/find_maura_murray/cartridge.py",
            "examples/feature_pipeline/cartridge.yaml",
            "examples/python_guardrails/cartridge.py",
            "examples/release_pipeline/cartridge.py",
        ],
    )
    def test_all_bundled_examples_validate_without_errors(self, rel_path: str) -> None:
        cart = load_cartridge(REPO_ROOT / rel_path)
        issues = validate_cartridge(cart)
        errors = [i for i in issues if i.severity == "error"]
        assert errors == [], f"Unexpected validation errors in {rel_path}: {errors}"


class TestValidator:
    def test_detects_missing_start_and_dead_targets(self) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "BEGIN": {
                        "prompt": "No START state",
                        "transitions": [{"target": "GHOST"}],
                        "on_fail": "MISSING_FAIL",
                        "max_retries": 0,
                    }
                }
            }
        )
        issues = validate_cartridge(cart)
        assert has_validation_errors(issues)
        messages = "\n".join(i.message for i in issues)
        assert "Initial state 'START' does not exist" in messages
        assert "unknown state 'GHOST'" in messages
        assert "unknown state 'MISSING_FAIL'" in messages
        assert "max_retries" in messages

    def test_detects_invalid_regex_and_unreachable_states(self) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "START": {
                        "prompt": "Start",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": [
                                    {
                                        "type": "file_contains",
                                        "path": "a.txt",
                                        "pattern": "[unclosed",
                                        "regex": True,
                                    }
                                ],
                            }
                        ],
                    },
                    "DONE": {"terminal": True, "prompt": "Done"},
                    "ORPHAN": {"terminal": True, "prompt": "Never visited"},
                }
            }
        )
        issues = validate_cartridge(cart)
        assert any(i.severity == "error" and "invalid regex" in i.message for i in issues)
        assert any(i.severity == "warning" and "ORPHAN" in i.message for i in issues)

    def test_strict_validation_flags_undeclared_placeholders_and_dead_end_cycles(self) -> None:
        cart = normalize_cartridge(
            {
                "initial_data": {"vol": 1},
                "states": {
                    "START": {
                        "expected_outputs": ["out-{vol_typo}.md"],
                        "prompt": "Start",
                        "transitions": [{"target": "TRAP"}, {"target": "DONE"}],
                    },
                    "TRAP": {
                        "prompt": "Stuck loop",
                        "transitions": [{"target": "TRAP"}],
                    },
                    "DONE": {"terminal": True, "prompt": "Done"},
                },
            }
        )
        issues = validate_cartridge(cart)
        assert not has_validation_errors(issues, strict=False)
        assert has_validation_errors(issues, strict=True)
        msgs = "\n".join(i.message for i in issues)
        assert "{vol_typo}" in msgs
        assert "TRAP" in msgs


class TestGuardsAndFailureRouting:
    def test_file_and_content_guards_block_then_pass(self, tmp_path: Path) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "START": {
                        "prompt": "Write PLAN.md",
                        "transitions": [
                            {
                                "target": "IMPLEMENT",
                                "guards": [
                                    {"type": "file_exists", "path": "PLAN.md", "non_empty": True},
                                    {
                                        "type": "file_contains",
                                        "path": "PLAN.md",
                                        "contains": "## Verification",
                                    },
                                ],
                                "fail_prompt": "Plan rejected (attempt {attempt}):\n{errors}",
                            }
                        ],
                    },
                    "IMPLEMENT": {
                        "prompt": "Write clean src code",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": [
                                    {
                                        "type": "file_not_contains",
                                        "path": "src",
                                        "pattern": "TODO|FIXME",
                                        "regex": True,
                                    }
                                ],
                            }
                        ],
                    },
                    "DONE": {"terminal": True, "prompt": "Shipped!"},
                }
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        engine.start()

        out1 = engine.step("IMPLEMENT")
        assert not out1.passed
        assert out1.current_state == "START"
        assert "Plan rejected (attempt 1):" in out1.remediation_message
        assert "missing: PLAN.md" in out1.remediation_message

        (tmp_path / "PLAN.md").write_text("# Plan\nJust wing it.\n", encoding="utf-8")
        out2 = engine.step("IMPLEMENT")
        assert not out2.passed
        assert out2.attempt == 2
        assert "## Verification" in out2.remediation_message

        (tmp_path / "PLAN.md").write_text("# Plan\n## Verification\nRun pytest.\n", encoding="utf-8")
        out3 = engine.step("IMPLEMENT")
        assert out3.passed
        assert out3.current_state == "IMPLEMENT"

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "app.py").write_text("def run():\n    # TODO: finish\n    return 1\n", encoding="utf-8")
        out4 = engine.step("DONE")
        assert not out4.passed
        assert out4.current_state == "IMPLEMENT"
        assert "app.py:2" in out4.rendered_output

        (src_dir / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        out5 = engine.step("DONE")
        assert out5.passed
        assert out5.current_state == "DONE"
        assert out5.terminal is True

    def test_command_json_yaml_and_data_guards(self, tmp_path: Path) -> None:
        (tmp_path / "out.json").write_text('{"status": "ok", "meta": {"count": 2}}', encoding="utf-8")
        (tmp_path / "cfg.yaml").write_text("enabled: true\n", encoding="utf-8")

        cart = normalize_cartridge(
            {
                "states": {
                    "START": {
                        "prompt": "Run checks",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": [
                                    'test "$FLUX_STATE" = "START"',
                                    {
                                        "type": "json_valid",
                                        "path": "out.json",
                                        "required_keys": ["meta.count"],
                                        "expected_values": {"status": "ok"},
                                    },
                                    {
                                        "type": "yaml_valid",
                                        "path": "cfg.yaml",
                                        "expected_values": {"enabled": True},
                                    },
                                    {
                                        "type": "data_has",
                                        "required_keys": ["reviewer"],
                                        "non_empty": True,
                                    },
                                ],
                            }
                        ],
                    },
                    "DONE": {"terminal": True, "prompt": "Approved by {reviewer}"},
                }
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        engine.start()

        blocked = engine.step("DONE")
        assert not blocked.passed
        assert "reviewer" in blocked.rendered_output

        passed = engine.step("DONE", data_updates={"reviewer": "Adam"})
        assert passed.passed
        assert "Approved by Adam" in passed.rendered_output

    def test_max_retries_escalates_back_to_previous_state(self, tmp_path: Path) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "START": {
                        "prompt": "Create design",
                        "transitions": [{"target": "CODE"}],
                    },
                    "CODE": {
                        "prompt": "Write code",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": [{"command": "exit 1"}],
                                "on_fail": ".SELF",
                                "max_retries": 2,
                                "on_max_retries": ".BACK",
                                "fail_prompt": "Retry #{attempt}/{max_retries} in CODE.",
                                "max_retries_prompt": "Failed {attempt} times! Back to {previous_state} to rethink.",
                            }
                        ],
                    },
                    "DONE": {"terminal": True, "prompt": "Complete"},
                }
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        engine.start()
        assert engine.step("CODE").current_state == "CODE"

        fail_1 = engine.step("DONE")
        assert not fail_1.passed
        assert not fail_1.escalated
        assert fail_1.current_state == "CODE"
        assert "Retry #1/2 in CODE." in fail_1.remediation_message

        fail_2 = engine.step("DONE")
        assert not fail_2.passed
        assert fail_2.escalated
        assert fail_2.current_state == "START"
        assert "Failed 2 times! Back to START to rethink." in fail_2.remediation_message

        session = engine.load_session()
        assert session is not None
        assert session.attempts == {}
        assert session.history == []

    def test_explicit_on_fail_recovery_state_and_history_back(self, tmp_path: Path) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "START": {"prompt": "Step 1", "transitions": [{"target": "BUILD"}]},
                    "BUILD": {
                        "prompt": "Step 2",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": [{"type": "file_exists", "path": "artifact.bin"}],
                                "on_fail": "TRIAGE",
                                "fail_prompt": "Build failed; entering TRIAGE.",
                            }
                        ],
                    },
                    "TRIAGE": {
                        "prompt": "Diagnose missing artifact",
                        "transitions": [{"target": ".BACK", "when": "Return to BUILD"}],
                    },
                    "DONE": {"terminal": True, "prompt": "Done"},
                }
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        engine.start()
        engine.step("BUILD")

        triage_out = engine.step("DONE")
        assert not triage_out.passed
        assert triage_out.current_state == "TRIAGE"
        assert "Build failed; entering TRIAGE." in triage_out.rendered_output

        back_out = engine.step(".BACK")
        assert back_out.passed
        assert back_out.current_state == "BUILD"

        (tmp_path / "artifact.bin").write_bytes(b"ok")
        done_out = engine.step("DONE")
        assert done_out.passed
        assert done_out.current_state == "DONE"

    def test_before_hook_callable_guard_and_json_safe_prompt_templates(self, tmp_path: Path) -> None:
        def bump_visits(data: dict) -> None:
            data["visits"] = data.get("visits", 0) + 1

        def custom_check(ctx: GuardContext) -> GuardResult:
            ok = ctx.data.get("token") == "secret"
            return GuardResult("token_check", ok, "Bad token" if not ok else "OK")

        cart = normalize_cartridge(
            {
                "initial_data": {"project": "flux"},
                "states": {
                    "START": {
                        "before": bump_visits,
                        "prompt": 'Project={project}, visits={visits}, json={"example": 123}',
                        "transitions": [{"target": "DONE", "guards": [custom_check]}],
                    },
                    "DONE": {
                        "before": bump_visits,
                        "terminal": True,
                        "prompt": lambda d: f"Finished after {d['visits']} visits",
                    },
                },
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        start_out = engine.start()
        assert 'Project=flux, visits=1, json={"example": 123}' in start_out.rendered_output

        fail_out = engine.step("DONE", data_updates={"token": "wrong"})
        assert not fail_out.passed
        assert "Bad token" in fail_out.rendered_output

        pass_out = engine.step("DONE", data_updates={"token": "secret"})
        assert pass_out.passed
        assert "Finished after 2 visits" in pass_out.rendered_output

    def test_anti_spoofing_blocks_mismatched_expected_state(self, tmp_path: Path) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "START": {"prompt": "Start", "transitions": [{"target": "MID"}]},
                    "MID": {"prompt": "Mid", "transitions": [{"target": "DONE"}]},
                    "DONE": {"terminal": True, "prompt": "Done"},
                }
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        engine.start()

        with pytest.raises(StateMismatchError, match="currently in 'START'"):
            engine.step("DONE", expected_from_state="MID")

    def test_invalid_transition_and_missing_state_errors(self, tmp_path: Path) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "START": {"prompt": "Start", "transitions": [{"target": "DONE"}]},
                    "DONE": {"terminal": True, "prompt": "Done"},
                }
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        engine.start()

        with pytest.raises(InvalidTransitionError, match="not a valid transition"):
            engine.step("NONEXISTENT")

        with pytest.raises(StateNotFoundError):
            engine.step("DONE", expected_from_state="GHOST", stateless=True)


class TestFluxV31Enhancements:
    def test_session_bound_cartridge_dir_and_project_dir_without_symlinks(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        skill_dir = tmp_path / "skill_store"
        scripts_dir = skill_dir / "scripts"
        scripts_dir.mkdir(parents=True)
        (scripts_dir / "helper.py").write_text(
            "import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('built-from-skill\\n')\n",
            encoding="utf-8",
        )
        cart_path = skill_dir / "cartridge.yaml"
        cart_path.write_text(
            "name: Bound Skill\n"
            "states:\n"
            "  START:\n"
            "    prompt: Run `{cartridge_dir}/scripts/helper.py`\n"
            "    transitions:\n"
            "      - target: DONE\n"
            "        guards:\n"
            "          - command: python3 \"{cartridge_dir}/scripts/helper.py\" \"{working_dir}/out.txt\"\n"
            "          - type: file_contains\n"
            "            path: out.txt\n"
            "            contains: built-from-skill\n"
            "  DONE:\n"
            "    terminal: true\n"
            "    prompt: Finished!\n",
            encoding="utf-8",
        )

        proj_dir = tmp_path / "isolated_project"
        proj_dir.mkdir()

        # Start once with `-C <proj> -c <skill/cartridge.yaml>` (zero symlinks in proj_dir!)
        assert run_cli(["-C", str(proj_dir), "start", "-c", str(cart_path)]) == EXIT_OK
        start_out = capsys.readouterr().out
        assert str(skill_dir.resolve()) in start_out

        # Subsequent calls need NEITHER `cd` NOR `-c`!
        assert run_cli(["-C", str(proj_dir), "status", "--json"]) == EXIT_OK
        st_json = json.loads(capsys.readouterr().out)
        assert st_json["current_state"] == "START"

        assert run_cli(["-C", str(proj_dir), "step", "DONE"]) == EXIT_OK
        capsys.readouterr()
        assert (proj_dir / "out.txt").read_text(encoding="utf-8").strip() == "built-from-skill"

    def test_fresh_outputs_and_newer_than_reject_stale_artifacts_on_rollback(
        self, tmp_path: Path
    ) -> None:
        cart = normalize_cartridge(
            {
                "initial_state": "DRAFT",
                "states": {
                    "DRAFT": {
                        "expected_outputs": ["draft.md"],
                        "prompt": "Write draft.md",
                        "transitions": [{"target": "QA"}],
                    },
                    "QA": {
                        "expected_outputs": ["qa.md"],
                        "fresh_outputs": True,
                        "prompt": "Write fresh qa.md",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": [
                                    {
                                        "type": "file_contains",
                                        "path": "qa.md",
                                        "contains": "VERDICT: PASS",
                                        "newer_than": ["draft.md"],
                                    }
                                ],
                            },
                            {"target": "DRAFT", "when": "Send back for edits"},
                        ],
                    },
                    "DONE": {"terminal": True, "prompt": "Shipped"},
                }
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        engine.start()

        draft_file = tmp_path / "draft.md"
        qa_file = tmp_path / "qa.md"
        draft_file.write_text("v1 draft\n", encoding="utf-8")
        assert engine.step("QA").current_state == "QA"

        qa_file.write_text("VERDICT: PASS\n", encoding="utf-8")
        # Roll back to DRAFT, update draft.md, and re-enter QA while old qa.md still sits on disk!
        assert engine.step("DRAFT").current_state == "DRAFT"
        time.sleep(0.01)
        draft_file.write_text("v2 revised draft\n", encoding="utf-8")
        assert engine.step("QA").current_state == "QA"

        # Attempting to exit QA with the untouched stale qa.md MUST fail!
        stale_attempt = engine.step("DONE")
        assert not stale_attempt.passed
        assert "stale" in stale_attempt.rendered_output.lower() or "older than" in stale_attempt.rendered_output.lower()

        # Updating qa.md after draft.md makes it both fresh since QA entry and newer_than draft.md
        time.sleep(0.01)
        qa_file.write_text("Re-reviewed v2\nVERDICT: PASS\n", encoding="utf-8")
        clean_attempt = engine.step("DONE")
        assert clean_attempt.passed
        assert clean_attempt.current_state == "DONE"

    def test_dry_run_check_does_not_burn_max_retries(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        cart_file = tmp_path / "cartridge.yaml"
        cart_file.write_text(
            "states:\n"
            "  START:\n"
            "    transitions:\n"
            "      - target: WORK\n"
            "  WORK:\n"
            "    expected_outputs: [deliverable.txt]\n"
            "    transitions:\n"
            "      - target: DONE\n"
            "        max_retries: 2\n"
            "        on_max_retries: START\n"
            "  DONE:\n"
            "    terminal: true\n",
            encoding="utf-8",
        )
        assert run_cli(["-C", str(tmp_path), "start"]) == EXIT_OK
        assert run_cli(["-C", str(tmp_path), "step", "WORK"]) == EXIT_OK
        capsys.readouterr()

        # Run `flux check` 5 times in a row while deliverable.txt is missing — must NOT escalate to START!
        for _ in range(5):
            assert run_cli(["-C", str(tmp_path), "check"]) == EXIT_GUARD_BLOCKED
            out = capsys.readouterr().out
            assert "FLUX CHECK BLOCKED (Dry Run)" in out

        assert run_cli(["-C", str(tmp_path), "status", "--json"]) == EXIT_OK
        status = json.loads(capsys.readouterr().out)
        assert status["current_state"] == "WORK"
        assert status["attempts"] == {}

    def test_prompt_raw_worker_metadata_hooks_leases_goto_log_and_aliases(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        py_cart = tmp_path / "cartridge.py"
        py_cart.write_text(
            "def prep(data, ctx):\n"
            "    data['has_proj'] = ctx.working_dir.is_dir()\n"
            "    return data\n\n"
            "cartridge = {\n"
            "    'name': 'Ops Pipeline',\n"
            "    'state_aliases': {'OLD_REVIEW': 'REVIEW'},\n"
            "    'states': {\n"
            "        'START': {\n"
            "            'before': prep,\n"
            "            'worker': {\n"
            "                'provider': 'gemini',\n"
            "                'model': 'gemini-3-pro',\n"
            "                'stateless': True,\n"
            "                'max_parallel': 3,\n"
            "                'context_files': ['input.md'],\n"
            "                'disallowed_globs': ['*.png'],\n"
            "            },\n"
            "            'on_exit': [{'command': 'python3 -c \"import json; print(json.dumps({\\\\\"exit_stamp\\\\\": 42}))\"', 'parse_json_data': True}],\n"
            "            'prompt': 'Pure worker instructions (has_proj={has_proj}).',\n"
            "            'transitions': [{'target': 'REVIEW'}],\n"
            "        },\n"
            "        'REVIEW': {'terminal': True, 'prompt': 'Review stamp={exit_stamp}'},\n"
            "    },\n"
            "}\n",
            encoding="utf-8",
        )
        assert run_cli(["-C", str(tmp_path), "start"]) == EXIT_OK
        rendered = capsys.readouterr().out
        assert "**Required Gemini Model:** `gemini-3-pro`" in rendered
        assert "forbid_read=[`*.png`]" in rendered

        # `flux prompt --raw` strips outer Flux chrome completely
        assert run_cli(["-C", str(tmp_path), "prompt", "--raw"]) == EXIT_OK
        raw_p = capsys.readouterr().out.strip()
        assert raw_p == "Pure worker instructions (has_proj=True)."
        assert "Allowed Next Transitions" not in raw_p

        # Worker lease claim & release
        assert run_cli(["-C", str(tmp_path), "claim", "--worker", "agent-1", "--pid", str(os.getpid())]) == EXIT_OK
        capsys.readouterr()
        assert run_cli(["-C", str(tmp_path), "status", "--json"]) == EXIT_OK
        st = json.loads(capsys.readouterr().out)
        assert st["active_worker"]["worker_id"] == "agent-1"
        assert st["active_worker"]["alive"] is True
        assert run_cli(["-C", str(tmp_path), "release", "--worker", "agent-1"]) == EXIT_OK
        capsys.readouterr()

        # Advance START -> REVIEW (triggers `on_exit` JSON data hook)
        assert run_cli(["-C", str(tmp_path), "next"]) == EXIT_OK
        rev_out = capsys.readouterr().out
        assert "Review stamp=42" in rev_out

        # Operator `goto` back to START, then simulate old state name in state.json to verify `state_aliases`
        assert run_cli(["-C", str(tmp_path), "goto", "START", "--reason", "Hotfix test"]) == EXIT_OK
        capsys.readouterr()

        sf = tmp_path / ".flux" / "state.json"
        raw_state = json.loads(sf.read_text(encoding="utf-8"))
        raw_state["current_state"] = "OLD_REVIEW"
        sf.write_text(json.dumps(raw_state), encoding="utf-8")

        assert run_cli(["-C", str(tmp_path), "status", "--json"]) == EXIT_OK
        aliased = json.loads(capsys.readouterr().out)
        assert aliased["current_state"] == "REVIEW"

        # Audit log JSONL persisted both `step` and `goto`
        assert run_cli(["-C", str(tmp_path), "log", "--json"]) == EXIT_OK
        log_data = json.loads(capsys.readouterr().out)
        events = [e["event"] for e in log_data["entries"]]
        assert "step" in events and "goto" in events

    def test_release_pipeline_subcartridge_quota_rollback_and_auto_advance_loop(
        self, tmp_path: Path
    ) -> None:
        cart = load_cartridge(REPO_ROOT / "examples" / "release_pipeline" / "cartridge.py")
        mermaid = render_mermaid(cart)
        assert "state VERIFY_MODULE {" in mermaid
        assert "VERIFY_MODULE__QA_LINT" in mermaid

        engine = FluxEngine(cart, working_dir=tmp_path)
        s0 = engine.start()
        assert s0.persona == "Release Architect" and s0.model == "opus"

        (tmp_path / "manifest.json").write_text('{"modules": [1, 2]}\n', encoding="utf-8")
        s1 = engine.step("DRAFT_MODULE")
        assert s1.passed and s1.current_state == "DRAFT_MODULE" and s1.data["module"] == 1

        # Test QUOTA_PAUSED halt & .BACK resume
        paused = engine.step("QUOTA_PAUSED")
        assert paused.passed and paused.current_state == "QUOTA_PAUSED"
        (tmp_path / "RESUME.md").write_text("Paused on rate limit\n", encoding="utf-8")
        resumed = engine.step(".BACK")
        assert resumed.passed and resumed.current_state == "DRAFT_MODULE"

        # Write Module 1 draft & enter VERIFY_MODULE (which auto-starts `qa_subcartridge.py`)
        (tmp_path / "modules").mkdir()
        (tmp_path / "modules" / "mod-1.md").write_text("# Mod 1\n## Summary\nClean.\n", encoding="utf-8")
        v1 = engine.step("VERIFY_MODULE")
        assert v1.passed and v1.current_state == "VERIFY_MODULE"
        assert v1.subcartridge_status is not None
        assert v1.subcartridge_status["current_state"] == "QA_LINT"

        # Parent refuses to advance to PACKAGE_MODULE before sub-cartridge reaches terminal QA_SIGNOFF!
        premature = engine.step("PACKAGE_MODULE")
        assert not premature.passed
        assert "must reach a terminal state" in premature.rendered_output

        # Step the sub-cartridge directly through `engine.step("QA_SIGNOFF")`!
        (tmp_path / "qa").mkdir()
        time.sleep(0.01)
        (tmp_path / "qa" / "mod-1-lint.md").write_text("All clean\nVERDICT: PASS\n", encoding="utf-8")
        sub_done = engine.step("QA_SIGNOFF")
        assert sub_done.passed
        assert sub_done.subcartridge_status is not None
        assert sub_done.subcartridge_status["terminal"] is True

        # Now parent advances to PACKAGE_MODULE
        pkg1 = engine.step("PACKAGE_MODULE")
        assert pkg1.passed and pkg1.current_state == "PACKAGE_MODULE"
        (tmp_path / "dist").mkdir()
        (tmp_path / "dist" / "mod-1.pkg").write_bytes(b"pkg-1")

        # `step(".AUTO")` (`flux next`) picks `ADVANCE_MODULE`, increments module -> 2, and `auto_advance` lands on `DRAFT_MODULE`!
        m2_draft = engine.step(".AUTO")
        assert m2_draft.passed
        assert m2_draft.current_state == "DRAFT_MODULE"
        assert m2_draft.data["module"] == 2
        assert "ADVANCE_MODULE" in m2_draft.auto_steps

        # Complete Module 2 end-to-end via `.AUTO`
        (tmp_path / "modules" / "mod-2.md").write_text("# Mod 2\n## Summary\nClean.\n", encoding="utf-8")
        assert engine.step(".AUTO").current_state == "VERIFY_MODULE"
        time.sleep(0.01)
        (tmp_path / "qa" / "mod-2-lint.md").write_text("VERDICT: PASS\n", encoding="utf-8")
        assert engine.step(".AUTO").subcartridge_status["terminal"] is True
        assert engine.step(".AUTO").current_state == "PACKAGE_MODULE"
        (tmp_path / "dist" / "mod-2.pkg").write_bytes(b"pkg-2")

        # On Module 2 of 2, `.AUTO` automatically routes to `RELEASE_COMPLETE`!
        done = engine.step(".AUTO")
        assert done.passed and done.current_state == "RELEASE_COMPLETE" and done.terminal is True


class TestCLISubcommandsAndLegacyCompatibility:
    def test_cli_end_to_end_workflow(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)

        assert run_cli(["init", "--template", "engineering", "--with-agents-md"]) == EXIT_OK
        assert (tmp_path / "cartridge.yaml").is_file()
        assert (tmp_path / "AGENTS.md").is_file()
        capsys.readouterr()

        assert run_cli(["validate", "--json"]) == EXIT_OK
        val_json = json.loads(capsys.readouterr().out)
        assert val_json["valid"] is True

        assert run_cli(["graph"]) == EXIT_OK
        mermaid_out = capsys.readouterr().out
        assert "stateDiagram-v2" in mermaid_out
        assert "START --> IMPLEMENT" in mermaid_out

        assert run_cli(["start"]) == EXIT_OK
        start_out = capsys.readouterr().out
        assert "FLUX STATE: `START`" in start_out

        assert run_cli(["step", "IMPLEMENT"]) == EXIT_GUARD_BLOCKED
        blocked_out = capsys.readouterr().out
        assert "FLUX GUARDRAIL BLOCKED" in blocked_out

        (tmp_path / "PLAN.md").write_text("# Plan\n## Verification\nTest it\n", encoding="utf-8")
        assert run_cli(["step", "IMPLEMENT"]) == EXIT_OK
        capsys.readouterr()

        assert run_cli(["status", "--json"]) == EXIT_OK
        status_json = json.loads(capsys.readouterr().out)
        assert status_json["current_state"] == "IMPLEMENT"
        assert status_json["history"] == ["START"]

        assert run_cli(["back"]) == EXIT_OK
        back_out = capsys.readouterr().out
        assert "FLUX STATE: `START`" in back_out

        assert run_cli(["reset"]) == EXIT_OK
        assert not (tmp_path / ".flux" / "state.json").exists()

        assert run_cli(["validate", "-c", "missing.yaml"]) == EXIT_ERROR

    def test_legacy_flux_class_shim(self) -> None:
        flux = Flux()
        cartridge = {
            "START": {
                "role": "Helper",
                "prompt": "Starting prompt",
                "events": [
                    {"if_the_user": "says go", "target": "NEXT"},
                    {"if_the_user": "stays", "target": ".SELF"},
                ],
            },
            "NEXT": {
                "prompt": lambda data: f"Foo is {data.get('foo', 'none')}",
                "events": [{"if_the_user": "loops", "target": ".SELF"}],
            },
        }
        dot_self_out = flux.call_method_on_state(cartridge, "START", ".SELF")
        assert "Starting prompt" in dot_self_out

        next_out = flux.call_method_on_state(cartridge, "START", "NEXT", data={"foo": "bar"})
        assert "Foo is bar" in next_out

    def test_mermaid_renders_failure_edges(self) -> None:
        cart = normalize_cartridge(
            {
                "states": {
                    "START": {
                        "prompt": "Go",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": ["pytest"],
                                "on_fail": "REPAIR",
                                "max_retries": 3,
                                "on_max_retries": "ESCALATE",
                            }
                        ],
                    },
                    "REPAIR": {"prompt": "Fix", "transitions": [{"target": "START"}]},
                    "ESCALATE": {"terminal": True, "prompt": "Ask human"},
                    "DONE": {"terminal": True, "prompt": "Done"},
                }
            }
        )
        diagram = render_mermaid(cart)
        assert "START --> REPAIR : on_fail" in diagram
        assert "START --> ESCALATE : max_retries (3)" in diagram

    def test_persona_model_and_interpolated_expected_outputs(self, tmp_path: Path) -> None:
        cart = normalize_cartridge(
            {
                "initial_data": {"vol": 2},
                "states": {
                    "START": {
                        "persona": "Scene Screenwriter",
                        "model": "sonnet",
                        "role": "Writes natural dialogue.",
                        "expected_outputs": ["scenes-volume-{vol}.md"],
                        "prompt": "Write Volume {vol} scenes.",
                        "transitions": [
                            {
                                "target": "DONE",
                                "guards": [
                                    {
                                        "type": "file_contains",
                                        "path": "scenes-volume-{vol}.md",
                                        "contains": "## Fact notes",
                                    }
                                ],
                            }
                        ],
                    },
                    "DONE": {"persona": "Showrunner", "model": "opus", "terminal": True, "prompt": "All done"},
                },
            }
        )
        engine = FluxEngine(cart, working_dir=tmp_path)
        start_out = engine.start()
        assert start_out.persona == "Scene Screenwriter"
        assert start_out.model == "sonnet"
        assert start_out.expected_outputs == ["scenes-volume-2.md"]
        assert "**Virtual Persona:** Scene Screenwriter" in start_out.rendered_output
        assert "**Required Anthropic Model:** `sonnet`" in start_out.rendered_output
        assert "`scenes-volume-2.md`" in start_out.rendered_output

        blocked = engine.step("DONE")
        assert not blocked.passed
        assert "scenes-volume-2.md" in blocked.rendered_output

        (tmp_path / "scenes-volume-2.md").write_text("Dialogue...\n## Fact notes\nVerified.\n", encoding="utf-8")
        passed = engine.step("DONE")
        assert passed.passed
        assert passed.persona == "Showrunner"
        assert passed.model == "opus"


class TestCartridgeConstants:
    def test_declarative_if_constant_prunes_graph_and_persists_in_session(
        self, tmp_path: Path
    ) -> None:
        cart_yaml = tmp_path / "cartridge.yaml"
        cart_yaml.write_text(
            """
name: DualModeWorkflow
constants:
  lite_mode:
    default: false
    choices: [true, false]
    description: Skip heavy research stage when true
states:
  START:
    prompt: "Start (lite={lite_mode})"
    transitions:
      - target: HEAVY_RESEARCH
        unless_constant:
          lite_mode: true
      - target: BUILD
        if_constant:
          lite_mode: true
  HEAVY_RESEARCH:
    unless_constant:
      lite_mode: true
    prompt: "Deep research"
    transitions:
      - target: BUILD
  BUILD:
    prompt: "Build output"
    transitions:
      - target: DONE
  DONE:
    terminal: true
    prompt: "Finished (lite={constants.lite_mode})"
""",
            encoding="utf-8",
        )

        # Default mode (`lite_mode=false`): HEAVY_RESEARCH is active
        default_cart = load_cartridge(cart_yaml, ignore_session_constants=True)
        assert default_cart.constants == {"lite_mode": False}
        assert "HEAVY_RESEARCH" in default_cart.states
        assert not has_validation_errors(validate_cartridge(default_cart), strict=True)

        # Start session via CLI with `-D lite_mode=true`
        rc = run_cli(["-C", str(tmp_path), "start", "-D", "lite_mode=true"])
        assert rc == EXIT_OK

        # Subsequent commands WITHOUT `-D` remember the bound constant & pruned state machine!
        reloaded = load_cartridge(base_dir=tmp_path)
        assert reloaded.constants == {"lite_mode": True}
        assert "HEAVY_RESEARCH" not in reloaded.states
        assert [t.target for t in reloaded.states["START"].transitions] == ["BUILD"]
        assert not has_validation_errors(validate_cartridge(reloaded), strict=True)
        mermaid = render_mermaid(reloaded)
        assert "HEAVY_RESEARCH" not in mermaid
        assert "START --> BUILD" in mermaid

        # Attempting to mutate a locked constant via `-D` or `--set` fails with EXIT_ERROR
        assert run_cli(["-C", str(tmp_path), "step", "BUILD", "-D", "lite_mode=false"]) == EXIT_ERROR
        assert run_cli(["-C", str(tmp_path), "step", "BUILD", "--set", "lite_mode=false"]) == EXIT_ERROR

        # Valid transitions work seamlessly on the specialized graph
        assert run_cli(["-C", str(tmp_path), "step", "BUILD"]) == EXIT_OK
        assert run_cli(["-C", str(tmp_path), "step", "DONE"]) == EXIT_OK

        # `--reset` unlocks constants for a brand-new session
        assert run_cli(["-C", str(tmp_path), "start", "--reset", "-D", "lite_mode=false"]) == EXIT_OK
        after_reset = load_cartridge(base_dir=tmp_path)
        assert after_reset.constants == {"lite_mode": False}
        assert "HEAVY_RESEARCH" in after_reset.states

    def test_python_build_cartridge_factory_and_invalid_constant_validation(
        self, tmp_path: Path
    ) -> None:
        py_cart = tmp_path / "cartridge.py"
        py_cart.write_text(
            """
CONSTANTS = {
    "flavor": {"default": "standard", "choices": ["standard", "express"]},
}

def build_cartridge(constants):
    express = constants["flavor"] == "express"
    states = {
        "START": {
            "prompt": f"Flavor={constants['flavor']}",
            "transitions": [{"target": "DONE" if express else "QA"}],
        },
        "DONE": {"terminal": True, "prompt": "Complete"},
    }
    if not express:
        states["QA"] = {"prompt": "Run QA", "transitions": [{"target": "DONE"}]}
    return {"name": "FactoryCart", "states": states}
""",
            encoding="utf-8",
        )

        c_std = load_cartridge(py_cart)
        assert set(c_std.states) == {"START", "QA", "DONE"}

        c_exp = load_cartridge(py_cart, constants={"flavor": "express"})
        assert set(c_exp.states) == {"START", "DONE"}

        with pytest.raises(CartridgeLoadError, match="Unknown cartridge constant"):
            load_cartridge(py_cart, constants={"bogus": 1})

        with pytest.raises(CartridgeLoadError, match="Invalid value"):
            load_cartridge(py_cart, constants={"flavor": "turbo"})

        eng = FluxEngine(c_exp, working_dir=tmp_path)
        eng.start()
        with pytest.raises(ConstantMutationError):
            eng.step("DONE", data_updates={"flavor": "standard"})

