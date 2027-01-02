# 0.2.2rc4 · Release candidate · 2027-01-02

Strict code plans now check the verification command before launch. Empty read-only CLI results can retry on confirmed backup routes. Git verification patches ignore untracked Python bytecode generated during tests.

# 0.2.2rc3 · Internal release candidate · 2027-01-02

The offline first-run checks cover the source ZIP, Python selection, real Chrome preview and simulated approval, installation, zero-route guidance, demos, rollback, plugin registration, MCP discovery and wheel installation. The preview now has a browser regression test in CI. English and Chinese instructions reflect the prefilled backup routes.

Track A06 separately on Intel macOS. Local planning avoids repeated discovery and serialization work, but tail latency has exceeded the 10 ms target on this machine. The threshold remains unchanged. Hosted CI, vendor desktop UI and live provider calls are outside this offline check.

# 0.2.2rc2 · Internal release candidate

The working tree may include changes since the packaged RC. Check the commit alongside the version when validating the installed CLI and plugin. The evidence below includes earlier RC checks.

**Release decision: hold pending external validation.** CLI, adapter and host coverage are separate. A local test result does not attest to a vendor's desktop release.

| Evidence | Scope |
| --- | --- |
| Local macOS, Python 3.11–3.14 | Offline unit suite, sdist → wheel, clean environment, four templates, both demos |
| Codex CLI 0.177.1 | Local marketplace install in isolated CODEX_HOME. Bundled MCP startup, plan and HTML covered separately |
| Antigravity | Temporary plugin home, generated MCP command, handshake, plan, UI resource and uninstall |
| Shared card | Browser preview with mock routes. Host-specific protocol tests simulate both client identities |
| GitHub Actions · 2026-12-13 | Commit `4ee6c22`, run `49081943874` passed all eight Linux/macOS jobs on Python 3.11–3.14. Verify the final candidate commit separately. |
| Documentation preview · 2026-12-13 | Chrome, real shared card with simulated routes. A exhausted Primary and Standby, Rescue completed, C returned an empty report, and D used two valid reports. [Plan](plan-en.png) · [Result](result-en.png) |
| Local preflight · 2026-12-13 | macOS, Python 3.14. Fresh source install, both offline demos, wheel smoke check, 57 Python and 7 Node tests passed. Gitleaks 8.30.1 reported no matches in the 40-commit baseline or extracted packages. Repeat scans on the final release. |
| Pending | Native desktop runs on the final candidate, two independent first-time users, final artifact checks and owner approval |

## 2027-01-01 · Release gate review

Keep public release on hold. Use the commit containing this entry for the candidate and match its SHA to the manual **Release checks** run. A green push alone covers only two jobs.

| Gate | Current evidence and outstanding work |
| --- | --- |
| Privacy | Main author addresses use GitHub noreply. Reviewed demo cast, six screenshots and sampled video frames with local OCR. Require clean history and extracted package scans for each build. |
| Compatibility | macOS Python 3.14.6 passed 188 tests in each shell and 30 Node tests. Require eight successful jobs on the same candidate. |
| Authorization and recovery | Offline tests cover replay, fallbacks, failure recovery and metered probes. Probes require literal consent and a reservation. Unknown cost consumes the reserve. No live billing trial. |
| Lifecycle | Isolated macOS home upgraded from `9e9e73b`, detected stale files, exercised both demos, installed and removed both integrations, restored the old CLI and removed its link. See [upgrade instructions](hosts.md). |
| Desktop | Protocol and browser coverage only. Both native client rows below remain open. |
| Documentation | Updated bilingual cost and host disclosures and upgrade guidance. [Security](../SECURITY.md) explains how to request private contact. Verify private intake before opening the repository. |
| First use | Two independent non-developers still needed. Record both attempts below against one archive. Require unassisted success within five minutes each. |

## Before promoting a candidate

1. Run [the build and tests](../CONTRIBUTING.md) from the same commit as the candidate in **both** a clean shell and a worker-polluted shell (`HGRID_CHILD_WORKER=1 HGRID_MCP_UI=1 PYTHONPATH=src python3 -m unittest discover -s tests -v`), plus `node --test tests/card_launch.test.mjs` and the inline card `<script>` `node --check`. Verify the version, license, resources (`docs/demo.cast`, `docs/harnessgrid.mp4`, screenshots), and checksums via `python -m build` and `python scripts/check_wheel.py dist/*.whl`.
2. Run secret & clean-room hygiene scans on the **final** release commit and extracted distribution archives:
   ```bash
   gitleaks git --redact --log-opts="--all --full-history"
   # Also extract sdist (.tar.gz) and wheel (.whl) into a temporary directory and run:
   gitleaks dir --redact <extracted-dist-dir>
   ```
   Check private paths, usernames, hostnames, network identifiers, fixture data, author metadata, documentation, and demo frames manually. Do not attach raw findings.
3. Verify adapter & security disclosures stay truthful:
   - `dsh` (`dsh --profile headless`) exposes `profile-default` (`supports_model_selection = false`) with no unfulfillable per-stage model picker.
   - `README.md`, `README.zh-CN.md`, and `SECURITY.md` accurately disclose `agy --dangerously-skip-permissions` (`sandbox_write`), `dsh --approval-policy never` (all invocations), and that Git worktrees / folder copies isolate edits rather than providing an OS/VM sandbox.
4. On **each** desktop client (Codex and Antigravity), use a clean profile and a synthetic repository. Record versions, package hash, first-run timing, redacted screenshots, observed routes, and verdict in the table below. Use approved test channels only. Simulate rate limits with test adapters; never spend live quota to cause them.
5. Keep a separate record per scenario below. Mark any skipped or unobserved item explicitly. Manually dispatch the Release checks workflow on the final candidate ref and require all eight Linux/macOS jobs on Python 3.11–3.14 to pass before promotion. Daily main/PR CI checks Linux on Python 3.11 and 3.13; the full matrix also runs weekly and on `v*` tags. Require zero gitleaks findings, no unapproved charges, no unapproved substitutions, no false success, no user file loss, and owner approval before public visibility or publishing artifacts.

### Native host clean-environment acceptance · 原生宿主干净环境验收（P0-4）

| Host | Client / CLI version & OS | Package SHA-256 | Install & uninstall | Council (2/3 & missing seat) | Relay (edit / verify / apply / rollback) | Failover (Primary → Standby → Rescue) | Verdict |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Codex (clean profile) | Pending | — | Pending | Pending | Pending | Pending | Hold |
| Antigravity (clean profile) | Pending | — | Pending | Pending | Pending | Pending | Hold |

| Scenario | Steps and pass criteria |
| --- | --- |
| Handoff | Confirm zero launches before approval. Move Standby ahead of Rescue. Inject two 429s. Verify Primary → Standby → Rescue, design retained, double-click starts once. Exhaustion pauses. Partial writes require review. |
| Council | Review release readiness from product, engineering and user perspectives. Return one blank report. Expect 2/3 with missing perspective, details collapsed. With two missing, no synthesis. |
| Code | Seed a broken discount test in a clean disposable Git repo. Check a failing test triggers repair, require a separate reviewer, inspect diff then apply and roll back. Change original files and verify conflict protection. |

## Two-person first-run test · 双人盲测

Give two uninvolved testers separate clean environments, the same archive and README only. Start timing when the README opens. Aim for five minutes to the first successful demo. Record assistance or failure before intervening. Ask them to explain the result and try the card. Do not collect credentials, run folders or private prompts.

请两名未参与开发的试用者独立使用同一份候选包。只给 README，不提前指导。每人记录一行，失败也保留。回访时询问一周内有无主动复用。模拟与真实任务分开统计。

| Tester | Package hash / OS / Python | Time to demo | Assistance or first blocker | Could explain the result? |
| --- | --- | --- | --- | --- |
| A | Pending | — | — | — |
| B | Pending | — | — | — |

## Changes

- Added an offline source installer with optional desktop integration and a 32-second simulated review walkthrough. Test first install, rerun and command preservation in an isolated home.

The card now waits for completion or a pause before notifying chat. A compatible host and an active card are required. Text clients can use `hgrid_wait`. Light Mode selects two reviewers. The source archive includes bilingual screenshots and the Node card regression suite.

Bundled workflow templates, ordered subscription backups, shared confirmation and progress cards, missing-review filtering, stricter reviewer verdicts, safer patch application and rollback, and an offline preview. Back up local configuration before upgrading. Finish active tasks on the previous version first. Old runs may lack the inverse patch required by this version. To revert, reinstall the previous version in a separate environment and re-register its integration.
