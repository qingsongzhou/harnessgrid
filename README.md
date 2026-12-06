# HarnessGrid (`hgrid`)

**Quota-aware orchestration grid and autonomous workflow engine across AI coding harnesses.**

HarnessGrid wires your local AI subscriptions and APIs (Codex, Antigravity/Gemini, Claude Code, DeepSeek, Grok, ACP-compatible agents) into a resilient execution grid:

- **Autonomous Capability Routing**: Dynamically selects the best available harness/model per workflow stage without hardcoded model lists, enforcing cross-family verification.
- **Seamless Quota Failover**: Distinguishes rate limits (`429` / exhausted window) from test failures—automatically failing over across subscriptions or queuing for `waiting_quota` wakeup while keeping fail-closed test/repair gates.
- **Dual-Mode Time-Machine Workspaces**: Supports both isolated Git worktrees (`hgrid/<task_id>`) for code repositories and copied sandboxes for general assistant tasks, with one-click apply and rollback.
- **Host-Agnostic Skill + MCP + Local Daemon API**: Invoke directly inside Antigravity, Cursor, Orca, Codex, Claude Code, or DeepSeek Harness via `hgrid connect`, powered by a local HTTP + SSE daemon ready for Studio GUIs.

## Quick Verification (Development)

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

Apache-2.0. See [LICENSE](LICENSE) and [SECURITY.md](SECURITY.md).
