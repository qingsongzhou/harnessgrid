# 0.2.2rc1 · Internal release candidate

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

## Before promoting a candidate

1. Run [the build and tests](../CONTRIBUTING.md) from the same commit as the candidate. Verify the version, license, resources and checksums. Run `gitleaks git --redact --log-opts="--all --full-history"` and scan extracted distribution contents. Check private paths, network identifiers, fixture data, author metadata, documentation and demo frames manually. Do not attach raw findings.
2. On **each** desktop client, use a clean profile and a synthetic repository. Record versions, package hash, first-run timing, redacted screenshots, observed routes and verdict. Use approved test channels only. Simulate rate limits with test adapters, never spend live quota to cause them.
3. Keep a separate record per scenario below. Mark any skipped or unobserved item explicitly. Require passing CI, no unapproved charges, no unapproved substitutions, no false success, no user file loss and owner approval before public visibility or publishing artifacts.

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
