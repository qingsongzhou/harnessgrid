"""Evidence & Deliverable manifest generator (sanitized deliverables.json + proof.md)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

from ..security import atomic_write_json, atomic_write_text, sanitize_mapping, sanitize_text


def write_deliverables_and_proof(
    run_dir: Path,
    *,
    task_id: str,
    status: str,
    headline: str,
    verdict: str,
    plan_sha256: str,
    patch_sha256: str,
    files_changed: Sequence[str],
    checks_run: Sequence[str],
    routes_used: Sequence[Mapping[str, Any]],
    failovers: Sequence[Mapping[str, Any]],
    worktree_branch: str | None = None,
    preview_kind: str = "files",
    preview_command_hint: str | None = None,
) -> tuple[Path, Path]:
    deliverables = sanitize_mapping(
        {
            "schema_version": "1.0",
            "task_id": task_id,
            "status": status,
            "headline": headline,
            "preview": {
                "kind": preview_kind,
                "url": None,
                "command_hint": preview_command_hint,
                "files_changed": list(files_changed),
            },
            "verification": {
                "verdict": verdict,
                "checks_run": list(checks_run),
                "plan_sha256": plan_sha256,
                "patch_sha256": patch_sha256,
                "routes_used": [dict(r) for r in routes_used],
                "failovers": [dict(f) for f in failovers],
            },
            "actions": {
                "can_apply": preview_kind != "read_only" and status == "ready_to_apply" and verdict == "PASS",
                "can_rollback": preview_kind != "read_only" and status in {"ready_to_apply", "completed"},
                "worktree_branch": worktree_branch,
            },
        }
    )

    deliverables_path = run_dir / "deliverables.json"
    atomic_write_json(deliverables_path, deliverables)

    lines = [
        f"# HarnessGrid Verification Proof — `{task_id}`",
        "",
        f"- **Status**: `{status}`",
        f"- **Verdict**: `{verdict}`",
        f"- **Headline**: {sanitize_text(headline)}",
        f"- **Plan SHA-256**: `{plan_sha256}`",
        f"- **Patch SHA-256**: `{patch_sha256}`",
        f"- **Branch**: `{worktree_branch or ('read_only_ref' if preview_kind == 'read_only' else 'folder_sandbox')}`",
        "",
        "## Routes Used",
        "",
        "| Stage | Route | Requested Model | Observed Model | Evidence | Cross-Family Fallback | Same-family analysts |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in deliverables["verification"]["routes_used"]:
        lines.append(
            f"| {r.get('stage')} | `{r.get('route')}` | `{r.get('requested_model')}` | "
            f"`{r.get('observed_model') or 'unreported'}` | `{r.get('evidence')}` | "
            f"`{r.get('single_family_fallback', False)}` | {', '.join(r.get('same_family_analysts', [])) or '—'} |"
        )

    lines.extend(["", "## Failovers", ""])
    if deliverables["verification"]["failovers"]:
        for fo in deliverables["verification"]["failovers"]:
            lines.append(f"- Stage `{fo.get('stage')}`: skipped `{fo.get('skipped_route')}` (`{fo.get('reason')}`)")
    else:
        lines.append("- None")

    lines.extend(["", "## Changed Files", ""])
    if files_changed:
        for fpath in files_changed:
            lines.append(f"- `{fpath}`")
    else:
        lines.append("- None")

    proof_path = run_dir / "proof.md"
    atomic_write_text(proof_path, "\n".join(lines) + "\n")
    return deliverables_path, proof_path
