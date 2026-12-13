# AGENTS.md — Contributor & Agent Handoff Guide

Welcome to **HarnessGrid (`hgrid`)**. Follow these invariants when implementing or extending any module:

## Explicit HarnessGrid workflow requests

For interactive workflows, always use `hgrid_plan` and wait for card confirmation. Cardless direct council execution (`hgrid_start_council`) is opt-in via `HGRID_ALLOW_DIRECT_COUNCIL=1` and only applies when explicitly enabled and every active reviewer and synthesizer is unambiguously specified on subscription routes (with a stable request ID per user authorization and no automatic backups). Preview requests, ambiguous versions, extra charges and changes to the requested roster always require the card. Keep constraints in the goal. If they cannot be met, explain and stop. Never substitute chat role-play or host subagents. This applies to workflow requests only, not development or diagnostics.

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
