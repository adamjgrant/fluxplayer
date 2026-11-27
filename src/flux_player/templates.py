"""Starter cartridge templates for `flux init`."""

from __future__ import annotations

ENGINEERING_TEMPLATE = """name: Engineering Feature Workflow
description: Multi-step plan, implement, and verification workflow with automated guardrails.
role: You are a senior software engineer working methodically one phase at a time.

states:
  START:
    prompt: |
      Analyze the task requirements and write a concise implementation plan to `PLAN.md`.
      Include sections for `## Goal`, `## Changes`, and `## Verification`.
    transitions:
      - target: IMPLEMENT
        when: PLAN.md is written and complete
        guards:
          - type: file_exists
            path: PLAN.md
            non_empty: true
          - type: file_contains
            path: PLAN.md
            contains: "## Verification"
        on_fail: .SELF
        fail_prompt: |
          `PLAN.md` did not pass muster:
          {errors}

          Create or update `PLAN.md` and ensure it includes a `## Verification` section before advancing.

  IMPLEMENT:
    prompt: |
      Execute the plan in `PLAN.md`. Write clean, modular code and unit tests covering happy paths and edge cases.
      Do not leave `TODO` or `FIXME` placeholders behind.
    transitions:
      - target: REVIEW
        when: Code and unit tests are implemented and passing
        guards:
          - command: uv run pytest -q
          - type: file_not_contains
            path: src
            pattern: "TODO|FIXME"
            regex: true
        on_fail: .SELF
        max_retries: 3
        on_max_retries: .BACK
        fail_prompt: |
          Implementation checks failed (attempt {attempt}/{max_retries}):
          {errors}

          Fix the failing tests or remove any remaining TODO/FIXME markers, then run `flux step REVIEW` again.
        max_retries_prompt: |
          Implementation failed {attempt} consecutive times:
          {errors}

          Rolling back to `START`. Re-evaluate your assumptions and revise `PLAN.md` with a simpler, sounder design before coding again.
      - target: .BACK
        when: Discovered an architectural flaw requiring plan updates

  REVIEW:
    prompt: |
      Review `git status` and `git diff` for regressions, security issues, and edge cases.
      Record a short review summary when advancing: `flux step DONE --set review_summary="..."`
    transitions:
      - target: DONE
        when: Self-review is clean and summary is recorded
        guards:
          - type: data_has
            required_keys: [review_summary]
            non_empty: true
        on_fail: .SELF
        fail_prompt: |
          Please attach a non-empty `review_summary` when completing review:
          `flux step DONE --set review_summary="Verified tests and diff"`
      - target: IMPLEMENT
        when: Found an issue during review that needs code fixes

  DONE:
    terminal: true
    prompt: |
      All guardrails passed! Review summary: {review_summary}
      Present a concise final summary of changes and verification results to the user.
"""

RESEARCH_TEMPLATE = """name: Structured Research & Synthesis Workflow
description: Multi-step research pipeline ensuring sourced evidence before synthesis.
role: You are a rigorous technical researcher who verifies primary sources before drawing conclusions.

states:
  START:
    prompt: |
      Clarify the research question, scope, and evaluation criteria in `NOTES.md` under `## Scope`.
    transitions:
      - target: GATHER
        when: Research scope is documented in NOTES.md
        guards:
          - type: file_exists
            path: NOTES.md
            non_empty: true
          - type: file_contains
            path: NOTES.md
            contains: "## Scope"
        fail_prompt: |
          Create `NOTES.md` with a `## Scope` section first:
          {errors}

  GATHER:
    prompt: |
      Gather primary facts, benchmarks, or citations and append them under `## Findings` in `NOTES.md`.
    transitions:
      - target: SYNTHESIZE
        when: Concrete findings and citations are recorded in NOTES.md
        guards:
          - type: file_contains
            path: NOTES.md
            contains: "## Findings"
        fail_prompt: |
          Document concrete findings under `## Findings` in `NOTES.md` before synthesizing:
          {errors}
      - target: .BACK
        when: Need to narrow or adjust the research scope

  SYNTHESIZE:
    prompt: |
      Write the final polished deliverable to `REPORT.md` including `## Summary` and `## Recommendations`.
    transitions:
      - target: DONE
        when: REPORT.md is complete and verified against NOTES.md
        guards:
          - type: file_exists
            path: REPORT.md
            non_empty: true
          - type: file_contains
            path: REPORT.md
            contains: "## Recommendations"
        max_retries: 2
        on_max_retries: GATHER
        fail_prompt: |
          `REPORT.md` is incomplete (attempt {attempt}/{max_retries}):
          {errors}
        max_retries_prompt: |
          `REPORT.md` failed validation {attempt} times. Returning to `GATHER` to ensure `NOTES.md` has everything needed.

  DONE:
    terminal: true
    prompt: |
      Research report `REPORT.md` passed all checks. Share the key takeaways with the user.
"""

MINIMAL_TEMPLATE = """name: Minimal Workflow
role: You are a focused assistant working step-by-step.

states:
  START:
    prompt: |
      Complete the primary task and verify your work before advancing to DONE.
    transitions:
      - target: DONE
        when: Task is complete and verified

  DONE:
    terminal: true
    prompt: |
      Workflow complete. Summarize the outcome for the user.
"""

TEMPLATES: dict[str, str] = {
    "engineering": ENGINEERING_TEMPLATE,
    "research": RESEARCH_TEMPLATE,
    "minimal": MINIMAL_TEMPLATE,
}
