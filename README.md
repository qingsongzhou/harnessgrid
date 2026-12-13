# HarnessGrid

### Turn your AI subscriptions into one coordinated team.

Use Codex, Claude, Gemini and other AI assistants together. Choose your team, get independent reviews, and automatically switch when a model hits its limit.

[简体中文](README.zh-CN.md) · [Desktop setup](docs/hosts.md) · [Release checks](docs/release.md) · [Contributing](CONTRIBUTING.md)

**0.2.2rc1 · Alpha** · Python 3.11–3.14 · Git · macOS and Linux target · No required third-party Python runtime packages

## Try it without a key

From the source archive or checkout, open a terminal at the folder containing `pyproject.toml`. Source installation may download build tools. The demos run offline with simulated models in a temporary Git repository.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
hgrid demo
hgrid demo --council
```

**Offline install** · If a proxy blocks build tools, place the release wheel next to `pyproject.toml` and replace `python -m pip install .` with `python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc1-py3-none-any.whl`.

| Try | What to watch for |
| --- | --- |
| A model hits a limit | Two simulated 429 responses. The next approved model receives the completed design. Look for `Failovers: 2`. |
| Independent code review | A real unit test catches a faulty discount calculation. After repair, a separate simulated reviewer approves. Look for `Verdict: PASS` and `Rollback verified: True`. |
| Release readiness | One reviewer sends an empty report. Only two reach the final decision. Look for `2/3 valid reviews`. |

**Try the real card with simulated models** · Run `python scripts/preview_card.py` and open the local URL it prints. Click A, add Rescue and Standby, move Standby up, then confirm. Expand details to inspect the result. Stop with Ctrl+C. [Replay the terminal demo](docs/demo.cast) with `asciinema play docs/demo.cast`.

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
- Interactive MCP clients always preview and wait for card confirmation via `hgrid_plan`. Experimental cardless direct launch (`hgrid_start_council`, subscription-only, no backups) is opt-in via `HGRID_ALLOW_DIRECT_COUNCIL=1`. Inline progress refreshes on demand with optional live updates.
- `code_strict` requires a clean Git repository and a check command (`--check` or `check_command`). `app_builder` may initialize Git in the selected folder. `research_ops` copies a folder for drafting and verification.
- Example live command, which may consume quota: `hgrid run "Review the release checklist" --playbook council_decision --workspace .`
- Inspect `hgrid status TASK_ID` and the diff before `hgrid apply TASK_ID`. Use `hgrid rollback TASK_ID` only after applying. Conflicts require review. `hgrid resume TASK_ID` retries a waiting task.
- See [configuration](examples/harnessgrid.example.toml). Run `hgrid run --help` for route pins and deterministic checks. Use `hgrid doctor --smoke` only when you intend to send real prompts.

### Global settings

Open ⚙ Settings from a plan or task card in an MCP Apps host. Alternatively run `hgrid console` and open the tokenized loopback URL printed in the terminal. Keep the terminal open, press Ctrl+C to stop, or choose a different port with `--port`. Use a trusted machine because anyone with the URL token can change settings.

Use Sync Models on the Codex account and save your selection for future plans. Discovery reads `$CODEX_HOME/models_cache.json` (default `~/.codex/models_cache.json`) with a built-in fallback. Explicit account selections take precedence.

## Costs, data and removal

Providers may receive prompts, earlier stage outputs and project files. Check your plan and provider terms. A metered primary can cost money. Reservations are estimates. Worktrees isolate edits, but child tools retain the operating system permissions of your account. Use synthetic data for trials. [Security and disclosure](SECURITY.md).

[Remove integrations first](docs/hosts.md), then run `python -m pip uninstall harnessgrid`. Configuration, task records, worktrees and backups remain local for your review. [Apache-2.0](LICENSE).
