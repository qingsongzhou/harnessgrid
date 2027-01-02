# HarnessGrid

### One AI is an assistant. A team of AIs gets the job done.

You may already have **Codex, Antigravity, Claude, Grok Build, or DeepSeek Harness** installed—yet still spend half your time playing messenger between tabs, pasting the same context over and over, and manually comparing who gave the better answer.

**HarnessGrid turns the AI tools you already own into a small project team you direct.** No more shuttling prompts back and forth: ask 2–3 AIs to review big decisions independently and synthesize the trade-offs, pass multi-step work like a relay baton inside an isolated copy with a different model cross-checking the result, and let your **pre-approved backups** take over with saved progress when a primary model hits a limit or fails.

Use visual Roster Cards directly inside **Codex and Antigravity**, or run the full workflow in plain language in **DeepSeek Harness, Claude Code, mobile/remote chats, or any terminal**. By default, HarnessGrid shows you the roster before running a single prompt; when you explicitly authorize it, you can also launch straight from your saved subscription defaults.

[简体中文](README.zh-CN.md) · [What it does](#what-it-does) · [Get started in 3 minutes](#get-started-in-3-minutes) · [Step-by-step walkthrough](#step-by-step-walkthrough) · [Who it is for](#who-it-is-for) · [FAQ](#faq) · [Daily usage, recovery, and upgrades](#daily-usage-recovery-and-upgrades) · [Desktop setup](docs/hosts.md)

> 🚧 **Alpha status (0.2.2rc4)**: Features and native desktop host integrations are still under validation (see [release checks](docs/release.md)). Start with the zero-key offline preview below or try it on a non-critical project first.

## What it does

| Scenario | Without HarnessGrid | With a HarnessGrid team |
| --- | --- | --- |
| 🧑‍⚖️ **Council (Independent Reviews)**<br>Pressure-test an important call | Paste the same prompt into 3 windows and compare walls of text yourself | 2–3 AIs review **independently**, then a synthesis seat summarizes consensus, disagreements, and blind spots—explicitly flagging any missing seat instead of faking agreement |
| 🤝 **Relay (Staged Handoffs & Cross-Checks)**<br>Build multi-step work with oversight | One AI plans, edits your files directly, and grades its own homework | Work moves stage by stage (e.g., UI Design → Architecture → Implement → Verify) inside an **isolated copy** with automated checks and another model **cross-checking** the work; inspect the diff before applying, or roll back anytime |
| 🧩 **Custom Workflows**<br>Match your own steps and favorite models | Herd different AIs by hand every time with no reusable template | Add or reorder stages freely in parallel or sequential order, **pick any channel and model per stage**, and save the layout as a reusable template |
| 🔄 **Pre-Approved Backup Handoff**<br>Keep moving past limits or tool errors | Open another tab and re-explain the entire backstory from scratch | When a route hits a usage limit, becomes unavailable, or fails to launch, HarnessGrid hands saved stage outputs to your **pre-approved backups in order**—and pauses cleanly for you if every approved route is exhausted |

## Get started in 3 minutes

Follow this shortest path from a zero-risk preview to your first real run.

### Step 1: Download the source

Click **Code → Download ZIP** on GitHub and extract it. You need **Python 3.11–3.14** and **Git** on **macOS or Linux**.
If your default Python is older, the installer and card preview look for a compatible Python on PATH, in common Homebrew locations and in uv's default directory.

### Step 2: Try the offline preview first (zero keys, zero risk)

See how it works before installing anything—**no API keys, no quota spent, and zero changes to your projects**:

- 🎬 **Watch the 32-second demo**: [Watch the simulated review walkthrough](docs/harnessgrid.mp4)
- 🧪 **Click through the real Roster Card locally** (only needs Python 3.11–3.14; run from the extracted source folder):

```bash
PYTHONPATH=src python3 scripts/preview_card.py
```

Open the local URL printed in your terminal to try the simulated **Council** workflow. **Seat A** already has **Standby** then **Rescue** as ordered backups. Click **Confirm and start →** to watch a simulated rate-limit failover and a missing Seat C handled transparently. Press `Ctrl+C` to stop.

### Step 3: Install (choose whichever feels easier)

#### Option A: Paste one prompt and let your AI assistant install it (Recommended for newcomers)

Open the extracted source folder in Codex, Antigravity, or Claude Code and paste this exact message:

> Install HarnessGrid from this checkout. Read README.md and docs/hosts.md. Check Git and Python 3.11–3.14, run `python3 install.py` and run both offline demos. Ask which desktop app to connect if unclear. Check for existing integrations, show me the changes and wait for approval before configuring the plugin. Preserve existing settings. Do not read secrets, call live models or enable paid routes. Report the version, demo results, how to open the card in a new chat and how to uninstall.

#### Option B: One-command terminal setup

Open a terminal inside the folder containing `install.py` and **run one line**:

```bash
python3 install.py               # Offline CLI only (for Skill/text hosts, pair with `hgrid connect --target skills`)
python3 install.py codex         # CLI + local Codex plugin (requires Codex CLI)
python3 install.py antigravity   # CLI + local Antigravity plugin
```

Verify your install right away with an offline simulated review (no keys or quota used):

```bash
~/.local/bin/hgrid demo --council
```

> Note: Re-running `install.py` reuses the existing CLI and does not auto-upgrade it. For manual setup or host specifics, see the [Desktop setup guide](docs/hosts.md) ([Codex](docs/hosts.md#codex) · [Antigravity](docs/hosts.md#antigravity)).

### Step 4: Reload your desktop app and open a new chat

If you installed the Codex or Antigravity plugin, **restart or reload the app and start a fresh chat** so the plugin and MCP server load cleanly. Before your first live task, you can run `hgrid doctor --json` (see [First run](docs/hosts.md#first-run--首次运行)) to confirm your signed-in local CLIs are detected.

### Step 5: Send your first request

In a new chat, describe what you want like you would to a teammate:

- **Independent review for a big decision (Council)**:
  > `@HarnessGrid Evaluate whether this project is ready to open-source, and call out the biggest risks and fixes.`
- **Multi-step implementation with cross-checking (Relay)**:
  > `@HarnessGrid Add a 60-second verification code countdown and duplicate-submit guard to the login page with unit tests, using Relay.`
- **Hands-off launch with saved defaults**:
  > `@HarnessGrid Run with defaults now: summarize the key change risks in this repository.` *(When explicitly authorized, HarnessGrid launches immediately using eligible subscription defaults without waiting for manual confirmation.)*

## Step-by-step walkthrough

Here are two complete examples showing how to operate the **visual Roster Card**, how to **plan, adjust, and confirm in plain language**, and how to **read the final results**.

### Walkthrough A: Using the visual Roster Card (Codex & Antigravity plugins)

Suppose you ask `@HarnessGrid` to review whether your project is ready to open-source. In Codex or Antigravity with the plugin installed, a Roster Card opens first—**nothing runs, no quota is spent, and no files change until you click Confirm and start →.**

#### 1. Council card: pick reviewers, swap models, and order backups

![Council roster card in offline simulated mode showing 3 independent reviewers and 1 synthesis seat](docs/plan-en.png)

*Shown above: the real Roster Card running in offline simulated mode (`mock` routes, zero API keys, zero quota spent), matching `scripts/preview_card.py`.*

On the card, you can:
1. **Set reviewer count or save quota**: toggle **`2`** or **`3`** independent reviewers next to `+ 1 synthesis`, or click **`⚡ Light`** to switch to a lighter 2-reviewer preset.
2. **Edit any seat and set ordered backups**: click **`A · Independent Review`** (or B, C, or D) to switch its channel or model and arrange 1–4 ordered backups (Seat A above shows 2 backups starting with `Standby`). Click **`Undo`** anytime to revert edits.
3. **Check billing mode and start**: verify the footer reads **`✓ Subscriptions only · Ordered backups`** (selecting a metered route requires separate cost approval), then click **`Confirm and start →`**.

#### 2. Relay & Custom cards: stage-by-stage handoffs and reusable templates

For multi-step work such as adding a login verification countdown, click the **`Relay`** or **`Custom`** tab at the top:

![Relay roster card in offline simulated mode showing 4 sequential handoff stages and Save as custom](docs/relay-en.png)

*Also captured in offline simulated mode to demonstrate staged handoffs and template saving.*

You can build your exact pipeline in seconds:
1. **Review the handoff sequence**: stages run in order (`1 · UI Design` → `2 · Architecture` → `3 · Implement` → `4 · Verify`), and each stage automatically receives prior outputs.
2. **Customize steps and models**: click **`+ Stage`** to add a step, then click any stage card to choose its channel (Antigravity, Codex, Claude, Grok Build, DeepSeek Harness, etc.), exact model, and backup order.
3. **Save for reuse**: enter a name in the **`Name`** box and click **`Save as custom`** to reuse the same workflow later, then click **`Confirm and start →`**.

---

### Walkthrough B: Plain-language planning, editing, and confirmation (text hosts, terminal, mobile, or remote)

If you use **DeepSeek Harness, Claude Code, or a terminal**, or if you are on **mobile or a remote session** where visual cards cannot render, you can run the entire workflow in plain text:

1. **Describe the task and desired lineup** (or ask for a proposed roster first):
   > `Use HarnessGrid Relay to add a 60-second login verification countdown: use Antigravity gemini-4-carbon for architecture, Codex gpt-6.2-astra for implementation (with DeepSeek Harness profile-default as backup), and Antigravity gemini-4-neon for verification. Show me the text plan for approval before running.`
   >
   > *(Note: `dsh --profile headless` does not currently expose a `--model` flag, so DeepSeek Harness always uses your local DSH profile model, `profile-default`, rather than switching models per stage.)*

2. **If your desktop host opened a card that your phone cannot see**:
   - Reply **`switch to text`** (or `改用文字` in Chinese) to view that exact same pending plan in chat, including every seat, backup order, and billing type.
   - Once mobile, card unavailability, or a "can't see the card" message is detected, **subsequent plans in that conversation stay in text mode**. Say **`switch back to plugin mode`** later to restore cards when supported (the assistant explains if the client does not support them). Switching modes never launches a task.
   - *How preferences are remembered*: when the host provides a session ID, your text-mode preference persists across reconnects using only a hash of that ID and the mode. Without a session ID, the server remembers it until the connection ends and the assistant relies on chat context. Mobile sessions proxied through a desktop without a device signal may need `"switch to text"` once.

3. **Tweak and approve in chat**:
   - **Edits alone never launch**: say `"switch to council"`, `"change seat 2 backup"`, or `"cancel"`—the plan stays pending until you approve execution.
   - **Approve once**: confirming the proposed lineup once completes approval for a pending task (e.g., `"confirm and run"`).
   - **Edit and run in one message**: you can say `"swap B to <model> and run"`. HarnessGrid applies that exact change and starts without another prompt *only* when the task, scope, other seats, backup order, and cost tier stay as agreed. Unexpected changes, new approval requirements, or **metered API routes** always stop for explicit confirmation.
   - *Without a plugin*: when local HarnessGrid is accessible, your assistant uses `hgrid plan` and `hgrid chat` for the same preview-and-confirm flow. If neither the plugin nor local CLI is available, it can only discuss a draft and will not launch a task.

---

### Reading results: backup handoffs, missing seats, and applying changes

When a run finishes, you get a structured result card (or a structured chat summary in text mode). Here is the simulated open-source readiness result:

![Review conclusion card in offline simulated mode showing Backup 2 Rescue completing Seat A, Seat C flagged with No valid review, and Seat D synthesizing 2/3 valid reviews](docs/result-en.png)

*Captured in offline simulated mode ([watch the 32-second walkthrough video](docs/harnessgrid.mp4)). Here is what to look for:*

1. **Seat outcomes and backup trace**:
   - **`A · Review`** shows **`Valid review · Backup 2`** (`Rescue`), and the banner below explains that simulated `rate_limit_429` errors hit the primary route and first backup (`Standby`), so your approved second backup (`Rescue`) took over and completed the review.
   - The provenance lines at the bottom list the model and channel for every completed seat—explicitly noting whether each entry came from an adapter observation or the scheduler request.
2. **What a missing seat means (no fake quorum)**:
   - **`C · Review`** is highlighted in red as **`No valid review`**, with the banner **`Seat C returned no valid review (excluded from quorum)`** and progress clearly reading **`Completed 3 / 4 · 2/3 valid reviews received`**.
   - In this simulation, Seat C returned blank output. Instead of counting empty text or filler as agreement, HarnessGrid excludes it and calls out the missing UX perspective directly in the conclusion. If fewer than 2 valid reviews arrive, synthesis will not run.
3. **Inspect details or take the next step**:
   - Expand **`Reviews and technical details ▾`** to lazy-load each reviewer's full output on demand without flooding your chat context.
   - Click **`Revisit`** to refine the discussion, or **`Hand off to relay →`** to turn the decision straight into an implementation plan.
4. **Reviewing and applying Relay code changes**:
   - All file edits happen inside an **isolated copy** (a Git worktree or copied folder) and run your configured checks—your main branch and working directory stay untouched during execution.
   - Review the diff first, click **`✓ Apply Changes`** (or run `hgrid apply TASK_ID`) when satisfied, and use **`Rollback`** (or `hgrid rollback TASK_ID`) anytime to revert cleanly to the pre-task snapshot.

## Who it is for

- ✅ **Anyone already using 2+ AI tools or subscriptions** (Codex, Antigravity, Claude, Grok Build, DeepSeek Harness, etc.) who is tired of copying prompts between windows
- ✅ **Developers, builders, researchers, and writers** who want per-stage model control and reusable custom workflows
- ✅ **Power users who want interactive approval on high-stakes work and default launch on routine tasks**
- 💡 **Just curious?** Run the zero-key offline preview or watch the 32-second video—no multiple subscriptions needed

## FAQ

- **What consumes quota or costs money?**
  - **Zero spend**: the offline preview (`preview_card.py`), both offline demos (`hgrid demo` and `hgrid demo --council`), `hgrid doctor --json`, and `hgrid doctor --smoke` send zero prompts.
  - **Uses subscription quota**: live runs, authorized default-launch runs, and `hgrid doctor --live-smoke` (which sends real test prompts to subscription routes).
  - **Metered API routes**: off by default and always require **separate explicit cost approval** in the card or chat; approved metered connectivity probes can also incur charges. Budget reservations are estimates—check your provider's bill for exact spend.
- **Can I run routine tasks hands-off with defaults?**
  - Yes. When you explicitly instruct HarnessGrid to **"run with defaults now"**, it starts immediately using your saved eligible subscription roster—while still keeping workspace isolation and safety guardrails intact.
- **Do child CLIs skip permission prompts? Is a Git worktree an OS sandbox?**
  - **No.** A Git worktree or copied folder isolates **file edits** from your primary branch/directory, but is **not** a kernel, container, or VM sandbox; child processes still run with your host OS user permissions.
  - To avoid deadlocking on interactive prompts inside non-interactive stages: Antigravity (`agy`) appends `--dangerously-skip-permissions` during `sandbox_write` stages; DeepSeek Harness (`dsh`) currently passes `--approval-policy never` on **all** invocations (both read and write stages); Codex (`codex`) passes `--sandbox read-only` on read-only stages and `--sandbox workspace-write` on write stages.
  - **Never run write tasks on untrusted repositories or prompts directly on your host machine**—use a container or VM. See [SECURITY.md](SECURITY.md).
- **Where does my data go?**
  - HarnessGrid runs locally on your machine with **zero telemetry**. Your prompts, intermediate outputs, and relevant project files are sent only to the AI providers you select for that run.
- **Do I need to be a programmer to use it?**
  - No coding is required for Council reviews, research comparisons, or custom writing workflows in plain language. Initial setup needs Python and Git—use the copy-paste assistant installer above for the smoothest path.
- **Does HarnessGrid include free AI quota, or guarantee that multiple AIs are right?**
  - No—it coordinates your own AI accounts and tools. Independent multi-model reviews catch many single-model blind spots, but models can still share mistakes; always verify critical decisions and code changes yourself.

## Daily usage, recovery, and upgrades

### Global settings: default rosters, live model sync, and health probes

Open HarnessGrid from the plugin sidebar—or click **`⚙ Settings · Monitor`** on any Roster or Result card—to open the settings console. You can also run `hgrid console` from your terminal and open the tokenized local URL (press `Ctrl+C` to stop):

- **Default Rosters**: set your preferred channels, primary models, and backup order under separate **Council** and **Relay** tabs.
- **Pool & Budgets**: click **`Sync Models`** beside a channel to query live models from your local CLI and drop retired entries; click **`Smoke Test (Sub only)`** to probe subscription routes concurrently with clear skip or failure reasons.

### Check subscription usage, track runs, and resume paused tasks

Even after closing a card, you can inspect runs and quota windows from the terminal:

```bash
hgrid usage                  # Local data only; add --refresh to check stale windows
hgrid status                 # List recent tasks and their IDs
hgrid status TASK_ID --follow
```

Replace `TASK_ID` with a task or plan ID:
- A live follow prints the ID, stage transitions, and waiting heartbeats, stopping automatically on completion or pause. Pressing `Ctrl+C` stops watching while the background worker keeps running. If a host chat notification was not confirmed, inspect the card or CLI directly.
- After fixing a reported blocker or quota pause, run `hgrid resume TASK_ID` to **reuse completed stages** instead of starting over.
- **Shared quota pools**: shared subscription pools count once during selection, and exhausted pools are excluded. Among comparable routes, fresher high-headroom pools are preferred. Usage follows what each provider actually reports (exact token counts are shown only when available; unknown usage is never displayed as zero).

### Upgrading, checking installed copies, and clean removal

- **Verify CLI and plugin parity**: after any update, run `hgrid doctor --smoke` (add `--json` to inspect `plugin_runtimes`). This read-only check compares your installed CLI against the managed Antigravity plugin and local Codex marketplace cache. If it reports `different`, update the stale copy and reload your host app (see [docs/hosts.md](docs/hosts.md)).
- **Upgrading a `install.py` install**: finish active tasks, back up your config and prior source archive, remove host plugins, move `~/.local/share/harnessgrid/offline` (and `offline-market` if present) aside, then install from the new source and re-run both offline demos. Full upgrade and rollback steps are in [docs/hosts.md](docs/hosts.md#upgrade-and-restore--升级与恢复).
- **Clean removal**: remove host plugins and the one-command CLI following [docs/hosts.md](docs/hosts.md); pip-only users can run `python -m pip uninstall harnessgrid`. Local config, task logs, and backups stay on disk for your review.

## Costs and security

- **Local orchestration, zero plaintext secrets on disk**: credentials are referenced via environment variables or Secret URIs, resolved only in memory for child processes, and stripped from state files, event logs, and exported reports. The local daemon binds strictly to `127.0.0.1` with a `0600` Bearer token and `Origin` checks.
- **Fail-closed budget ledger**: every metered API attempt reserves budget before running and settles or releases it afterward. If the SQLite ledger is unreadable or corrupted, HarnessGrid fails closed and blocks metered calls instead of resetting spend to zero.
- **Data and permission boundaries**: selected providers receive your prompts, stage handoffs, and relevant files—review provider terms before running on sensitive repositories. Because worktrees and copied folders are not OS/VM sandboxes, check child CLI permission flags and security reporting instructions in [SECURITY.md](SECURITY.md).

## Advanced setup and internals

This section covers `venv`/`pip` and offline wheel installs, host/worker support tiers, internal playbooks, and recovery/timing details.

<details>
<summary>🔧 Advanced installation (venv / pip, offline wheel, and demo checklist)</summary>

- **Requirements**: Python 3.11–3.14 · Git · macOS or Linux · Zero mandatory third-party Python runtime dependencies (standard library only).

From the directory containing `pyproject.toml` (source `pip` installs may fetch build tools online; both `demo` commands run completely offline with simulated models in a temporary Git repo):

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
hgrid demo
hgrid demo --council
```

**Offline wheel install**: the GitHub source ZIP does not include a wheel. If you have a trusted wheel, place it next to `pyproject.toml` and replace `python -m pip install .` with:

```bash
python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc4-py3-none-any.whl
```

What to watch for in the offline demos:

| What you verify | Expected output |
| --- | --- |
| Pre-approved backup handoff after limits | Two simulated 429 responses trigger the next approved model with the completed design intact; look for `Failovers: 2` |
| Independent code review and rollback | A real unit test catches a faulty discount calculation; after repair, a separate simulated reviewer approves; look for `Verdict: PASS` and `Rollback verified: True` |
| Council quorum with a missing seat | One reviewer returns an empty reply, so only two enter synthesis; look for `2/3 valid reviews` |

You can also [replay the terminal demo](docs/demo.cast) with `asciinema play docs/demo.cast`.

</details>

### Connecting real AIs and honest scope matrix

Start on a trusted, disposable project. Sign in through your installed CLIs, then run read-only discovery commands (zero prompts sent):

```bash
hgrid --version
hgrid playbooks
hgrid doctor --json
hgrid routes --role verifier
```

| Layer | Currently supported | Interaction & honest boundaries |
| --- | --- | --- |
| **Visual Plugin Hosts** | Codex, Antigravity | Local plugins bundle MCP Apps Roster/Result cards and Skill support; see [release checks](docs/release.md) for current native desktop validation status |
| **Plain-Language / Skill / CLI Hosts** | DeepSeek Harness, Claude Code, and other Agent Skills or terminal hosts | No dedicated visual plugin built or verified yet; run full workflows in plain text via the universal Skill (`hgrid connect --target skills`), text MCP, or `hgrid run`, plus `hgrid console` in a browser for global settings |
| **Worker Channels (underlying CLIs)** | Codex, Antigravity, Claude Code, Grok Build, DeepSeek Harness (`dsh`), etc. | Dispatched as backend workers (subscriptions preferred; metered routes only when explicitly authorized). Note: `dsh` has no `--model` flag, uses local `profile-default`, and passes `--approval-policy never` |

> Detecting a CLI does not guarantee quota or entitlements. Model verification, permissions, and card support vary by channel and host version; cross-family review depends on your confirmed lineup. See [tested combinations](docs/release.md).

### Internal playbooks, timing, and recovery details

- **Built-in playbooks**:
  - `council_decision` (Council): runs 2 or 3 independent reviews and synthesizes once at least 2 valid reports pass validation, filtering empty replies and common preambles (factual accuracy still requires human verification). All seats run by default; setting `early_synthesis = true` under `[routing]` defers Seat C until A and B finish—if both pass validation and checksum checks with at least 40 trimmed characters each, synthesis proceeds without C and discloses its absence (keep the default when C has a unique assignment).
  - Relay templates: `code_strict` (requires a clean Git repo and explicit `--check` / `check_command`), `app_builder` (may initialize Git in the target folder), and `research_ops` (copies the directory for drafting and fact-checking).
- **CLI lifecycle and probe commands**:
  - Manage runs with `hgrid status TASK_ID`, `hgrid apply TASK_ID`, `hgrid rollback TASK_ID`, and `hgrid resume TASK_ID`. See [examples/harnessgrid.example.toml](examples/harnessgrid.example.toml) for configuration options.
  - `hgrid doctor --smoke` checks executables and adapters offline; only `hgrid doctor --live-smoke` sends live test prompts to subscription routes and consumes quota. Both skip metered routes.
- **Timing, polling, and interrupted-run recovery**:
  - Task status reports `timings` in milliseconds: `stages_ms` spans elapsed time including waits (parallel stages can overlap; missing boundaries are `null`), `stage_execution_ms` sums attempt durations per stage without inter-attempt gaps, and total time counts parallel work once while including quota waits.
  - A failed task's original open card checks for resumption every 30 seconds. Keep the initiating card open for chat progress notices (delivery depends on host support for `ui/message`).
  - On POSIX systems, polling checks worker ownership; inspect a stale heartbeat before acting. If an interrupted run has released its lock, inspect the last invocation and workspace before resuming. Unsettled metered reservations are charged at their reserved amount when billing outcome is uncertain.

[Release checks](docs/release.md) · [Security policy](SECURITY.md) · [Contributing](CONTRIBUTING.md) · Licensed under [Apache-2.0](LICENSE).
