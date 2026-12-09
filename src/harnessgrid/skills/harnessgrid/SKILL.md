---
name: harnessgrid
description: Invoke HarnessGrid (`hgrid`) to run quota-aware multi-harness workflows (code_strict, app_builder, research_ops, and parallel A/B/C -> D council_decision) with automatic 429 failover, cross-family review, and reversible time-machine apply/rollback.
---

# HarnessGrid Skill (`hgrid`)

Use this skill whenever the user mentions **HarnessGrid** / **`hgrid`**, asks to check available local harnesses/models, requests multi-model coding or quota-failover execution, or asks for **multi-expert independent analysis followed by a final synthesizer decision (A/B/C -> D)**.

## 1. Conversational Discovery & Routing Preview

- When the user asks **"what harnesses/models are available?"**:
  Run `hgrid_capabilities` (MCP) or `hgrid doctor --json` (CLI) and summarize installed harnesses, usable `route_id`s, and active cooldowns in plain language.
- When the user asks **"who will handle each stage by default?"**:
  Run `hgrid routes --role architect`, `hgrid routes --role implementer`, and `hgrid routes --role verifier --exclude-family <impl_family>`.

## 2. Built-in Playbooks

| Playbook ID | Pattern | When to use |
| :--- | :--- | :--- |
| `code_strict` | Design -> Sandbox Impl <-> Auto-Repair -> Cross-Family Verify | Existing Git repos, bug fixes, feature iterations |
| `app_builder` | Spec -> UI/Backend Build <-> Smoke Repair -> Verify | Building a new app/prototype (silent Git time-machine if no `.git`) |
| `research_ops` | Outline -> Draft (Folder Sandbox) -> Fact-Check | Non-code folders, reports, PM/ops documents |
| `council_decision` | **Parallel blind `analyst_a`, `analyst_b`, `analyst_c` -> Synthesizer `decision` (D)** | Architecture trade-offs, product/strategy decisions needing 3 independent perspectives before D decides |

## 3. Running Workflows via MCP (Preferred — Renders Interactive UI Card!) or CLI

> **IMPORTANT**: Whenever `harnessgrid` / `harnessgrid_harnessgrid` MCP tools (`hgrid_plan`, `hgrid_run`, `hgrid_status`, `hgrid_capabilities`, `hgrid_apply`, `hgrid_rollback`) are available in the host (e.g. Antigravity), **ALWAYS call the MCP tools instead of shell `hgrid ...`**. Calling MCP tools automatically renders the interactive **HarnessGrid MCP App card** inline in the conversation; running shell `hgrid` via `run_command` only prints plain terminal text and will NOT open the UI card!

1. **MCP Tools (`hgrid mcp` / `harnessgrid_harnessgrid`)**:
   - **Pre-run Confirmation & Single-run Tweak (Default in UI hosts)**:
     - Unless the user explicitly says **"直接跑 / 立刻执行 / 不用确认 / run immediately"**, ALWAYS call `hgrid_plan(goal=..., workspace_path=..., playbook=..., design_context=..., strategy=..., pinned_routes=...)` FIRST!
     - `hgrid_plan` pops up an interactive **Pre-run Plan Card** inline showing the planned roster (parallel A/B/C -> D or Design -> Impl -> Verify) and fallback hints. The user can optionally expand `调整本次模型 ▾` for single-run overrides (without mutating global `config.toml`) and click **`▶ 立即执行`** with **zero LLM tokens**, turning the card directly into a live running monitor!
     - After calling `hgrid_plan`, briefly summarize the proposed roster in 2-3 lines and tell the user they can tweak models directly on the card or click `▶ 立即执行`. Do **not** call `hgrid_run` in the same turn unless the user asked to skip confirmation.
   - **Direct Launch (`hgrid_run`)**:
     - When the user explicitly requests immediate execution without preview, call `hgrid_run(goal=..., workspace_path=..., playbook=..., design_context=..., strategy=..., pinned_routes=...)`.
   - For **A/B/C -> D Council Mode**:
     - Default diverse families (no pinned models): `hgrid_plan(playbook="council_decision", goal=..., workspace_path=...)` — HarnessGrid automatically spreads `analyst_a`, `analyst_b`, `analyst_c` across distinct model families in parallel (none sees the others' output), then feeds all 3 reports to `decision` (D).
     - User-specified models/harnesses: inspect `route_id`s via `hgrid_capabilities` / `hgrid doctor --json`, then pass `pinned_routes={"analyst_a": "...", "analyst_b": "...", "analyst_c": "...", "decision": "..."}`.
   - Call `hgrid_status(task_id=...)` to read `deliverables`, `council_decision_markdown` (if council mode), and dual-tone events.
   - To chain a council decision into implementation: pass the approved `decision.md` content as `design_context` into a subsequent `code_strict` or `app_builder` plan/run!
2. **CLI Fallback (for CLI-only harnesses without MCP)**:
   ```bash
   hgrid doctor --json
   hgrid run --playbook council_decision --workspace . "<decision topic>"
   hgrid run --playbook council_decision --workspace . \
     --pin analyst_a=<route_a> --pin analyst_b=<route_b> \
     --pin analyst_c=<route_c> --pin decision=<route_d> "<decision topic>"
   hgrid status <task_id> --json
   hgrid apply <task_id>
   hgrid rollback <task_id>
   ```

## 4. Mandatory Execution Transparency & Roster Broadcast

- **Always announce the Collaboration Roster to the user when starting or reporting a HarnessGrid run**:
  - For **`council_decision`** (or any parallel workflow): explicitly list **which models are running parallel independent analysis/decision** (`analyst_a`, `analyst_b`, `analyst_c`) and **which model is performing the final synthesis** (`decision`), based on the `execution_plan_announced` event / `roster` returned by HarnessGrid.
  - For **`code_strict` / `app_builder` / `research_ops`**: explicitly list which model is assigned to architecture/design, implementation, and cross-family verification.
- **Report runtime events honestly**: if a route fails over (`route_failover`), triggers quorum degradation (`council_quorum_degraded`), or fails (`stage_failed`), surface the exact affected stage, model, and reason to the user. Never present a host fallback as a completed HarnessGrid multi-model run.

## 5. Safety & Cost Rules

- **Subscription-First, Metered-API-Last**: Always let HarnessGrid exhaust healthy subscription plans (`subscription_oauth`) before falling back to paid per-token APIs (`metered_api`, e.g., direct DeepSeek API). Only pin a metered API explicitly if the user specifically requests it.
- Never hardcode model IDs unless the user explicitly names them; let HarnessGrid's autonomous `SmartSelector` choose across available families and fail over on `429`.
- Never auto-apply sandbox changes without presenting the verification summary (`verdict`, `files_changed`, `failovers`, or `decision.md`) to the user first unless explicitly authorized.
