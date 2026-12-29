# Chat during interactive runs

For a long decision, use the concise deliverable and outcome from status. Request `hgrid_status(task_id=..., include_report=true)` only when the full text is needed. Preserve warnings, deferred decisions and rejected outcomes.

If the user has lost the task ID, call hgrid_status without an ID for recent runs. Verify the target before fetching its details. The user can also run `hgrid status`, then `hgrid status TASK_ID --follow`. Use hgrid_capabilities for current subscription_usage. Report the source and freshness. Keep missing amounts unknown and avoid adding overlapping limits.

Coalesce queued notifications per task against current status before replying. Skip duplicate updates and superseded starts or stages. Preserve previously unreported failovers and their reasons in the latest report, even after completion. Never restart a task from a notification.

- Put only the task, seat responsibilities and constraints in goal. Keep preview and confirmation instructions outside goal.
- In an interactive UI host the card shows the Collaboration Roster. Before confirmation, reply with a single fixed sentence in the user's language (Chinese: `请在卡片中选择模型并确认执行。` / English: `Choose the models in the card and confirm to start.` / equivalent single sentence for other languages). Do NOT add a second sentence, repeat the roster/backups, or start answering the task. Text-only hosts still show a compact roster before confirmation.
- Card confirmation can launch outside chat. Check `hgrid_status` with the task ID or original `pln_` ID before reporting status. Never infer non-execution from silence or relaunch on lookup failure.
- Never use `schedule` / timer loops to repeatedly poll `hgrid_status` while a task is `running`. Interactive UI cards poll locally at 0 tokens and automatically notify chat once finished; in non-card flows where synchronous follow-through is required, call `hgrid_wait(task_id=...)` once instead of polling `hgrid_status`.
- While running, reply once in the user's language, e.g. `你选择的 X 和 Y 正在执行任务。` / `Your selected models (X and Y) are running the task.` Use the confirmed active analyst models from `execution_plan_announced`, excluding skipped seats, backups and the later synthesizer. For other workflows use the active models. When the card later delivers an intermediate stage-progress or backup-failover update, acknowledge that update directly in one concise sentence without calling `hgrid_status` unless a blocker needs inspection. Do not output tables, IDs or technical detail while running.
- Follow through completion or pause without adding a separate checking preamble if a launch acknowledgement was already sent. Give the decision directly.
- On completion, include a concise execution recap sourced from `execution_summary` / `council_progress` / `timings`:
  - **Final workflow** (`workflow_label_zh` / `workflow_label_en`) and total elapsed time.
  - **Changes from preset** (`changes_from_preset`): workflow switches, added or removed stages, pre-launch model overrides, and runtime failovers. Report an empty diff only when `preset_available` is true.
  - **Per-stage model & duration**: for each stage list final model (primary vs backup #N, requested vs observed), subscription/channel label, and stage duration (`duration_ms`). Never infer missing evidence.
- On failure or pause (`failed`, `waiting_quota`), state the affected stage, reason (`blocker.code` / `blocker.user_message`), and concrete next steps from `blocker.suggested_actions` or `blocker.suggested_actions_en`.
- **ID disclosure by lifecycle**: For actionable or abnormal states (`ready_to_apply`, `waiting_quota`, `failed`), `ui/message` fallback lookups, or when the user asks, append the verified `task_id` (or label `plan_id: pln_...` if only a plan ID is known) at the end. For plain read-only `completed` runs, deliver the clean conclusion directly without cluttering the reply with IDs unless requested.
