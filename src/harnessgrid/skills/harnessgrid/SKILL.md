---
name: harnessgrid
description: Invoke HarnessGrid (`hgrid`) to run quota-aware multi-harness workflows (code_strict, app_builder, research_ops, and parallel A/B/C -> D council_decision) with automatic 429 failover, cross-family review, and reversible time-machine apply/rollback.
---

# HarnessGrid Skill (`hgrid`)

Use this skill whenever the user mentions **HarnessGrid** / **`hgrid`**, asks to check available local harnesses/models, requests multi-model coding or quota-failover execution, or asks for **multi-expert independent analysis followed by a final synthesizer decision (A/B/C -> D)**.

For explicit HarnessGrid workflow requests, never substitute host subagents or a simulated council. Keep constraints in goal. If a required guarantee cannot be provided, explain the limitation and stop without executing. Do not treat prompt instructions as enforced isolation.

## 1. Conversational Discovery & Routing Preview

- When the user asks **"what harnesses/models are available?"**:
  Run `hgrid_capabilities` (MCP) or `hgrid doctor --json` (CLI) and summarize installed harnesses, usable `route_id`s, and active cooldowns in plain language.
- When the user asks **"who will handle each stage by default?"**:
  Run `hgrid routes --role architect`, `hgrid routes --role implementer`, and `hgrid routes --role verifier --exclude-family <impl_family>`.

## 2. Built-in Playbooks

For parallel decisions give every analyst the same complete question, materials and criteria.
Do not invent seat-specific perspectives. Only divide research if the user explicitly asks.
Ask D to weigh conflicting evidence, unique findings and common omissions before deciding.

| Playbook ID | Pattern | When to use |
| :--- | :--- | :--- |
| `code_strict` | Design -> Sandbox Impl <-> Auto-Repair -> Cross-Family Verify | Existing Git repos, bug fixes, feature iterations |
| `app_builder` | Spec -> UI/Backend Build <-> Smoke Repair -> Verify | Building a new app/prototype (silent Git time-machine if no `.git`) |
| `research_ops` | Outline -> Draft (Folder Sandbox) -> Fact-Check | Non-code folders, reports, PM/ops documents |
| `council_decision` | **Parallel blind `analyst_a`, `analyst_b`, `analyst_c` -> Synthesizer `decision` (D)** | Architecture trade-offs, product/strategy decisions needing 3 independent perspectives before D decides |

## 3. Running Workflows via MCP (Preferred in UI Hosts) or CLI

> **IMPORTANT**: Whenever `harnessgrid` / `harnessgrid_harnessgrid` MCP tools (`hgrid_plan`, `hgrid_status`, `hgrid_capabilities`, `hgrid_apply`, `hgrid_rollback`) are exposed in the current host, **ALWAYS call the MCP tools and NEVER run shell `hgrid run` via `run_command`**. Running shell `hgrid run` in a UI host both skips the interactive card and bypasses the `plan_confirmation_required` gate. In text-only MCP clients (no UI extension), preview the roster and wait for user confirmation before calling `hgrid_run`.

1. **MCP Tools (`hgrid mcp` / `harnessgrid_harnessgrid`)**:
   - **Interactive confirmation**:
     - Always call `hgrid_plan` and wait for card confirmation (default Alpha policy: zero launches before user confirmation).
     - Only when the user explicitly opts in via `HGRID_ALLOW_DIRECT_COUNCIL=1` and `hgrid_start_council` is exposed by the server, an explicit request with every active reviewer and synthesizer unambiguously specified on subscription routes may use `hgrid_start_council` (no backups, one stable `request_id` per authorization). Never infer a particular version from an ambiguous name.
     - The card shows the main model and ordered subscription backups for each seat. The user can adjust them for this run. Confirmation locks those routes. Newly confirmed active cards poll with gentle backoff (with Pause/Refresh controls); replayed history cards refresh on demand.
   - **Global settings & side-pane monitor (UI hosts with control-plane entrypoints)**:
     - When the user asks to open HarnessGrid global settings, manage channel/model routing, or view the live monitor side pane, call `hgrid_ui_open_console` or `hgrid_ui_open_monitor` directly when exposed.
   - **Text-only execution (`hgrid_run`)**:
     - Preview the assignment and get the user's confirmation, or use `hgrid_run` when they explicitly request immediate execution. Direct launch is available from text-only MCP or standalone CLI.
   - For **A/B/C -> D Council Mode**:
     - For previews use `hgrid_plan(playbook="council_decision", goal=..., workspace_path=...)`. Prefer different model families. Check actual assignments before claiming diversity. A and B, plus optional C, review independently. Only valid reports reach D, with at least two required. Mention missing perspectives and disagreements.
     - User-specified models/harnesses: inspect `route_id`s via `hgrid_capabilities` / `hgrid doctor --json`, then pass `pinned_routes={"analyst_a": "...", "analyst_b": "...", "analyst_c": "...", "decision": "..."}`.
   - Follow the run with data-only `hgrid_status(task_id=...)`. Do not reopen the plan card.
   - Never use `schedule` / timer loops to repeatedly poll `hgrid_status` while a task is `running`. Interactive UI cards poll locally at 0 tokens and automatically notify chat once finished; in non-card flows where synchronous follow-through is required, call `hgrid_wait(task_id=...)` once instead of polling `hgrid_status`.
   - To chain a council decision into implementation: pass the approved `decision.md` content as `design_context` into a subsequent `code_strict` or `app_builder` plan/run!
2. **CLI Fallback (ONLY for terminal environments without HarnessGrid MCP mounted)**:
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

## 4. Chat during interactive runs

- Put only the task, seat responsibilities and constraints in goal. Keep preview and confirmation instructions outside goal.
- In an interactive UI host the card shows the Collaboration Roster. Before confirmation, reply with a single fixed sentence in the user's language (Chinese: `请在卡片中选择模型并确认执行。` / English: `Choose the models in the card and confirm to start.` / equivalent single sentence for other languages). Do NOT add a second sentence, repeat the roster/backups, or start answering the task. Text-only hosts still show a compact roster before confirmation.
- Card confirmation can launch outside chat. Check `hgrid_status` with the task ID or original `pln_` ID before reporting status. Never infer non-execution from silence or relaunch on lookup failure.
- Never use `schedule` / timer loops to repeatedly poll `hgrid_status` while a task is `running`. Interactive UI cards poll locally at 0 tokens and automatically notify chat once finished; in non-card flows where synchronous follow-through is required, call `hgrid_wait(task_id=...)` once instead of polling `hgrid_status`.
- While running, reply once in the user's language, e.g. `你选择的 X 和 Y 正在执行任务。` / `Your selected models (X and Y) are running the task.` Use the confirmed active analyst models from `execution_plan_announced`, excluding skipped seats, backups and the later synthesizer. For other workflows use the active models. Do not output tables, IDs or technical detail while running.
- Follow through completion or pause without adding a separate checking preamble if a launch acknowledgement was already sent. Give the decision directly. For every switched seat include final model, backup number and subscription label from `council_progress.assignments`. Distinguish requested from observed models and never infer missing evidence.
- **ID disclosure by lifecycle**: For actionable or abnormal states (`ready_to_apply`, `waiting_quota`, `failed`), `ui/message` fallback lookups, or when the user asks, append the verified `task_id` (or label `plan_id: pln_...` if only a plan ID is known) at the end. For plain read-only `completed` runs, deliver the clean conclusion directly without cluttering the reply with IDs unless requested.

## 5. Safety & Cost Rules

- **Subscription-First, Metered-API-Last**: Always let HarnessGrid exhaust healthy subscription plans (`subscription_oauth`) before falling back to paid per-token APIs (`metered_api`, e.g., direct DeepSeek API). Only pin a metered API explicitly if the user specifically requests it.
- Never hardcode model IDs unless the user explicitly names them; let HarnessGrid's autonomous `SmartSelector` choose across available families and fail over on `429`.
- Never auto-apply sandbox changes without presenting the verification summary (`verdict`, `files_changed`, `failovers`, or `decision.md`) to the user first unless explicitly authorized.
