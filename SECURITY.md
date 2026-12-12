# Security Policy & Isolation Boundaries

## Reporting

Use the repository's private vulnerability reporting option if enabled, or contact a maintainer privately. If no private channel is available, request one without posting details. Do not paste tokens, task folders or project files into public issues. Use a synthetic reproducer. Pause affected workflows and preserve backups until reviewed.

Review generated patches, prompts, logs and artifacts before sharing. Automated redaction is best effort. Provider tools can transfer project context outside the machine. Run only trusted checks and inspect the actual CLI permissions.

## Threat Model & Honest Isolation Disclosure

HarnessGrid coordinates local and remote AI coding harnesses inside isolated workspaces (`GitWorktreeDriver` and `FolderSandboxDriver`).

1. **Workspace Write Isolation vs. OS Sandbox**
   - `GitWorktreeDriver` isolates file edits from your primary repository branch and verifies SHA-256 hashes of plans, patches, and deliverables before applying changes.
   - However, a Git worktree or copied sandbox directory is **not** a kernel/VM read boundary. Child harness processes execute under the host user account unless wrapped in a dedicated OS sandbox or container. Only run untrusted prompts inside an OS-level sandbox or isolated VM.

2. **Zero Plaintext Secret Persistence**
   - Credentials MUST be referenced via Secret URIs (`env://`, `file://`, `cmd://`, `keychain://`, or optional plugin URIs such as `op://`).
   - Resolved secrets exist exclusively in memory for child subprocess invocation and are stripped from persisted state, `events.jsonl`, `deliverables.json`, SSE streams, and `proof.md`.
   - All exported artifacts pass through `harnessgrid.security` redaction and high-entropy token guards.

3. **Fail-Closed Budget & State Integrity**
   - State and budget reservations use SQLite WAL with `BEGIN IMMEDIATE` transactions (`0700` directory, `0600` database files).
   - If the SQLite ledger is corrupted, unreadable, or unwritable, HarnessGrid **fails closed** (`StateStoreUnavailableError`) and blocks all metered API invocations rather than resetting spend to zero.

4. **Local Daemon CSRF Protection**
   - `hgrid serve` binds strictly to `127.0.0.1` by default, requires a local `0600` Bearer token (`daemon.token`), and rejects cross-origin browser requests (`Origin` header check).
