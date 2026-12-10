# HarnessGrid (`hgrid`)

**An autonomous multi-AI orchestration grid, quota router, and time-machine workflow engine.**

[中文文档 (README.zh-CN.md)](README.zh-CN.md) · [Security Model (SECURITY.md)](SECURITY.md)

---

## What Is HarnessGrid? (In Plain Language)

If you use AI to write code, design products, or analyze complex decisions, you have probably run into four everyday frustrations:

1. **Hitting a usage wall mid-task** — Your favorite AI subscription runs out of quota halfway through a job, forcing you to copy-paste context into another tool and start over.
2. **Single-model blind spots** — Asking one AI to both write the solution *and* judge whether it is good is like letting a student grade their own exam.
3. **Fear of breaking your real files** — Letting an AI edit your project directly can leave half-finished changes scattered across your folder.
4. **Black-box execution** — You want to know *which* AI is doing *which* part of the job, especially when multiple models are analyzing in parallel.

**HarnessGrid turns the AI CLIs and APIs already on your machine into one coordinated, self-healing studio.**

Think of it as three simple ideas working together:

- **A Smart Power Grid for AI Quotas**: Instead of locking a task to one model, HarnessGrid pools your local AI subscriptions and metered APIs. When one hits a rate limit (`429`) or quota window, it automatically switches to a healthy backup — or safely pauses until your quota resets and resumes right where it left off.
- **A Multi-Expert Council with Transparent Roster**: For important architecture or product decisions, HarnessGrid dispatches **3 independent AI families in parallel** (blind to each other's answers) and then hands all three reports to a **synthesizer** to weigh trade-offs and produce one unified decision. Before running, it broadcasts the exact **Collaboration Roster** so you always know who is analyzing in parallel and who is making the final synthesis.
- **A Time-Machine Sandbox**: Every code or document modification happens inside an isolated sandbox with cryptographic verification. You preview the verified result first, apply it in one command, and can roll back to the exact byte-for-byte pre-task state at any time.

---

## How It Works

```text
Your Goal / Prompt
       │
       ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 1. Autonomous Router (SmartSelector)                                    │
│    • Auto-discovers installed local AI harnesses & models               │
│    • Scores routes by capability, strategy, cost, cooldown & history    │
│    • Broadcasts upfront Collaboration Roster (parallel vs synthesis)    │
└─────────────────────────────────────────────────────────────────────────┘
       │
       ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 2. Playbook Execution Engine (WorkflowEngine)                           │
│    • Parallel Blind Council (A/B/C -> D)  OR  Design -> Build -> Verify │
│    • 3-Bucket Failure Isolation:                                        │
│        - Quota / 429      ──► Auto-Failover or Checkpoint Wait          │
│        - Test / Build Err ──► Bounded Self-Repair (never masked)        │
│        - Safety Violation ──► Fail-Closed Immediate Halt                │
└─────────────────────────────────────────────────────────────────────────┘
       │
       ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 3. Time-Machine Workspace & Signed Proof                                │
│    • read_only_ref (zero-copy) | GitWorktreeDriver | FolderSandboxDriver│
│    • Outputs SHA-256 signed deliverables.json, proof.md & council/*.md  │
│    • One-command `hgrid apply` & exact `hgrid rollback`                 │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Built-in Workflows (Playbooks)

| Playbook | Workflow Pattern | Workspace Mode | Best For |
| :--- | :--- | :--- | :--- |
| **`council_decision`** | Parallel blind `analyst_a` + `analyst_b` + `analyst_c` → Synthesizer `decision` | `read_only_ref` (zero-copy) | Product design, architecture trade-offs, technical RFCs, strategic decisions |
| **`code_strict`** | Design → Isolated Build ⇄ Bounded Auto-Repair → Cross-Family Verification | `git_worktree` (`hgrid/<task_id>`) | Production repos, feature iterations, bug fixes with test gates |
| **`app_builder`** | Spec → Build ⇄ Smoke Repair → Verification | `git_worktree` (auto-init if no `.git`) | New prototypes and greenfield apps from an empty folder |
| **`research_ops`** | Outline → Draft → Independent Fact-Check | `folder_sandbox` | Non-code folders, research reports, operational docs |

---

## Architecture & Engineering Highlights

For engineers evaluating HarnessGrid's design, the core runtime is built in **zero-dependency Python `>=3.11`** (standard library only) around strict operational invariants:

- **Capability-Driven 4-Signal Routing (`SmartSelector`)**:
  - Dynamically probes installed local CLI harnesses and profiles models via declarative capability rules (`reasoning`, `architecture`, `frontend_ui`, `backend_code`, `verification`) — unseen future models automatically enter the pool with zero code changes.
  - Ranks routes using four orthogonal signals: capability/tier fit, routing strategy (`quota_saver` / `balanced` / `quality_first` / `speed_first`), live cooldown & local scoreboard telemetry, and **cross-family verification enforcement** (the verifier must belong to a different model family from the implementer whenever available).
  - Enforces **Subscription-First, Metered-API-Last** (`prefer_subscription_over_metered = true` by default): healthy flat-rate subscription plans are strictly prioritized ahead of pay-per-token APIs, so paid APIs only step in as resilient backup when subscriptions hit limits or when explicitly pinned.
  - Supports explicit per-stage pinning (`--pin stage=route_id`) whenever you want deterministic control.
- **Strict 3-Bucket Failure Classifier**:
  - `FAILOVER_ROUTE`: HTTP `429`, quota window exhaustion, expired plans, or transient network drops trigger per-account/per-route cooldowns and seamless failover (or `waiting_quota` checkpoint persistence until the earliest reset timestamp).
  - `REPAIR_STAGE`: Failing unit tests, linter errors, or build failures **never** hide behind model switching; they feed deterministic diagnostics back into a bounded repair loop.
  - `FAIL_CLOSED`: Path traversal, unauthorized `git commit`, secret literal leaks, or corrupted state stores immediately halt execution without touching the source workspace.
- **Parallel Fan-Out / Fan-In with Quorum Degradation**:
  - Enforces a single-writer safety invariant (parallel groups are strictly `read_only`) and automatically diversifies model families across unpinned analysts.
  - Streams live human-readable events (starting with `execution_plan_announced`), persists every succeeded analyst report before evaluating failures, logs sanitized `stderr` to `stage_errors.log`, and gracefully degrades to synthesis when `>= 2` independent analysts succeed (`council_quorum_degraded`), transparently noting any absent seat.
- **Fail-Closed Atomic Budget Ledger**:
  - Backed by SQLite WAL (`BEGIN IMMEDIATE`) transactions sharing daily spend caps per billing domain. Concurrent reservations cannot overspend; an unreadable or corrupted ledger fails closed instead of resetting spend to zero.
- **Secret URI Boundary**:
  - Plaintext API keys are rejected in config files and blocked from logs/artifacts by a runtime secret scrubber. Credentials are resolved lazily at invocation time via `op://` (1Password), `env://`, `file://`, or `cmd://`.
- **Protocol-First Integration & Visual MCP App Console (SEP-1865)**:
  - Ships with a CLI (`hgrid`), a zero-dependency JSON-RPC 2.0 `stdio` MCP server (`hgrid mcp`) with built-in **SEP-1865 MCP App interactive UI** (`ui://harnessgrid/app.html`, zero Node.js dependency), an authenticated local HTTP + SSE daemon (`hgrid serve`, Bearer token + Origin CSRF protection), and `hgrid connect --target all` for one-command skill & plugin installation.
  - **Pre-run Plan Card (`hgrid_plan`)**: Before launching a task in UI-capable MCP hosts, renders an interactive topology card (2-seat `A+B → D` or 3-seat `A+B+C → D` parallel council, or 3-step `Design → Build → Verify` pipeline) where you can click any seat to switch **Channel (Subscription / Metered) → Model** for this run only (without mutating global config) and click **`▶ Run`** with **zero LLM tokens** via a detached OS background worker (`hgrid worker`).
  - **Surgical TOML Patcher (`ControlService`)**: Global console edits (`default rosters`, `2-seat vs 3-seat council`, `channel toggles`, `family priority`) are applied in-place with `flock` + `etag` optimistic concurrency, whitelist-only keys, `tomllib` AST verification, `0600` rolling backups, and atomic `os.replace` — preserving all user comments and never exposing `secret_uri` values.

---

## 60-Second Zero-API-Key Demo

Requires only Python `>=3.11` and `git` — **no API keys and no third-party packages required**:

```bash
git clone <repo-url> harnessgrid
cd harnessgrid
PYTHONPATH=src python3 -m harnessgrid demo
```

The demo executes a real end-to-end simulation: primary `429 RESOURCE_EXHAUSTED` quota wall → instant failover to a secondary model family → buggy first patch caught by `unittest` → automatic self-repair passing tests → cross-family verification → SHA-256 signed `deliverables.json` & `proof.md`.

---

## Quick Start & CLI Reference

### 1. Install Locally

```bash
pip install -e .
hgrid --version
```

### 2. Discover Harnesses & Verify Connectivity

```bash
hgrid doctor --json          # Inspect discovered local CLIs, routes, and state DB
hgrid doctor --smoke         # Optional: run a lightweight live prompt check per active harness
hgrid playbooks              # List built-in playbooks
hgrid routes --role architect
hgrid routes --role verifier --exclude-family gemini
```

### 3. Run a Multi-Model Council Decision (with Live Roster Broadcast)

```bash
hgrid run --playbook council_decision --workspace . \
  "Should we use SQLite WAL or PostgreSQL for our local-first sync engine?"
```

Live terminal output immediately broadcasts the collaboration plan:

```text
[execution_plan_announced] 【HarnessGrid 协作排班｜council_decision（Multi-Model Council & Synthesis (A/B/C -> D)）】
- 并行独立决策（analysts，互不干扰）：analyst_a=gemini-4-carbon (...) | analyst_b=gpt-6.2-astra (...) | analyst_c=claude-opus-5-5 (...)
- 综合决策（汇总 analysts）（decision）：gemini-4-carbon (...)
...
Task tsk_xxxxxxxxxx -> ready_to_apply
```

### 4. Pin Specific Models, Inspect, Apply, or Roll Back

```bash
# Pin specific stages when you want explicit model assignment
hgrid run --playbook code_strict --workspace /path/to/repo \
  --pin design=<route_id> --pin implement=<route_id> --pin verify=<route_id> \
  --check pytest \
  "Implement rate-limit retry with exponential backoff"

hgrid status <task_id>       # View full event trail & diagnostics
hgrid apply <task_id>        # Promote verified sandbox changes to workspace
hgrid rollback <task_id>     # Time-machine revert to exact pre-task snapshot
hgrid resume                 # Resume any paused waiting_quota tasks
```

### 5. Connect as Visual MCP App Plugin, MCP Server, or Local Daemon

```bash
hgrid connect --target all --dry-run   # Preview unified SKILL.md & visual MCP App plugin installation
hgrid connect --target all             # Install unified SKILL.md + visual MCP App plugin locally
hgrid connect --target antigravity-plugin  # Install only the visual MCP App plugin
hgrid mcp                              # Start JSON-RPC 2.0 stdio MCP server (auto-detects SEP-1865 UI hosts)
hgrid serve                            # Start authenticated local HTTP + SSE daemon
```

When connected to a SEP-1865 MCP App host:
- Calling `hgrid_plan` renders an inline **Pre-run Plan Card** with topology view (`A/B/C → D` or `2-seat A+B → D` toggle, `Design → Build → Verify`), color-coded **Channel → Model** pills, per-seat subscription backup ordering, and zero-token **Confirm roster and run**.
- In Antigravity, the global sidebar console lets you edit default rosters, toggle channels, inspect metered budgets, run subscription-only smoke tests, and review redacted `config.toml` safely.

#### Codex desktop plan card

Build and register the local marketplace with Python 3.11 or newer:

```bash
python3 scripts/build_codex_plugin.py "$HOME/.local/share/harnessgrid/codex-marketplace"
codex plugin marketplace add "$HOME/.local/share/harnessgrid/codex-marketplace"
```

In Codex desktop, open **Plugins → HarnessGrid Local → HarnessGrid** and select **Install**.
If the source is missing, restart the desktop app to reload the catalog. Open a new local chat after installing.
The plugin bundles the Skill, server, playbooks, and card. The bundle uses the Python interpreter that built it.
If you previously registered the standalone HarnessGrid MCP server, confirm the plugin is installed before removing
the duplicate with `codex mcp remove harnessgrid`. To undo the plugin installation, uninstall
`harnessgrid@harnessgrid-local` and remove the `harnessgrid-local` marketplace.

##### Standalone MCP setup

Install or update `hgrid` from the current source, then register the local MCP server and install the skill.
If `harnessgrid` is already registered, use `codex mcp get harnessgrid` to check that it points to the updated executable.

```bash
hgrid connect --target skills
codex mcp add harnessgrid --env HGRID_MCP_UI=always -- "$(command -v hgrid)" mcp
codex mcp list
```

##### Use the plan card

In a local Codex desktop chat with MCP Apps available, ask HarnessGrid to call `hgrid_plan` and wait for
you to click Run. Select a seat to change its channel and model for this run, then click Run to follow progress in the card.
The plugin sets the same `HGRID_MCP_UI=always` option as the standalone setup, so the card and callbacks are available
even when Codex does not forward its MCP Apps capability to local servers.
If your Codex version lists `enable_mcp_apps` as an experimental feature in `codex features list`, set it to
`true` under `[features]` in the Codex configuration and restart the desktop client. A text-only chat can
confirm or adjust the roster in conversation and follow a run with `hgrid_status`.

---

## License

Apache-2.0 — see [LICENSE](LICENSE) and [SECURITY.md](SECURITY.md).
