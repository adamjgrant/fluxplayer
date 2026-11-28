"""Tests for Flux v3.3 multi-provider `models`, `provider_models`, and sub-cartridge constant inheritance."""

from __future__ import annotations

from pathlib import Path

from flux_player import FluxEngine, load_cartridge


def test_provider_models_switches_anthropic_to_gemini_argon_neon_hydrogen(tmp_path: Path) -> None:
    cart_file = tmp_path / "cartridge.yaml"
    cart_file.write_text(
        """
name: Multi-Provider Demo
model_provider: anthropic
constants:
  model_provider:
    default: anthropic
    choices: [anthropic, gemini]
provider_models:
  gemini:
    opus: argon
    sonnet: neon
    haiku: hydrogen
initial_state: PLAN
states:
  PLAN:
    persona: Architect
    model: opus
    worker:
      provider: anthropic
      model: opus
    prompt: Plan with {model_provider}.
    transitions:
      - target: BUILD
  BUILD:
    persona: Builder
    models:
      anthropic: sonnet
      gemini: neon
    prompt: Build it.
    transitions:
      - target: CHECK
  CHECK:
    persona: Fast Checker
    model: haiku
    terminal: true
    prompt: Done.
""",
        encoding="utf-8",
    )

    # Default anthropic mode
    c_anth = load_cartridge(cart_file, base_dir=tmp_path, ignore_session_constants=True)
    assert c_anth.model_provider == "anthropic"
    assert c_anth.states["PLAN"].model == "opus"
    assert c_anth.states["PLAN"].models == {"anthropic": "opus", "gemini": "argon"}
    assert c_anth.states["BUILD"].model == "sonnet"
    assert c_anth.states["CHECK"].model == "haiku"

    # Gemini mode (-D model_provider=gemini)
    c_gem = load_cartridge(
        cart_file,
        base_dir=tmp_path,
        constants={"model_provider": "gemini"},
        ignore_session_constants=True,
    )
    assert c_gem.model_provider == "gemini"
    assert c_gem.states["PLAN"].model == "argon"
    assert c_gem.states["PLAN"].worker is not None
    assert c_gem.states["PLAN"].worker.provider == "gemini"
    assert c_gem.states["PLAN"].worker.model == "argon"
    assert c_gem.states["BUILD"].model == "neon"
    assert c_gem.states["CHECK"].model == "hydrogen"

    engine = FluxEngine(c_gem, working_dir=tmp_path)
    out = engine.start(reset=True)
    assert out.model == "argon"
    assert out.models == {"anthropic": "opus", "gemini": "argon"}
    assert "**Required Gemini Model:** `argon`" in out.rendered_output
    assert "anthropic=`opus`" in out.rendered_output


def test_subcartridge_inherits_matching_parent_constants(tmp_path: Path) -> None:
    sub_file = tmp_path / "sub_cartridge.yaml"
    sub_file.write_text(
        """
name: Child Machine
model_provider: anthropic
constants:
  model_provider:
    default: anthropic
    choices: [anthropic, gemini]
provider_models:
  gemini:
    haiku: hydrogen
initial_state: SUB_START
states:
  SUB_START:
    persona: Child Worker
    model: haiku
    terminal: true
    prompt: Child running on {model_provider}.
""",
        encoding="utf-8",
    )

    parent_file = tmp_path / "cartridge.yaml"
    parent_file.write_text(
        """
name: Parent Machine
model_provider: anthropic
constants:
  model_provider:
    default: anthropic
    choices: [anthropic, gemini]
  parent_only_flag:
    default: true
    choices: [false, true]
provider_models:
  gemini:
    sonnet: neon
initial_state: DELEGATE
states:
  DELEGATE:
    persona: Parent Controller
    model: sonnet
    subcartridge:
      path: sub_cartridge.yaml
      state_file: .flux/sub.json
    terminal: true
    prompt: Delegating.
""",
        encoding="utf-8",
    )

    parent = load_cartridge(
        parent_file,
        base_dir=tmp_path,
        constants={"model_provider": "gemini", "parent_only_flag": False},
    )
    eng = FluxEngine(parent, working_dir=tmp_path)
    out = eng.start(reset=True)
    assert out.model == "neon"
    assert out.subcartridge_status is not None
    assert out.subcartridge_status["model"] == "hydrogen"
    assert "Child running on gemini." in out.subcartridge_status["raw_prompt"]


def test_python_build_cartridge_dynamic_model_provider_still_maps_provider_models(tmp_path: Path) -> None:
    py_cart = tmp_path / "cartridge.py"
    py_cart.write_text(
        """
CONSTANTS = {"model_provider": {"default": "anthropic", "choices": ["anthropic", "gemini"]}}
PROVIDER_MODELS = {"gemini": {"opus": "argon", "sonnet": "neon", "haiku": "hydrogen"}}

def build_cartridge(constants=None):
    prov = (constants or {}).get("model_provider", "anthropic")
    return {
        "name": "Dynamic Py Cartridge",
        "constants": CONSTANTS,
        "model_provider": prov,
        "provider_models": PROVIDER_MODELS,
        "initial_state": "START",
        "states": {
            "START": {"model": "haiku", "worker": {"provider": "anthropic", "model": "haiku"}, "terminal": True, "prompt": "hi"}
        },
    }
""",
        encoding="utf-8",
    )
    loaded = load_cartridge(py_cart, base_dir=tmp_path, constants={"model_provider": "gemini"})
    assert loaded.states["START"].model == "hydrogen"
    assert loaded.states["START"].models == {"anthropic": "haiku", "gemini": "hydrogen"}

