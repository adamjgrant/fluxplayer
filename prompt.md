## Workflow Guardrails (Flux State Machine)

This project uses **Flux** (`flux`) to enforce deterministic multi-step execution and guardrails.

1. **Before starting work**, initialize or inspect your current state:
   ```bash
   flux start
   ```
2. **Work strictly within the current state.** Follow ONLY the instructions printed under `## State Instructions`. Do not skip ahead to later steps.
3. **Transition via `flux step`:** Once you complete the current step's requirements, run the matching transition command listed under `## Allowed Next Transitions`:
   ```bash
   flux step <TARGET_STATE>
   ```
   - Persist structured values across states using `--set key=value` or `--data '{"key": "value"}'`.
   - Inspect current state, history, and persisted data anytime with `flux status`.
   - Roll back to the previous state when needed with `flux back`.
4. **Respect Guardrail Blocks & Rollbacks:** If `flux step` outputs `FLUX GUARDRAIL BLOCKED` or `FLUX GUARDRAIL ESCALATED`:
   - Read `## Required Remediation` carefully.
   - Fix every failing check or follow the recovery state's instructions before attempting to advance again.
