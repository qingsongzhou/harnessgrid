# Security Policy & Isolation Boundaries

## Reporting

Open **Security → Advisories → Report a vulnerability** on GitHub when available. Otherwise open a blank issue titled “Private security contact requested” with no technical details and wait for a private channel. Do not paste tokens, task folders or project files into public issues. Use a synthetic reproducer. Pause affected workflows and preserve backups until reviewed.

Review generated patches, prompts, logs and artifacts before sharing. Automated redaction is best effort. Provider tools can transfer project context outside the machine. Run only trusted checks and inspect the actual CLI permissions.

## Threat Model & Honest Isolation Disclosure

HarnessGrid coordinates local and remote AI coding harnesses inside isolated workspaces (`GitWorktreeDriver` and `FolderSandboxDriver`).

1. **Workspace Write Isolation vs. OS Sandbox**
   - `GitWorktreeDriver` isolates file edits from your primary repository branch and verifies SHA-256 hashes of plans, patches, and deliverables before applying changes.
   - However, a Git worktree or copied sandbox directory is **not** a kernel/VM read or execution boundary. Child harness processes execute under the host user account unless wrapped in a dedicated OS sandbox, container, or VM. Only run untrusted prompts or repositories inside an OS-level sandbox or isolated VM.

2. **Child CLI Approval & Permission Flags**
   - To run non-interactively inside isolated stages without deadlocking on terminal prompts, some adapters pass non-interactive permission flags to child CLIs:
     - **Antigravity (`agy`)**: read-only stages do not skip permissions; `sandbox_write` stages append `--dangerously-skip-permissions`.
     - **DeepSeek Harness (`dsh`)**: currently passes `--approval-policy never` on **all** `dsh --profile headless` invocations (both read and write stages, not limited to write stages). `dsh` also does not expose a `--model` flag, so it runs with the model configured in the user's local DSH profile (`profile-default`).
     - **Codex (`codex`)**: passes `--sandbox read-only` for read-only stages and `--sandbox workspace-write` for `sandbox_write` stages, with `-c mcp_servers={}`.
   - Because worktrees and folder copies do not provide an OS/kernel sandbox, a child CLI invoked with skipped approval prompts still has the host user's OS account permissions. Review your CLI configurations and run untrusted workloads inside a container or VM.

3. **Zero Plaintext Secret Persistence**
   - Credentials MUST be referenced via Secret URIs (`env://`, `file://`, `cmd://`, `keychain://`, or optional plugin URIs such as `op://`).
   - Resolved secrets exist exclusively in memory for child subprocess invocation and are stripped from persisted state, `events.jsonl`, `deliverables.json`, SSE streams, and `proof.md`.
   - All exported artifacts pass through `harnessgrid.security` redaction and high-entropy token guards.

4. **Fail-Closed Budget & State Integrity**
   - State and budget reservations use SQLite WAL with `BEGIN IMMEDIATE` transactions (`0700` directory, `0600` database files).
   - If the SQLite ledger is corrupted, unreadable, or unwritable, HarnessGrid **fails closed** (`StateStoreUnavailableError`) and blocks all metered API invocations rather than resetting spend to zero.

5. **Local Daemon CSRF Protection**
   - `hgrid serve` binds strictly to `127.0.0.1` by default, requires a local `0600` Bearer token (`daemon.token`), and rejects cross-origin browser requests (`Origin` header check).
