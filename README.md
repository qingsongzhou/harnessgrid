# HarnessGrid (`hgrid`)

**The quota-aware orchestration grid & autonomous workflow engine across AI coding harnesses.**

> *Orca / T3 Code / Cursor / Antigravity are your interactive cockpits; **HarnessGrid** is the smart quota grid and contract-gated autopilot underneath — turning multiple AI subscriptions and APIs into a resilient, self-healing creation studio.*

---

## Why HarnessGrid?

- **Zero Hardcoded Model Lists (Autonomous Capability Routing)**: Auto-discovers installed local harnesses (`codex`, `antigravity`/`agy`, `claude-code`, `dsh`, `grok`, `opencode`), profiles models by capability tags (`reasoning`, `frontend_ui`, `backend_code`, `verification`), and enforces **cross-family verification** so no model rubber-stamps its own code.
- **Seamless Quota Failover vs. Fail-Closed Quality Gates**: Rate limits (`429` / exhausted 5h windows / expired plans) automatically fail over across subscriptions or park in `waiting_quota` until reset; failing unit tests **never** hide behind model-switching — they trigger bounded auto-repair loops.
- **Fail-Closed Atomic Budget Ledger**: SQLite WAL (`BEGIN IMMEDIATE`) budget reservations shared by billing domain; corrupted or unwritable state stores fail closed rather than resetting spend to zero.
- **Dual-Mode Time-Machine Workspaces**: `GitWorktreeDriver` (named `hgrid/<task_id>` branches visible in Orca/Cursor, plus silent Git snapshots for non-technical app builders) and `FolderSandboxDriver` (isolated directory copies for research & ops tasks) — both with one-click `apply` and exact SHA-256 `rollback`.
- **Host-Agnostic Skill + MCP + Local Daemon API**: Run `hgrid connect` once to invoke HarnessGrid natively inside Antigravity, Cursor, Orca, Codex, Claude Code, or DeepSeek Harness — backed by an authenticated local HTTP + SSE daemon ready for future Studio GUIs.

---

## 60-Second Zero-API-Key Demo

Requires Python `>=3.11` and `git` — **zero third-party runtime dependencies, zero API keys required**:

```bash
git clone <private-repo-url> harnessgrid
cd harnessgrid
PYTHONPATH=src python3 -m harnessgrid demo
```

Watch HarnessGrid simulate a primary `429 RESOURCE_EXHAUSTED` quota wall → instant failover to a secondary model family → buggy first patch caught by `unittest` → automatic self-repair passing tests → cross-family verification → SHA-256 signed `deliverables.json` & `proof.md`.

---

## Daily Usage

```bash
# 1. Inspect discovered local harnesses & active routes
PYTHONPATH=src python3 -m harnessgrid doctor --json

# 2. Inject unified SKILL.md + print MCP config for Antigravity / Cursor / Orca / Codex / Claude
PYTHONPATH=src python3 -m harnessgrid connect --dry-run
PYTHONPATH=src python3 -m harnessgrid connect

# 3. Start local authenticated HTTP + SSE daemon (for Studio GUI / external integrations)
PYTHONPATH=src python3 -m harnessgrid serve
```

See [README.zh-CN.md](README.zh-CN.md) for Chinese documentation and [SECURITY.md](SECURITY.md) for isolation boundaries.
