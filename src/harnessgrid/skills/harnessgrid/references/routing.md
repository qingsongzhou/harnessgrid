
## 1. Conversational Discovery & Routing Preview

- When the user asks **"what harnesses/models are available?"**:
  Run `hgrid_capabilities` (MCP) or `hgrid doctor --json` (CLI) and summarize installed harnesses, usable `route_id`s, and active cooldowns in plain language.
- When the user asks **"who will handle each stage by default?"**:
  Run `hgrid routes --role architect`, `hgrid routes --role implementer`, and `hgrid routes --role verifier --exclude-family <impl_family>`.

## 2. Built-in Playbooks

For parallel decisions give every analyst the same complete question, materials and criteria.
Do not invent seat-specific perspectives. Only divide research if the user explicitly asks.
Ask D to weigh conflicting evidence, unique findings and common omissions before deciding.

| Playbook ID | Pattern | When to use |
| :--- | :--- | :--- |
| `code_strict` | Design -> Sandbox Impl <-> Auto-Repair -> Cross-Family Verify | Existing Git repos, bug fixes, feature iterations |
| `app_builder` | Spec -> UI/Backend Build <-> Smoke Repair -> Verify | Building a new app/prototype (silent Git time-machine if no `.git`) |
| `research_ops` | Outline -> Draft (Folder Sandbox) -> Fact-Check | Non-code folders, direct drafting of reports or PM/ops documents |
| `council_decision` | **Parallel blind `analyst_a`, `analyst_b`, `analyst_c` -> Synthesizer `decision` (D)** | Architecture trade-offs, evaluations, comparisons, diagnostics, copy/description/README optimization proposals, and product/strategy decisions needing independent perspectives before D decides |
