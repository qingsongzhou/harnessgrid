# HarnessGrid

**Turn your AI subscriptions into one coordinated team.**

Use Codex, Claude, Gemini and other AI assistants together. Choose your team, get independent reviews, and automatically switch when a model hits its limit — right inside the tools you already use.

[简体中文](README.zh-CN.md) · [Desktop setup](docs/hosts.md) · [Release checks](docs/release.md) · [Contributing](CONTRIBUTING.md)

**0.2.2rc1 · Alpha** · Python 3.11–3.14 · Git · macOS and Linux target · No required third-party Python runtime packages · [Let your agent install it](#let-your-agent-install-it)

## What it solves

If you already hold two or more AI subscriptions and keep copying context between windows, HarnessGrid handles three everyday workflows in one place:

- **Automatic quota failover without re-explaining** — When your primary model hits a usage limit mid-task, HarnessGrid hands the saved stage output to the next subscription backup you approved, without manual copy-paste or unauthorized paid API calls.
- **Independent multi-AI reviews (`council_decision`)** — Assign two or three blind reviewers and a separate synthesizer to weigh evidence, flag missing perspectives, and preserve real disagreements.
- **Isolated coding with independent verification (`code_strict` / `app_builder` / `research_ops`)** — One model builds in an isolated Git worktree or folder sandbox, deterministic tests run, and a separate model family reviews the diff before you apply or roll back.

## One-command setup

Extract a trusted source ZIP and open a terminal in the folder containing `install.py`. With Python 3.11+ and Git installed, **pick one line**.

```bash
python3 install.py               # Offline CLI only
python3 install.py codex         # CLI + Codex plugin, requires Codex CLI
python3 install.py antigravity   # CLI + Antigravity plugin
```

Run `~/.local/bin/hgrid demo --council` for a simulated review without keys. For plugins, restart the app and [open the card in a new chat](docs/hosts.md). Reruns reuse the CLI without upgrading it. Skip the pip instructions below.

## See the plugin in action

**1. Choose the team.** For a release review, click a seat to set its model and backups. Check the cost mode before confirming. Light Mode uses two reviewers and a separate synthesis step.

![Confirmation card with three reviewers, backups for A and a synthesis seat](docs/plan-en.png)

**2. Check what counted.** Here A reached its second backup, Rescue. C sent an empty report. The final recommendation flags the missing UX review and draws on two valid reports.

![Result card showing two valid reviews and a missing perspective](docs/result-en.png)

These screenshots show the shared plugin card in a browser with simulated models. To try it **without installing**, choose **Code → Download ZIP** on GitHub. Extract the archive, open the folder containing `pyproject.toml` and run this command with Python 3.11–3.14.

```bash
PYTHONPATH=src python3 scripts/preview_card.py
```

Open the local URL it prints. Click A, add **Standby** then **Rescue**, and confirm. Stop the preview with Ctrl+C.

## Let your agent install it

Open the trusted source folder in your agent and paste this request. For manual setup, follow the [Codex](docs/hosts.md#codex) or [Antigravity](docs/hosts.md#antigravity) guide after installing the CLI below.

> Install HarnessGrid from this checkout. Read README.md and docs/hosts.md. Check Git and Python 3.11–3.14, run `python3 install.py` and run both offline demos. Ask which desktop app to connect if unclear. Check for existing integrations, show me the changes and wait for approval before configuring the plugin. Preserve existing settings. Do not read secrets, call live models or enable paid routes. Report the version, demo results, how to open the card in a new chat and how to uninstall.

## Install the CLI yourself

From the source archive or checkout, open a terminal at the folder containing `pyproject.toml`. Source installation may download build tools. The demos run offline with simulated models in a temporary Git repository.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
hgrid demo
hgrid demo --council
```

**Offline install** · The GitHub source ZIP does not include a wheel. If you have a trusted wheel, place it next to `pyproject.toml` and replace `python -m pip install .` with `python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc1-py3-none-any.whl`.

| Try | What to watch for |
| --- | --- |
| A model hits a limit | Two simulated 429 responses. The next approved model receives the completed design. Look for `Failovers: 2`. |
| Independent code review | A real unit test catches a faulty discount calculation. After repair, a separate simulated reviewer approves. Look for `Verdict: PASS` and `Rollback verified: True`. |
| Release readiness | One reviewer sends an empty report. Only two reach the final decision. Look for `2/3 valid reviews`. |

[Replay the terminal demo](docs/demo.cast) with `asciinema play docs/demo.cast`.

## Connect a real assistant

Use a trusted, disposable project first. Sign in through an installed CLI. Inspect available routes before running a task.

```bash
hgrid --version
hgrid playbooks
hgrid doctor --json
hgrid routes --role verifier
```

[Install the Codex or Antigravity integration](docs/hosts.md). In a new chat ask **“Use HarnessGrid to plan a release readiness review of this folder with council_decision. Wait for me to confirm.”** Select the channel, model and ordered subscription backups for each seat. The card starts work on confirmation. Exhausted backups pause the task. Inspect the task before resuming.

| Where you start | What it can call |
| --- | --- |
| Codex local plugin, Antigravity plugin, or `hgrid mcp` in a compatible host | Available local CLI adapters for Codex, Claude Code and Antigravity. Generic Grok and DSH commands depend on the installed CLI. |
| Terminal via `hgrid run` | The configured routes. This command executes immediately. |

Host support, subscription entitlements and model reporting vary. An installed CLI does not establish quota or access. Model diversity depends on the selected routes. See [tested combinations](docs/release.md).

## Workflows and controls

- `council_decision` runs two or three independent reviews, then a synthesis with at least two valid reports. The filter catches empty replies and common preambles. It cannot verify factual accuracy.
- In interactive hosts, explicit @HarnessGrid tasks open the model picker first, including evaluations and diagnostics. Pure status, configuration and capability lookups return directly. Explicitly say “run with defaults now” to start a subscription workflow immediately and show progress. Custom rosters require confirmation.
- `code_strict` requires a clean Git repository and a check command (`--check` or `check_command`). `app_builder` may initialize Git in the selected folder. `research_ops` copies a folder for drafting and verification.
- Example live command, which may consume quota: `hgrid run "Review the release checklist" --playbook council_decision --workspace .`
- Inspect `hgrid status TASK_ID` and the diff before `hgrid apply TASK_ID`. Use `hgrid rollback TASK_ID` only after applying. Conflicts require review. `hgrid resume TASK_ID` retries a waiting task.
- See [configuration](examples/harnessgrid.example.toml). Run `hgrid run --help` for route pins and deterministic checks. Use `hgrid doctor --smoke` only when you intend to send real prompts.

### Global settings

Open ⚙ Settings from a plan or task card in an MCP Apps host. Alternatively run `hgrid console` and open the tokenized loopback URL printed in the terminal. Keep the terminal open, press Ctrl+C to stop, or choose a different port with `--port`. Use a trusted machine because anyone with the URL token can change settings.

Use Sync Models on the Codex account and save your selection for future plans. Discovery reads `$CODEX_HOME/models_cache.json` (default `~/.codex/models_cache.json`) with a built-in fallback. Explicit account selections take precedence.

## Costs, data and removal

Providers may receive prompts, earlier stage outputs and project files. Check your plan and provider terms. A metered primary can cost money. Reservations are estimates. Worktrees isolate edits, but child tools retain the operating system permissions of your account. Use synthetic data for trials. [Security and disclosure](SECURITY.md).

[Remove integrations first](docs/hosts.md), follow the same guide for one-command removal. Only pip users should run `python -m pip uninstall harnessgrid`. Configuration, task records, worktrees and backups remain local for your review. [Apache-2.0](LICENSE).
