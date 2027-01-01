# Running Workflows via MCP (Preferred in UI Hosts) or CLI

> Whenever `harnessgrid` / `harnessgrid_harnessgrid` MCP tools (`hgrid_plan`, `hgrid_status`, `hgrid_capabilities`, `hgrid_apply`, `hgrid_rollback`) are exposed in the current host, use MCP and do not launch `hgrid run` from the shell. Running shell `hgrid run` in a UI host both skips the interactive card and bypasses the `plan_confirmation_required` gate. Use hgrid_chat_plan for text confirmation.

1. **MCP Tools (`hgrid mcp` / `harnessgrid_harnessgrid`)**:
   - **Interactive confirmation**:
     - For explicit @HarnessGrid tasks open hgrid_plan immediately and wait only if approval is missing. In remembered text mode use hgrid_chat_plan create instead. A visibility complaint switches to chat via action=mode with mode=chat, followed by show on the same pending plan. Show alone preserves the interaction mode. Restore cards only on explicit request via action=mode with mode=plugin. Neither switch confirms execution. Only explicit execution with defaults now allows execute_defaults=true with a stable request_id and playbook, without overrides.
     - Never use hgrid_start_council for explicit @HarnessGrid tasks, even when the legacy tool is enabled.
     - The card shows the main model and ordered subscription backups for each seat. The user can adjust them for this run. Confirmation locks those routes. Newly confirmed active cards poll with gentle backoff (with Pause/Refresh controls); replayed history cards refresh on demand.
   - **Global settings & side-pane monitor (UI hosts with control-plane entrypoints)**:
     - When the user asks to open HarnessGrid global settings, manage channel/model routing, or view the live monitor side pane, call `hgrid_ui_open_console` or `hgrid_ui_open_monitor` directly when exposed.
   - For text use create or show, then edit, cancel or confirm with the latest preview_id. Explicit requests to run with defaults (including 按默认方案安排模型执行) use hgrid_plan(execute_defaults=true, playbook=..., request_id=...) immediately, even in chat, once per authorization without overrides. For a pending plan, confirm the agreed roster once. Prepare proposed edits before asking. If the user confirms a concrete lineup or specifies changes and orders execution together, apply those exact edits and confirm the returned preview_id without another prompt only when task, scope, other seats, ordered backups and costs remain as agreed. Never reuse a stale ID. Stop for unexpected changes, new approval requirements or ambiguity. In a pending execution request, explicit confirmation of the proposed models completes approval. A draft, question or edit alone never launches a task.
   - For **A/B/C -> D Council Mode**:
     - For previews use `hgrid_plan(playbook="council_decision", goal=..., workspace_path=...)`. Prefer different model families. Check actual assignments before claiming diversity. A and B, plus optional C, review independently. Only valid reports reach D, with at least two required. Mention missing perspectives and disagreements.
     - User-specified models/harnesses: inspect `route_id`s via `hgrid_capabilities` / `hgrid doctor --json`, then pass `pinned_routes={"analyst_a": "...", "analyst_b": "...", "analyst_c": "...", "decision": "..."}`.
   - Follow the run with data-only `hgrid_status(task_id=...)`. Do not reopen the plan card.
   - Never use `schedule` / timer loops to repeatedly poll `hgrid_status` while a task is `running`. Interactive UI cards poll locally at 0 tokens and automatically notify chat once finished; in non-card flows where synchronous follow-through is required, call `hgrid_wait(task_id=...)` once instead of polling `hgrid_status`.
   - To chain a council decision into implementation: pass the approved `decision.md` content as `design_context` into a subsequent `code_strict` or `app_builder` plan/run!
2. **CLI Fallback (ONLY for terminal environments without HarnessGrid MCP mounted)**:
   ```bash
   hgrid plan "<decision topic>" --workspace . --mode council --json
   hgrid chat show PLAN_ID
   # Optional edit. Verify the resulting lineup. Ask only if approval is missing or the result differs.
   hgrid chat edit PLAN_ID --preview-id PREVIEW_ID --pins '{"analyst_a":"ROUTE_ID"}'
   # Only after explicit approval. Use cancel instead if declined.
   hgrid chat confirm PLAN_ID --preview-id LATEST_PREVIEW_ID
   hgrid status <task_id> --json
   ```
