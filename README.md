# HarnessGrid

### Put your AIs on one roster—to make better decisions and get work done.

You may already use **Codex, Antigravity, Claude, Grok, or DeepSeek Harness**, yet still spend your day copying prompts across windows and repeating context by hand.

HarnessGrid turns the AI tools you already have into one coordinated team: **some review independently, some do the work, another checks the result, and you can build custom workflows with the exact model you want for every step.** Everything starts from a visual roster card inside your desktop host (such as Codex or Antigravity)—**you decide who joins, how they collaborate, and whether any paid channel may be used.**

[简体中文](README.zh-CN.md) · [What it does](#what-it-does) · [How to use it](#how-to-use-it) · [Get started in 3 minutes](#get-started-in-3-minutes) · [FAQ](#faq) · [Desktop setup](docs/hosts.md)

> 🚧 **Alpha status (0.2.2rc1)**: Start with the built-in zero-key simulation or try it on non-critical projects first.

![Choosing workflow mode, per-step channels/models, and backups on the roster card](docs/plan-en.png)

## What it does

| Scenario | Without HarnessGrid | With HarnessGrid |
|---|---|---|
| 🧑‍⚖️ **Council (Independent Reviews)**<br>Get balanced second opinions | Paste the same prompt into 3 windows and compare walls of text yourself | 2–3 AIs review **independently**, and a synthesis seat summarizes consensus, disagreements, and blind spots—explicitly flagging any missing seat |
| 🤝 **Relay (Staged Work & Cross-Checks)**<br>Split complex work with verification | One AI plans, edits your files directly, and grades its own homework | One AI plans, another works in an **isolated copy** with tests, and a **different AI family verifies the result**; apply when happy or roll back in one click |
| 🧩 **Custom Workflows**<br>Match your own steps and favorite models | Manually shepherd different AIs step by step with no reusable template | Add, remove, and reorder stages freely in **Parallel** or **Sequential** mode; **pick any channel (subscription or metered) and model per stage**, and save workflows for reuse |
| 🔄 **Approved Backup Hand-off**<br>Keep moving through limits or errors | Switch tools manually and re-explain everything from scratch | Automatically hands saved progress to your pre-approved backup when a model hits a usage limit, becomes unavailable, or fails to launch |

## How to use it

No complex CLI commands to memorize—everyday use takes **3 steps**:

### Step 1: Describe your goal in plain language

Inside Codex or Antigravity, mention `@HarnessGrid` and describe what you want (strategy reviews, research, writing, or coding):

> `@HarnessGrid Evaluate whether this project is ready to open-source, and list the top risks and improvements.`

### Step 2: Review the Roster Card & pick your models

HarnessGrid opens an interactive roster card first (shown at the top)—**nothing runs, spends quota, or touches files until you confirm**:

- **Pick a workflow mode**: switch between **Council**, **Relay**, or **Custom** (add/reorder stages freely and save your own reusable workflows).
- **Choose channel & model per stage**: click any stage card to pick its channel (Antigravity, Codex, Claude, Grok Build, DeepSeek Harness, etc.—subscription or metered), exact model, and up to 4 ordered backups.
- **Confirm and start**: click **Confirm and start** and watch each stage run live.

### Step 3: Review one structured result, then apply if you like it

When finished, everything lands cleanly in one result card (below):

- **Decisions & research**: read consensus, key disagreements, any missing seat notices, and recommended next steps—or click **Hand off to relay** to turn the decision into action.
- **Code & file changes**: edits happen inside an isolated copy first; click **Apply** only after reviewing the diff, or roll back anytime.

![Structured synthesis card showing consensus, disagreements, and missing seats](docs/result-en.png)

*Shown above: local simulated mode—try the full experience without spending real AI quota.*

## Who it's for (and who it isn't)

- ✅ **Anyone using multiple AI tools or channels** (Codex, Antigravity, Claude, Grok Build, DeepSeek Harness, etc.) who wants them working together instead of tab-juggling
- ✅ **Creators, researchers, and developers** who want per-step model control and reusable custom workflows
- 💡 **Just exploring?** Try the local zero-key simulation below—no multiple subscriptions required
- ❌ **Not an unsupervised autonomous bot**: HarnessGrid never edits your main branch or uses paid metered APIs unless you explicitly choose them on the card

## FAQ

- **Will it cause surprise API bills?** By default, it prioritizes your existing subscriptions. **Metered (pay-as-you-go) channels** (such as DeepSeek Harness API) are used only when you explicitly select them on the roster card.
- **Where does my data go?** HarnessGrid runs locally on your machine with no telemetry. Prompts, relevant files, and hand-offs are sent only to **the AI providers you select for that run**.
- **Do I need to know how to code?** No coding is required for **Council** reviews, research, or custom writing workflows in plain language. Initial setup requires Python and Git—use "Ask your AI assistant to set it up" below for the easiest path.
- **Does HarnessGrid include free AI quota, or guarantee accuracy?** No—it coordinates your own connected AI tools/accounts. Multiple AIs reduce blind spots, but can still agree on mistakes; always verify critical decisions.

## Get started in 3 minutes

### Option 1: Ask your AI assistant to set it up (Easiest)

Open the trusted source folder in Codex, Antigravity, or Claude Code and paste this request (for manual setup, see the [Codex](docs/hosts.md#codex) or [Antigravity](docs/hosts.md#antigravity) guide):

> Install HarnessGrid from this checkout. Read README.md and docs/hosts.md. Check Git and Python 3.11–3.14, run `python3 install.py` and run both offline demos. Ask which desktop app to connect if unclear. Check for existing integrations, show me the changes and wait for approval before configuring the plugin. Preserve existing settings. Do not read secrets, call live models or enable paid routes. Report the version, demo results, how to open the card in a new chat and how to uninstall.

### Option 2: One-command terminal setup

Click **Code → Download ZIP** on GitHub, extract the archive, and open a terminal in the folder containing `install.py` (requires Python 3.11+ and Git). **Pick one line**:

```bash
python3 install.py               # Offline CLI only
python3 install.py codex         # CLI + Codex plugin, requires Codex CLI
python3 install.py antigravity   # CLI + Antigravity plugin
```

Run `~/.local/bin/hgrid demo --council` for a simulated review without keys. For plugins, restart the app and [open the card in a new chat](docs/hosts.md). Reruns reuse the CLI without upgrading it.

### Option 3: Zero-key local preview (no installation needed)

Requires only Python 3.11–3.14. From the extracted source folder, run:

```bash
PYTHONPATH=src python3 scripts/preview_card.py
```

Open the local URL printed in your terminal, click Seat A, add **Standby** then **Rescue** as backups, and click **Confirm and start** to reproduce both screenshots above. Press `Ctrl+C` to stop.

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

**Offline install**: The GitHub source ZIP does not include a wheel. If you have a trusted wheel, place it next to `pyproject.toml` and replace `python -m pip install .` with `python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc1-py3-none-any.whl`.

| Try | What to watch for |
| --- | --- |
| A model hits a limit | Two simulated 429 responses. The next approved model receives the completed design. Look for `Failovers: 2`. |
| Independent code review | A real unit test catches a faulty discount calculation. After repair, a separate simulated reviewer approves. Look for `Verdict: PASS` and `Rollback verified: True`. |
| Release readiness | One reviewer sends an empty report. Only two reach the final decision. Look for `2/3 valid reviews`. |

[Replay the terminal demo](docs/demo.cast) with `asciinema play docs/demo.cast`.

</details>

## Connect real AIs & advanced controls

Use a trusted, disposable project first. Sign in through your installed CLIs, then inspect available routes locally (zero prompts sent):

```bash
hgrid --version
hgrid playbooks
hgrid doctor --json
hgrid routes --role verifier
```

| Where you start | What it can call |
| --- | --- |
| Codex local plugin, Antigravity plugin, or `hgrid mcp` in a compatible host | Installed local CLIs for Codex, Antigravity, Claude Code, Grok Build, and DeepSeek Harness (`dsh`) |
| Terminal via `hgrid run` | Configured routes immediately (no interactive confirmation card) |

> Detecting a CLI does not guarantee quota or entitlements. Model verification, permissions, and card support vary by channel. See [tested combinations](docs/release.md).

### Internal playbooks & task management

- **Council (`council_decision`)**: runs 2 or 3 independent reviews and synthesizes once at least 2 valid reports arrive; filters empty replies and common preambles, while factual accuracy still requires human verification.
- **Relay templates**: `code_strict` (requires a clean Git repo and explicit check command `--check` / `check_command`), `app_builder` (may initialize Git in the target folder), and `research_ops` (copies the folder for drafting and verification).
- **Explicit default launch**: in interactive hosts, explicit `@HarnessGrid` tasks open the roster card first; saying "run with defaults now" starts a subscription workflow immediately and shows progress.
- **CLI status & rollback**: inspect with `hgrid status TASK_ID`, apply with `hgrid apply TASK_ID`, undo with `hgrid rollback TASK_ID`, and retry paused tasks with `hgrid resume TASK_ID`. See [configuration example](examples/harnessgrid.example.toml); `hgrid doctor --smoke` runs live concurrent subscription probes.

### Global settings

Open HarnessGrid from the sidebar plugin panel—or click **⚙ Settings** on any plan or task card (or run `hgrid console` and open the tokenized loopback URL printed in your terminal; press `Ctrl+C` to stop).

- **Default Rosters**: configure defaults cleanly under separate **Council** and **Relay** tabs.
- **Pool & Budgets**: click **Sync Models** on a channel to query live CLI models and automatically filter out stale entries; click **Smoke Test (Sub only)** to concurrently verify subscription routes with clear skip reasons.

## Costs, security & removal

- **Data & spend boundaries**: selected AI providers may receive your prompts, intermediate hand-offs, and relevant project files. Check provider terms before running on sensitive repositories. Worktrees/sandboxes isolate edits, while child CLIs retain your OS account permissions. See [SECURITY.md](SECURITY.md).
- **Clean removal**: remove host integrations and the one-command CLI via [docs/hosts.md](docs/hosts.md); pip-only users can run `python -m pip uninstall harnessgrid`. Local config, task logs, and backups remain for your review.

[Release checks](docs/release.md) · [Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE).
