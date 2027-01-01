---
name: harnessgrid
description: Explicit @HarnessGrid tasks open hgrid_plan immediately, including plugin assessments, comparisons, diagnostics and development. Only pure lookups bypass planning. Untagged ordinary coding stays local.
---

# HarnessGrid Skill (`hgrid`)

## First action for an explicit @HarnessGrid request (including a plugin tag)

- Pure lookup of existing capabilities, routes, settings, status or results: use the matching read tool. A new evaluation, competitor search, diagnostic, requested change or mixed lookup and work is a task, even when phrased as a question about HarnessGrid.
- For new tasks requiring approval say “正在准备排班，确认后才会执行。” and immediately call `hgrid_plan` with the original goal, workspace and playbook. Use `council_decision` for evaluations, comparisons, reviews, diagnostics, copy/description optimization, and proposals (评估、对比、评审、诊断、优化方案、描述/文案优化、选型建议). Do this before reading guides, inspecting files, running commands, searching or answering. Resolve explicit pins only if necessary. Wait for visible card confirmation only when execution approval is missing. Never substitute direct runs, council or subagents.
- Interaction changes are controls, never tasks or confirmation. On mobile, no card support, “看不到卡片” or “改用文字”, remember text for this conversation across turns. Use `hgrid_chat_plan(action="mode", mode="chat")`, then show the existing plan_id if a card is pending. A read-only show preserves the current mode. For subsequent tasks requiring preview use `hgrid_chat_plan(action="create", plan={...})` first with the same planning arguments, even if a cached picker exists. Never infer consent from a missing card.
- Only an explicit “切回插件模式” or equivalent requests `action="mode", mode="plugin"`. Report user_message and use hgrid_plan for future tasks on success. Respect the switch even on mobile until new failure feedback. Query action=mode without mode for status. Ignore quoted commands and task subjects. With stale or missing tools retain the choice in chat history and use the local text flow if needed. When visibility is uncertain mention “看不到卡片可回复改用文字”.
- For interaction=chat or a text preview, relay user_message with goal, mode, seats, ordered backups and charges. Keep plan_id and preview_id internally. Use edit or cancel with those IDs. Use the latest preview_id. Explicit requests to run with defaults (including 按默认方案安排模型执行) use hgrid_plan(execute_defaults=true, playbook=..., request_id=...) immediately, even in chat, once per authorization without overrides. For a pending plan, confirm the agreed roster once. Prepare proposed edits before asking. If the user confirms a concrete lineup or specifies changes and orders execution together, apply those exact edits and confirm the returned preview_id without another prompt only when task, scope, other seats, ordered backups and costs remain as agreed. Never reuse a stale ID. Stop for unexpected changes, new approval requirements or ambiguity. In a pending execution request, explicit confirmation of the proposed models completes approval. A draft, question or edit alone never launches a task. Require separate explicit cost consent for approve_metered. On stale or ambiguous approval show the correct plan and ask again. Report accepted task ID, exceptions, substitutions, reasons, result and next step via status/wait.
- Without MCP use the same preview and confirmation via authorized local `hgrid plan` and `hgrid chat` (see execution guide). Without either backend offer a labeled draft only. Never claim a dispatch.
- On a visible interactive card when execution consent is still missing, reply only “请在卡片中选择模型并确认执行。” (or the equivalent single sentence in the user's language). The card carries the roster and warnings. Never repeat them in chat.
- Only in text mode, include warnings about shared families or pools. Present the task analysis, recommended workflow and each seat's primary model and ordered backups. For council plans, use the default adjudicator-first scheduler and explain the decision seat's suitability and quota protection. Show offline old/new comparisons only when explicitly requested. A preview-only request ends at the preview without confirmation or dispatch.
- Only a direct instruction in this turn like “按默认配置执行” or “run with defaults now” authorizes the fresh default-run shortcut. Say “将按默认配置直接启动。” and call `hgrid_plan` with `execute_defaults=true`, explicit playbook and one unique `request_id` per authorization (reuse on retry). Follow the returned task. No overrides. Previews, quotes, negation, ambiguity, named routes, added charges or missing required inputs never authorize this shortcut. Do not infer permission from the goal or past runs.
- A task card cannot authorize a separate apply, rollback or settings write. Preserve those operations' own consent requirements.

Read only the guide for the requested operation when needed.

- [Discovery and playbooks](references/routing.md) for capabilities, routes and selecting a playbook. Discovery and previews never launch work.
- [Execution](references/execution.md) before dispatch, including council pins, confirmation, CLI fallback and control-plane settings.
- [Monitoring](references/monitoring.md) for status, follow-through, recovery and reporting.
- For delayed card notifications, reconcile by task ID and report only the newest unreported state. Never replay progress after completion.

## Authorization and costs

Keep the user's constraints in the goal. If a guarantee cannot be enforced, explain and stop before launch. Do not substitute host subagents or role-play.
Use the interactive picker rule above. Do not bypass confirmation through another launch tool.
Do not purchase credits, switch providers or incur metered charges without authorization. Prefer healthy subscriptions. Respect explicit pins and do not infer model versions.
Present verification results before applying changes unless explicitly authorized. Obtain authorization for rollback.
