# AGENTS.md — Contributor & Agent Handoff Guide

Welcome to **HarnessGrid (`hgrid`)**. Follow these invariants when implementing or extending any module:

## Explicit HarnessGrid workflow requests

Explicit @HarnessGrid (including a plugin tag) takes priority over ordinary development and diagnostics. Only pure lookups of existing information such as capabilities, configuration, task status and results go directly to read tools. For all new work including assessments of HarnessGrid itself, comparisons, research, diagnostics, code or mixed requests, immediately call hgrid_plan before investigation, shell, browsing or other work. Preserve constraints in the goal. Use council_decision for evaluations. Use the picker when visible. In mobile, remote or text-only conversations use hgrid_chat_plan create for the same planning step, or show the existing plan_id. Explicit requests to run with defaults (including 按默认方案安排模型执行) use hgrid_plan(execute_defaults=true, playbook=..., request_id=...) immediately, even in chat, once per authorization without overrides. For a pending plan, confirm the agreed roster once. Prepare proposed edits before asking. If the user confirms a concrete lineup or specifies changes and orders execution together, apply those exact edits and confirm the returned preview_id without another prompt only when task, scope, other seats, ordered backups and costs remain as agreed. Never reuse a stale ID. Stop for unexpected changes, new approval requirements or ambiguity. In a pending execution request, explicit confirmation of the proposed models completes approval. A draft, question or edit alone never launches a task. Otherwise present user_message and wait for confirmation of the latest preview_id. Obtain separate approval for metered routes. Never infer consent from quoted text or previous turns. Do not use hgrid_start_council, CLI or host subagents to bypass this rule. Without MCP use the authorized local hgrid plan and hgrid chat flow only. Without either backend provide a clearly labeled draft and explain that execution is unavailable. Existing task mutations require their own authorization. Untagged ordinary development and diagnostics remain local.

## Core Architectural Invariants

1. **Zero Mandatory Third-Party Runtime Dependencies**
   - Core modules under `src/harnessgrid/` target Python `>=3.11` using the standard library (`tomllib`, `sqlite3`, `http.server`, `subprocess`, `hashlib`, `pathlib`, `unittest`).
2. **Dynamic Capability Routing (Never Hardcode Model Lists)**
   - Playbooks declare required capabilities (`reasoning`, `frontend_ui`, `backend_code`, `verification`, etc.), never fixed model IDs.
   - `SmartSelector` dynamically ranks discovered routes by capability match, strategy (`balanced` / `quota_saver` / `quality_first` / `speed_first`), cross-family verification diversity, cooldown health, and local historical pass rate.
3. **Daemon API + Dual-Tone Events First**
   - Every task state transition emits both `user_message` (plain, non-technical assistant summary for Studio GUI / chat users) and `tech_detail` (sanitized engineering metadata).
   - Keep `cli.py`, `mcp_server.py`, and `server/app.py` aligned around the shared engine and `schemas/*.v1.schema.json`.
4. **Fail-Closed Ledger & Clean-Room Hygiene**
   - Every metered API attempt MUST call `StateDB.reserve_budget()` before invocation and `settle_budget()` / `release_budget()` after. Database errors MUST raise `StateStoreUnavailableError` (never reset spend to `0`).
   - Never commit personal hostnames, usernames, private IPs, or secret literals anywhere in source or tests.

## Verification Commands

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
