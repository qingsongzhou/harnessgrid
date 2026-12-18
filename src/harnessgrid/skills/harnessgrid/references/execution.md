# Running Workflows via MCP (Preferred in UI Hosts) or CLI

> Whenever `harnessgrid` / `harnessgrid_harnessgrid` MCP tools (`hgrid_plan`, `hgrid_status`, `hgrid_capabilities`, `hgrid_apply`, `hgrid_rollback`) are exposed in the current host, use MCP and do not launch `hgrid run` from the shell. Running shell `hgrid run` in a UI host both skips the interactive card and bypasses the `plan_confirmation_required` gate. In text-only MCP clients (no UI extension), preview the roster and wait for user confirmation before calling `hgrid_run`.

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
