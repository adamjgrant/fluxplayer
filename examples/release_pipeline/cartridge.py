"""Generic multi-module release pipeline showcasing Flux v3.1 features.

Demonstrates:
- Persona & model tiers across multi-stage workflows
- Nested `subcartridge` delegation (`qa_subcartridge.py`)
- `fresh_outputs` and `newer_than` stale-artifact protection
- `QUOTA_PAUSED` emergency halt + `.BACK` history rollback
- Deterministic `auto_advance` + `before(data, ctx)` looping across modules 1..N
"""

from __future__ import annotations

from typing import Any

from flux_player.models import GuardContext, GuardResult


def sync_module_state(data: dict[str, Any], ctx: GuardContext) -> dict[str, Any]:
    mod = int(data.get("module", 1))
    data["module"] = mod
    data.setdefault("total_modules", 2)
    manifest = ctx.working_dir / "manifest.json"
    if manifest.is_file():
        data["has_manifest"] = True
    return data


def increment_module(data: dict[str, Any], ctx: GuardContext) -> dict[str, Any]:
    data["module"] = int(data.get("module", 1)) + 1
    return sync_module_state(data, ctx)


def guard_more_modules(ctx: GuardContext) -> GuardResult:
    mod = int(ctx.data.get("module", 1))
    total = int(ctx.data.get("total_modules", 1))
    return GuardResult("more_modules", mod < total, f"Module {mod}/{total}")


def guard_all_modules_done(ctx: GuardContext) -> GuardResult:
    mod = int(ctx.data.get("module", 1))
    total = int(ctx.data.get("total_modules", 1))
    return GuardResult("all_modules_done", mod >= total, f"Completed {mod}/{total}")


cartridge = {
    "name": "Multi-Module Documentation Release Pipeline",
    "initial_state": "START",
    "initial_data": {
        "module": 1,
        "total_modules": 2,
    },
    "state_aliases": {
        "LEGACY_DRAFT_STAGE": "DRAFT_MODULE",
    },
    "states": {
        "START": {
            "persona": "Release Architect",
            "model": "opus",
            "before": sync_module_state,
            "expected_outputs": ["manifest.json"],
            "prompt": "Write `manifest.json` defining the release modules.",
            "transitions": [
                {
                    "target": "DRAFT_MODULE",
                    "when": "manifest.json is valid",
                    "guards": [
                        {"type": "json_valid", "path": "manifest.json", "non_empty": True}
                    ],
                }
            ],
        },
        "DRAFT_MODULE": {
            "persona": "Technical Writer",
            "model": "sonnet",
            "worker": {
                "provider": "anthropic",
                "model": "sonnet",
                "stateless": True,
                "context_files": ["manifest.json"],
                "disallowed_globs": ["*.bin"],
            },
            "expected_outputs": ["modules/mod-{module}.md"],
            "fresh_outputs": True,
            "prompt": "Draft `modules/mod-{module}.md` for Module {module} of {total_modules}.",
            "transitions": [
                {
                    "target": "VERIFY_MODULE",
                    "when": "Module draft contains ## Summary",
                    "guards": [
                        {
                            "type": "file_contains",
                            "path": "modules/mod-{module}.md",
                            "contains": "## Summary",
                        }
                    ],
                    "on_fail": ".SELF",
                    "max_retries": 2,
                    "on_max_retries": "START",
                },
                {
                    "target": "QUOTA_PAUSED",
                    "when": "Rate limit reached",
                    "bypass_guards": True,
                },
            ],
        },
        "VERIFY_MODULE": {
            "persona": "QA Coordinator",
            "model": "sonnet",
            "subcartridge": {
                "path": "qa_subcartridge.py",
                "data_in": {"module": "{module}"},
                "reset_on_enter": True,
            },
            "prompt": "Complete the nested Module QA sub-cartridge for Module {module}.",
            "transitions": [
                {
                    "target": "PACKAGE_MODULE",
                    "when": "Nested QA sub-cartridge reached terminal state",
                    "on_fail": ".SELF",
                }
            ],
        },
        "PACKAGE_MODULE": {
            "persona": "Release Packager",
            "model": "haiku",
            "expected_outputs": ["dist/mod-{module}.pkg"],
            "fresh_outputs": True,
            "prompt": "Package `dist/mod-{module}.pkg` and run `flux next`.",
            "transitions": [
                {
                    "target": "ADVANCE_MODULE",
                    "when": "More modules remain",
                    "guards": [guard_more_modules],
                },
                {
                    "target": "RELEASE_COMPLETE",
                    "when": "All modules packaged",
                    "guards": [guard_all_modules_done],
                },
            ],
        },
        "ADVANCE_MODULE": {
            "persona": "Module Counter",
            "model": "haiku",
            "before": increment_module,
            "auto_advance": True,
            "prompt": "Advancing to Module {module}.",
            "transitions": [
                {"target": "DRAFT_MODULE", "when": "Ready for next module"}
            ],
        },
        "QUOTA_PAUSED": {
            "persona": "Checkpoint Controller",
            "model": "haiku",
            "expected_outputs": ["RESUME.md"],
            "prompt": "Record checkpoint in `RESUME.md` and resume later with `flux back`.",
            "transitions": [{"target": ".BACK", "when": "Quota restored"}],
        },
        "RELEASE_COMPLETE": {
            "persona": "Release Architect",
            "model": "haiku",
            "terminal": True,
            "prompt": "All {total_modules} modules verified and packaged.",
        },
    },
}
