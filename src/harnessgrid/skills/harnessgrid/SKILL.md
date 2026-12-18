---
name: harnessgrid
description: Use for explicit HarnessGrid (hgrid) requests to inspect routes, preview or run workflows, review a council decision, monitor, recover, apply or roll back a run. Ordinary coding and diagnostics do not authorize dispatch.
---

# HarnessGrid Skill (`hgrid`)

Read only the guide for the requested operation.

- [Discovery and playbooks](references/routing.md) for capabilities, routes and selecting a playbook. Discovery and previews never launch work.
- [Execution](references/execution.md) before dispatch, including council pins, confirmation, CLI fallback and control-plane settings.
- [Monitoring](references/monitoring.md) for status, follow-through, recovery and reporting.

## Authorization and costs

Keep the user's constraints in the goal. If a guarantee cannot be enforced, explain and stop before launch. Do not substitute host subagents or role-play.
In interactive hosts use MCP `hgrid_plan` and wait for card confirmation. Do not bypass the card via shell. The only direct council exception requires explicit opt-in (`HGRID_ALLOW_DIRECT_COUNCIL=1`), unambiguous subscription routes for every seat, one stable request ID and no backups. Previews, ambiguity, roster changes and added charges require confirmation.
Do not purchase credits, switch providers or incur metered charges without authorization. Prefer healthy subscriptions. Respect explicit pins and do not infer model versions.
Present verification results before applying changes unless explicitly authorized. Obtain authorization for rollback.
