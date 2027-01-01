# HarnessGrid

### Put your AIs on one roster—to make better decisions and get work done.

You may already use **Codex, Antigravity, Claude, Grok, or DeepSeek Harness**, yet still spend your day copying prompts across windows and repeating context by hand.

HarnessGrid turns the AI tools you already have into one coordinated team: **get independent reviews for big decisions, hand off multi-step work with cross-checks, or build custom workflows with the exact channel and model you want for every stage.** Use visual Roster Cards natively in **Codex and Antigravity**, or run the full workflow in plain language via our universal Skill / CLI in **DeepSeek Harness, Claude Code, or any terminal**—confirm before starting, or explicitly launch with your saved defaults for hands-off runs.

[简体中文](README.zh-CN.md) · [What it does](#what-it-does) · [How to use it](#how-to-use-it) · [Get started in 3 minutes](#get-started-in-3-minutes) · [FAQ](#faq) · [Desktop setup](docs/hosts.md)

> 🚧 **Alpha status (0.2.2rc2)**: Start with the built-in zero-key simulation or try it on non-critical projects first.

## What it does

| Scenario | Without HarnessGrid | With HarnessGrid |
|---|---|---|
| 🧑‍⚖️ **Council (Independent Reviews)**<br>Get balanced second opinions | Paste the same prompt into 3 windows and compare walls of text yourself | 2–3 AIs review **independently**, and a synthesis seat summarizes consensus, disagreements, and blind spots—explicitly flagging any missing seat |
| 🤝 **Relay (Staged Work & Cross-Checks)**<br>Split complex work with verification | One AI plans, edits your files directly, and grades its own homework | Work progresses stage by stage (e.g., UI Design → Architecture → Implement → Verify) inside an **isolated copy** with automated checks and cross-family verification; apply when ready or roll back anytime |
| 🧩 **Custom Workflows**<br>Match your own steps and favorite models | Manually shepherd different AIs step by step with no reusable template | Add, remove, and reorder stages freely in **Parallel** or **Sequential** mode; **pick any channel (subscription or metered) and model per stage**, and save workflows for reuse |
| 🔄 **Approved Backup Hand-off**<br>Keep moving through limits or errors | Switch tools manually and re-explain everything from scratch | Automatically hands saved progress to your pre-approved backup when a model hits a usage limit, becomes unavailable, or fails to launch |

## How to use it

No complex CLI commands to memorize—everyday use takes **3 steps**:

### Step 1: Describe your goal in plain language

Inside Codex or Antigravity, mention `@HarnessGrid` and describe what you want—HarnessGrid picks the right collaboration flow automatically:

- **Major decisions & reviews (Council)**:
  > `@HarnessGrid Evaluate whether this project is ready to open-source, and list the top risks and improvements.`
- **Multi-step feature implementation (Relay)**:
  > `@HarnessGrid Add a 60-second verification code countdown and duplicate-submit guard to the login page with unit tests, using Relay.`
- **Hands-off launch with saved defaults**:
  > `@HarnessGrid Run with defaults now: summarize the key change risks in this repository.` *(When explicitly authorized, HarnessGrid starts immediately using your saved subscription defaults—no manual card confirmation required.)*

### Step 2: Confirm your roster & per-step models (two ways)

#### Option A: Visual Roster Card (natively supported in Codex & Antigravity plugins)

The Codex and Antigravity plugins show a roster card when approval is needed. Confirm the proposed lineup once, or request a specific change and execution together. An edit alone leaves the plan pending. Unexpected changes need approval, and metered routes require separate cost consent.

- **Council**: choose 2 or 3 independent reviewers plus 1 synthesis seat, click any seat to switch channels/models or arrange up to 4 ordered backups, or click **⚡ Light** to save quota.

![Council roster card showing reviewer count, per-seat channel/model, and ordered backups](docs/plan-en.png)

- **Relay & Custom Workflows**: switch to **Relay** or **Custom** at the top to add or reorder stages freely, **pick any channel (Antigravity, Codex, Claude, Grok Build, DeepSeek Harness—subscription or metered) and exact model per step**, and save the layout as a reusable custom workflow.

![Relay roster card showing sequential hand-off stages, per-stage model selection, and save as custom workflow](docs/relay-en.png)

*Shown above: local simulated mode—try both cards without configuring any real API keys.*

#### Option B: Plain-language full workflow (for DeepSeek Harness, Claude Code, Skill-only, or terminal users)

If your host **does not have a visual plugin installed** (such as DeepSeek Harness, Claude Code, or a CLI + universal Skill setup via `hgrid connect --target skills`), no visual card pops up. Instead, simply describe the workflow and the channel/model/backups you want for each stage in plain language:

> `Use HarnessGrid Relay to add a login verification countdown: use Antigravity gemini-4-carbon for architecture, Codex gpt-6.2-astra for implementation (with DeepSeek Harness profile-default as backup), and Antigravity gemini-4-neon for verification. Show me the text plan for approval before running.`

*(Note: `dsh --profile headless` does not currently expose a `--model` flag, so DeepSeek Harness always runs the model configured in your local DSH profile rather than switching models per stage.)*

Your assistant presents the text roster and billing modes for approval, then executes the full workflow via `hgrid`. Whenever you want a graphical UI to manage global default rosters or sync models, run `hgrid console` to open the local browser console.

### Step 3: Review structured results, then apply or hand off

Once started, each AI completes its assigned stage with live progress tracking:

- **Council runs**: get a structured summary of consensus, key disagreements, any missing seat notices, and recommended next steps—or click **Hand off to relay** to move straight into implementation.
- **Relay runs**: code and file changes stay inside an isolated copy until checks pass; review the diff and click **Apply** to merge, or roll back anytime.

### Recovery and timing

`stages_ms` reports elapsed spans including waits. `stage_execution_ms` sums attempt durations per stage, excluding time between attempts. A failed task's original open card checks for resumption every 30 seconds.

Task status includes `timings` in milliseconds. Total time covers parallel work once and includes quota waits. Stage spans can overlap. Missing boundaries produce null values. On POSIX systems, polling checks worker ownership. A stale heartbeat warrants inspection. A released lock on an interrupted run allows recovery after checking the last invocation and workspace. Unsettled reservations are charged at their reserved amount when billing is uncertain.

Council runs all seats by default. Set `early_synthesis = true` under `[routing]` to defer C until A and B finish. If both reports pass validation and checksum checks and each contains at least 40 trimmed characters, synthesis proceeds without C and discloses its absence. Keep the default when C has a unique assignment.

Keep the initiating card open for chat updates. Delivery depends on host support for `ui/message`.

## Who it's for

- ✅ **Anyone using multiple AI tools or channels** (Codex, Antigravity, Claude, Grok Build, DeepSeek Harness, etc.) who wants them working together instead of tab-juggling
- ✅ **Creators, researchers, and developers** who want per-step model control and reusable custom workflows
- ✅ **Users who want both interactive control and hands-off default runs** depending on how critical the task is
- 💡 **Just exploring?** Try the local zero-key preview below—no multiple subscriptions required

## FAQ

- **What consumes quota?** Offline demos and `hgrid doctor --smoke` send no prompts. Running with defaults and `doctor --live-smoke` use subscription quota. Metered routes need separate cost approval in the card or chat. Approved metered connection tests can also incur charges. Budget reservations are estimates. Check provider billing for actual spend.
- **Does it support hands-off / unattended execution?** Yes. When you explicitly instruct it to "run with defaults now", HarnessGrid starts immediately using your pre-configured subscription roster—while still keeping workspace isolation and safety guardrails intact.
- **What permissions do child CLIs run with, and is a worktree an OS sandbox?** No—a Git worktree or copied sandbox folder isolates file edits from your primary branch/directory, but is **not** a kernel/VM OS sandbox; child CLIs still run under your OS user account permissions. To run non-interactively, Antigravity (`agy`) appends `--dangerously-skip-permissions` during `sandbox_write` stages, and DeepSeek Harness (`dsh`) currently passes `--approval-policy never` on all `dsh` invocations (both read and write stages). Only run untrusted repositories or prompts inside an OS sandbox, container, or VM. See [SECURITY.md](SECURITY.md).
- **Where does my data go?** HarnessGrid orchestrates tasks locally on your machine with zero telemetry. Prompts, relevant files, and hand-offs are sent only to **the AI providers you select for that run**.
- **Do I need to know how to code?** No coding is required for **Council** reviews, research, or custom writing workflows in plain language. Initial setup requires Python and Git—use "Ask your AI assistant to set it up" below for the easiest path.
- **Does HarnessGrid include free AI quota, or guarantee accuracy?** No—it coordinates your own connected AI tools/accounts. Multiple AIs reduce single-model blind spots, but can still agree on mistakes; always verify critical decisions.

## Get started in 3 minutes

### Option 1: Ask your AI assistant to set it up (Easiest)

Open the trusted source folder in Codex, Antigravity, or Claude Code and paste this request (for manual setup, see the [Codex](docs/hosts.md#codex) or [Antigravity](docs/hosts.md#antigravity) guide):

> Install HarnessGrid from this checkout. Read README.md and docs/hosts.md. Check Git and Python 3.11–3.14, run `python3 install.py` and run both offline demos. Ask which desktop app to connect if unclear. Check for existing integrations, show me the changes and wait for approval before configuring the plugin. Preserve existing settings. Do not read secrets, call live models or enable paid routes. Report the version, demo results, how to open the card in a new chat and how to uninstall.

### Option 2: One-command terminal setup

Click **Code → Download ZIP** on GitHub, extract the archive, and open a terminal in the folder containing `install.py` (requires Python 3.11+ and Git). **Pick one line**:

```bash
python3 install.py               # Offline CLI only (pair with `hgrid connect --target skills` for Skill-only hosts)
python3 install.py codex         # CLI + Codex visual plugin, requires Codex CLI
python3 install.py antigravity   # CLI + Antigravity visual plugin
```

Run `~/.local/bin/hgrid demo --council` for a simulated review without keys. For plugins, restart the app and [open the card in a new chat](docs/hosts.md). Reruns reuse the CLI without upgrading it.

### Option 3: Zero-key local preview (no installation needed)

Requires only Python 3.11–3.14. From the extracted source folder, run:

```bash
PYTHONPATH=src python3 scripts/preview_card.py
```

Open the local URL printed in your terminal to explore the **Council**, **Relay**, and **Custom** roster cards directly—or click Seat A, add **Standby** then **Rescue** as backups, and click **Confirm and start** to watch automatic quota failover in action. Press `Ctrl+C` to stop.

<details>
<summary>🔧 Advanced installation (pip, offline wheel & system requirements)</summary>

- **Requirements**: Python 3.11–3.14 · Git · macOS and Linux target · Zero mandatory third-party Python runtime packages

From the folder containing `pyproject.toml` (source installation may download build tools; both demos run offline with simulated models in a temporary Git repository):

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
hgrid demo
hgrid demo --council
```

**Offline install**: The GitHub source ZIP does not include a wheel. If you have a trusted wheel, place it next to `pyproject.toml` and replace `python -m pip install .` with `python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc2-py3-none-any.whl`.

| Try | What to watch for |
| --- | --- |
| A model hits a limit | Two simulated 429 responses. The next approved model receives the completed design. Look for `Failovers: 2`. |
| Independent code review | A real unit test catches a faulty discount calculation. After repair, a separate simulated reviewer approves. Look for `Verdict: PASS` and `Rollback verified: True`. |
| Release readiness | One reviewer sends an empty report. Only two reach the final decision. Look for `2/3 valid reviews`. |

[Replay the terminal demo](docs/demo.cast) with `asciinema play docs/demo.cast`.

</details>

## Find a run and check subscription usage

```sh
hgrid usage                # Local data only. Use --refresh to check stale windows.
hgrid status               # Recent tasks and IDs, even after the card closes
hgrid status TASK_ID --follow
```

Replace `TASK_ID` with a task or plan ID. A live run prints its ID, stage changes and a heartbeat while waiting. Following ends at completion or a pause. Ctrl+C stops watching and leaves the worker running. If a chat notice is unconfirmed, use the card or CLI. After fixing a reported blocker, use `hgrid resume TASK_ID` with the task ID to reuse completed stages.

Shared pools count once for selection. Exhausted pools are excluded. Fresh low balances weigh against otherwise comparable routes. Usage shows the limits the provider actually reports, including exact token counts when available. Unknown usage is never displayed as zero.

## Connect real AIs & advanced controls

Use a trusted, disposable project first. Sign in through your installed CLIs, then inspect available routes locally (zero prompts sent):

```bash
hgrid --version
hgrid playbooks
hgrid doctor --json
hgrid routes --role verifier
```

| Layer | Currently supported | Interaction & scope |
| --- | --- | --- |
| **Visual Plugin Hosts ([validation status](docs/release.md))** | Codex, Antigravity | Local plugins include MCP Apps visual roster/task cards and bundled Skill support |
| **Plain-language / Skill / CLI Hosts** | DeepSeek Harness, Claude Code, and other Agent Skills or terminal hosts | No dedicated visual plugin developed or verified yet; run full workflows in plain language via the universal Skill (`hgrid connect --target skills`), text MCP, or `hgrid run`, plus `hgrid console` in a browser for global settings |
| **Worker Channels (underlying CLIs)** | Codex, Antigravity, Claude Code, Grok Build, DeepSeek Harness (`dsh`), etc. | Dispatched as backend workers (subscriptions by default; metered channels only when explicitly selected). Note: `dsh` has no `--model` flag and uses your local DSH profile model (`profile-default`) with `--approval-policy never`. |

> Detecting a CLI does not guarantee quota or entitlements. Model verification, permissions, and card support vary by channel. See [tested combinations](docs/release.md).

### Internal playbooks & task management

- **Council (`council_decision`)**: runs 2 or 3 independent reviews and synthesizes once at least 2 valid reports arrive; filters empty replies and common preambles, while factual accuracy still requires human verification.
- **Relay templates**: `code_strict` (requires a clean Git repo and explicit check command `--check` / `check_command`), `app_builder` (may initialize Git in the target folder), and `research_ops` (copies the folder for drafting and verification).
- **Hands-off default launch**: in interactive hosts, explicit `@HarnessGrid` tasks open the roster card first; saying "run with defaults now" starts a subscription workflow immediately and shows progress.
- **CLI status & rollback**: inspect with `hgrid status TASK_ID`, apply with `hgrid apply TASK_ID`, undo with `hgrid rollback TASK_ID`, and retry paused tasks with `hgrid resume TASK_ID`. See [configuration example](examples/harnessgrid.example.toml). `hgrid doctor --smoke` checks local executables and adapters offline. Only `hgrid doctor --live-smoke` sends real prompts to subscription routes and consumes quota. Both skip metered invocations.

### Global settings

Open HarnessGrid from the sidebar plugin panel—or click **⚙ Settings** on any plan or task card (or run `hgrid console` and open the tokenized loopback URL printed in your terminal; press `Ctrl+C` to stop).

- **Default Rosters**: configure defaults cleanly under separate **Council** and **Relay** tabs.
- **Pool & Budgets**: click **Sync Models** on a channel to query live CLI models and automatically filter out stale entries; click **Smoke Test (Sub only)** to concurrently verify subscription routes with clear skip reasons.

## Costs, security & removal

- **Data & spend boundaries**: selected AI providers may receive your prompts, intermediate hand-offs, and relevant project files. Check provider terms before running on sensitive repositories. Worktrees/sandboxes isolate edits rather than acting as an OS/VM sandbox; child CLIs retain your OS account permissions, and non-interactive stages pass `--dangerously-skip-permissions` (`agy` in `sandbox_write`) or `--approval-policy never` (`dsh` on all invocations). See [SECURITY.md](SECURITY.md).
- **Clean removal**: remove host integrations and the one-command CLI via [docs/hosts.md](docs/hosts.md); pip-only users can run `python -m pip uninstall harnessgrid`. Local config, task logs, and backups remain for your review.

[Release checks](docs/release.md) · [Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE).
