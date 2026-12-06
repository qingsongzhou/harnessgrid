---
name: harnessgrid
description: Invoke HarnessGrid (`hgrid`) to run quota-aware multi-harness workflows (design -> isolated implementation <-> auto-repair -> cross-family verification) with automatic 429 failover and reversible time-machine apply/rollback.
---

# HarnessGrid Skill (`hgrid`)

Use this skill whenever the user asks to run a multi-model coding workflow, cross-family code review, quota-failover execution, or sandboxed assistant task via **HarnessGrid** (`hgrid`).

## Preferred Invocation Order

1. **MCP Tools (Preferred when `harnessgrid` MCP server is connected)**:
   - Call `hgrid_capabilities` to inspect active harnesses and playbooks.
   - If you and the user already agreed on a design in this conversation, pass it directly via `design_context` to `hgrid_run` so HarnessGrid freezes it and skips redundant planning.
   - Present the returned `deliverables.json` headline, changed files, and `worktree_branch` cleanly to the user before calling `hgrid_apply`.
2. **CLI Fallback (for CLI-only harnesses without MCP)**:
   ```bash
   hgrid doctor --json
   hgrid run --playbook code_strict --workspace . "<goal>"
   hgrid status <task_id> --json
   hgrid apply <task_id>
   hgrid rollback <task_id>
   ```

## Safety Rules

- Never hardcode specific model IDs unless the user explicitly asks to pin a model; let HarnessGrid's autonomous `SmartSelector` choose across available families and fail over on `429`.
- Never auto-apply sandbox changes without presenting the verification summary (`verdict`, `files_changed`, `failovers`) to the user first unless explicitly authorized.
