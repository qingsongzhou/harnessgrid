---
name: harnessgrid
description: Explicit @HarnessGrid tasks open hgrid_plan immediately, including plugin assessments, comparisons, diagnostics and development. Only pure lookups bypass planning. Untagged ordinary coding stays local.
---

# HarnessGrid Skill (`hgrid`)

## First action for an explicit @HarnessGrid request (including a plugin tag)

- Pure lookup of existing capabilities, routes, settings, status or results: use the matching read tool. A new evaluation, competitor search, diagnostic, requested change or mixed lookup and work is a task, even when phrased as a question about HarnessGrid.
- For tasks say “正在打开模型选择框，确认后才会执行。” and immediately call `hgrid_plan` with the original goal, workspace and playbook. Use `council_decision` for evaluations, comparisons, reviews, diagnostics, copy/description optimization, and proposals (评估、对比、评审、诊断、优化方案、描述/文案优化、选型建议). Do this before reading guides, inspecting files, running commands, searching or answering. Resolve explicit pins only if necessary. Wait for the card. Never substitute local work, shell dispatch, direct council or subagents. If unavailable, explain and stop.
- Only a direct instruction in this turn like “按默认配置执行” or “run with defaults now” authorizes immediate execution. Say “将按默认配置直接启动。” and call `hgrid_plan` with `execute_defaults=true`, explicit playbook and one unique `request_id` per authorization (reuse on retry). Follow the returned task. No overrides. Previews, quotes, negation, ambiguity, named routes, added charges or missing required inputs never authorize this shortcut. Do not infer permission from the goal or past runs.
- A task card cannot authorize a separate apply, rollback or settings write. Preserve those operations' own consent requirements.

Read only the guide for the requested operation when needed.

- [Discovery and playbooks](references/routing.md) for capabilities, routes and selecting a playbook. Discovery and previews never launch work.
- [Execution](references/execution.md) before dispatch, including council pins, confirmation, CLI fallback and control-plane settings.
- [Monitoring](references/monitoring.md) for status, follow-through, recovery and reporting.

## Authorization and costs

Keep the user's constraints in the goal. If a guarantee cannot be enforced, explain and stop before launch. Do not substitute host subagents or role-play.
Use the interactive picker rule above. Do not bypass confirmation through another launch tool.
Do not purchase credits, switch providers or incur metered charges without authorization. Prefer healthy subscriptions. Respect explicit pins and do not infer model versions.
Present verification results before applying changes unless explicitly authorized. Obtain authorization for rollback.
