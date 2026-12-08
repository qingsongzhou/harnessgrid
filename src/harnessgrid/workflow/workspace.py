"""Dual-mode time-machine workspaces: GitWorktreeDriver and FolderSandboxDriver."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

from ..contracts import SandboxInfo, VerificationArtifact, WorkspaceDriver
from ..security import (
    PathSafetyError,
    assert_safe_relative_paths,
    atomic_write_json,
    ensure_secure_dir,
    sha256_bytes,
)


class WorkspaceViolationError(RuntimeError):
    """Raised on safety/invariant violations (mapped to FailureBucket.FAIL_CLOSED)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr.strip()}")
    return proc


def _run_check(cwd: Path, check_command: Sequence[str], timeout_seconds: int = 180) -> tuple[bool, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        list(check_command),
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return proc.returncode == 0, output.strip()


class GitWorktreeDriver(WorkspaceDriver):
    """Isolated Git worktree driver with named branches and reversible time-machine apply/rollback."""

    driver_name = "git_worktree"

    def __init__(
        self,
        runs_dir: Path,
        *,
        branch_prefix: str = "hgrid/",
        silent_git_init: bool = False,
    ) -> None:
        self.runs_dir = ensure_secure_dir(runs_dir)
        self.branch_prefix = branch_prefix
        self.silent_git_init = silent_git_init

    def _ensure_git_repo(self, source_path: Path) -> None:
        if (source_path / ".git").exists():
            return
        if not self.silent_git_init:
            raise WorkspaceViolationError(
                "source_not_git_repo",
                f"Source directory is not a Git repository: {source_path}",
            )
        _git(source_path, "init", "-b", "main")
        _git(source_path, "config", "user.name", "HarnessGrid TimeMachine")
        _git(source_path, "config", "user.email", "timemachine@harnessgrid.local")
        _git(source_path, "add", "-A")
        # Allow empty initial commit when user starts an app from an empty folder
        _git(source_path, "commit", "--allow-empty", "-m", "chore(hgrid): baseline snapshot")

    def prepare(self, task_id: str, source_path: Path) -> SandboxInfo:
        source_path = source_path.resolve()
        self._ensure_git_repo(source_path)

        status_out = _git(source_path, "status", "--porcelain").stdout.strip()
        if status_out:
            raise WorkspaceViolationError(
                "source_repo_dirty",
                f"Source repository has uncommitted changes; commit or stash before running: {source_path}",
            )

        head_sha = _git(source_path, "rev-parse", "HEAD").stdout.strip()
        run_root = ensure_secure_dir(self.runs_dir / task_id)
        worktree_path = run_root / "worktree"
        branch_name = f"{self.branch_prefix}{task_id}"

        if worktree_path.exists():
            _git(source_path, "worktree", "remove", "--force", str(worktree_path), check=False)
            shutil.rmtree(worktree_path, ignore_errors=True)
        _git(source_path, "branch", "-D", branch_name, check=False)
        _git(source_path, "worktree", "add", "-b", branch_name, str(worktree_path), head_sha)

        return SandboxInfo(
            driver_name=self.driver_name,
            source_path=source_path,
            sandbox_path=worktree_path,
            base_snapshot_ref=head_sha,
            branch_name=branch_name,
        )

    def capture_and_verify(
        self,
        sandbox: SandboxInfo,
        check_command: tuple[str, ...] | None = None,
    ) -> VerificationArtifact:
        # 1. Verify source repository HEAD was not mutated and remains clean
        source_head = _git(sandbox.source_path, "rev-parse", "HEAD").stdout.strip()
        if source_head != sandbox.base_snapshot_ref:
            raise WorkspaceViolationError("source_head_mutated", "Source repository HEAD changed during task")

        # 2. Verify child harness did NOT create unauthorized git commits in worktree
        wt_head = _git(sandbox.sandbox_path, "rev-parse", "HEAD").stdout.strip()
        if wt_head != sandbox.base_snapshot_ref:
            raise WorkspaceViolationError(
                "unauthorized_git_commit",
                f"Harness created unauthorized commit inside worktree ({wt_head} != {sandbox.base_snapshot_ref})",
            )

        # 3. Collect modified + untracked files and validate path safety
        porcelain = _git(sandbox.sandbox_path, "status", "--porcelain", "-uall").stdout
        raw_files: list[str] = []
        for line in porcelain.splitlines():
            if not line.strip():
                continue
            rel = line[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            raw_files.append(rel)

        try:
            safe_files = assert_safe_relative_paths(raw_files)
        except PathSafetyError as exc:
            raise WorkspaceViolationError("path_traversal_detected", str(exc)) from exc

        # 4. Build deterministic binary patch including untracked files
        # Use an isolated temporary index so we don't alter worktree commits
        _git(sandbox.sandbox_path, "add", "-N", "--", *safe_files) if safe_files else None
        diff_proc = subprocess.run(
            ["git", "diff", "--binary", "HEAD"],
            cwd=str(sandbox.sandbox_path),
            capture_output=True,
            check=False,
        )
        patch_bytes = diff_proc.stdout
        if safe_files:
            # Reset intent-to-add markers cleanly while preserving working files
            _git(sandbox.sandbox_path, "reset", "--quiet", "HEAD", check=False)

        patch_sha = sha256_bytes(patch_bytes)

        # 5. Deterministic check command
        checks_run: tuple[str, ...] = ()
        check_output = ""
        verdict = "PASS"
        if check_command:
            checks_run = (" ".join(check_command),)
            ok, check_output = _run_check(sandbox.sandbox_path, check_command)
            if not ok:
                verdict = "FAIL"

        return VerificationArtifact(
            verdict=verdict,
            files_changed=safe_files,
            patch_bytes=patch_bytes,
            patch_sha256=patch_sha,
            checks_run=checks_run,
            check_output=check_output,
        )

    def apply(self, sandbox: SandboxInfo) -> None:
        source_head = _git(sandbox.source_path, "rev-parse", "HEAD").stdout.strip()
        if source_head != sandbox.base_snapshot_ref:
            raise WorkspaceViolationError("source_head_mutated", "Cannot apply: source HEAD drifted")
        if _git(sandbox.source_path, "status", "--porcelain").stdout.strip():
            raise WorkspaceViolationError("source_repo_dirty", "Cannot apply: source repo is dirty")

        artifact = self.capture_and_verify(sandbox)
        applied_meta = sandbox.sandbox_path.parent / "applied_files.json"
        atomic_write_json(
            applied_meta,
            {
                "base_snapshot_ref": sandbox.base_snapshot_ref,
                "files_changed": list(artifact.files_changed),
                "patch_sha256": artifact.patch_sha256,
            },
        )
        if not artifact.patch_bytes:
            return

        patch_file = sandbox.sandbox_path.parent / "apply.patch"
        patch_file.write_bytes(artifact.patch_bytes)
        try:
            proc = subprocess.run(
                ["git", "apply", "--binary", str(patch_file)],
                cwd=str(sandbox.source_path),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"git apply failed: {proc.stderr.strip()}")
        finally:
            if patch_file.exists():
                patch_file.unlink()

    def rollback(self, sandbox: SandboxInfo) -> None:
        _git(sandbox.source_path, "checkout", "--", ".")
        applied_meta = sandbox.sandbox_path.parent / "applied_files.json"
        if applied_meta.is_file():
            meta = json.loads(applied_meta.read_text(encoding="utf-8"))
            tracked = set(_git(sandbox.source_path, "ls-files").stdout.splitlines())
            for rel in meta.get("files_changed", []):
                if rel not in tracked:
                    target = sandbox.source_path / rel
                    if target.is_file() or target.is_symlink():
                        target.unlink()
        # Clean empty parent directories if any newly created untracked dirs remain
        _git(sandbox.source_path, "clean", "-fd", check=False)


def _snapshot_tree(root: Path) -> dict[str, str]:
    """Return {relative_posix_path: sha256} for all non-ignored files under root."""
    manifest: dict[str, str] = {}
    ignored = {".git", "__pycache__", ".hgrid-runs", ".DS_Store"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored)
        for fname in sorted(filenames):
            if fname in ignored:
                continue
            full = Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            manifest[rel] = sha256_bytes(full.read_bytes())
    return manifest


class FolderSandboxDriver(WorkspaceDriver):
    """Isolated folder copy sandbox for non-Git documents, research, and operations tasks."""

    driver_name = "folder_sandbox"

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = ensure_secure_dir(runs_dir)

    def prepare(self, task_id: str, source_path: Path) -> SandboxInfo:
        source_path = source_path.resolve()
        source_path.mkdir(parents=True, exist_ok=True)
        run_root = ensure_secure_dir(self.runs_dir / task_id)
        base_copy = run_root / "base_snapshot"
        sandbox_path = run_root / "sandbox"
        for target in (base_copy, sandbox_path):
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(
                source_path,
                target,
                ignore=shutil.ignore_patterns(
                    ".git",
                    "__pycache__",
                    ".hgrid-runs",
                    ".DS_Store",
                    "node_modules",
                    ".venv",
                    "DerivedData",
                    ".build",
                    ".deriveddata",
                    ".swiftpm",
                ),
            )
        manifest = _snapshot_tree(base_copy)
        base_hash = sha256_bytes(json.dumps(manifest, sort_keys=True).encode("utf-8"))
        atomic_write_json(run_root / "base_manifest.json", manifest)
        return SandboxInfo(
            driver_name=self.driver_name,
            source_path=source_path,
            sandbox_path=sandbox_path,
            base_snapshot_ref=base_hash,
            branch_name=None,
        )

    def capture_and_verify(
        self,
        sandbox: SandboxInfo,
        check_command: tuple[str, ...] | None = None,
    ) -> VerificationArtifact:
        run_root = sandbox.sandbox_path.parent
        base_manifest: dict[str, str] = json.loads((run_root / "base_manifest.json").read_text(encoding="utf-8"))
        curr_manifest = _snapshot_tree(sandbox.sandbox_path)

        changed = sorted(
            path
            for path in (set(base_manifest.keys()) | set(curr_manifest.keys()))
            if base_manifest.get(path) != curr_manifest.get(path)
        )
        try:
            safe_files = assert_safe_relative_paths(changed)
        except PathSafetyError as exc:
            raise WorkspaceViolationError("path_traversal_detected", str(exc)) from exc

        bundle = {
            "base": base_manifest,
            "current": curr_manifest,
            "changed": list(safe_files),
        }
        patch_bytes = json.dumps(bundle, sort_keys=True).encode("utf-8")
        patch_sha = sha256_bytes(patch_bytes)

        checks_run: tuple[str, ...] = ()
        check_output = ""
        verdict = "PASS"
        if check_command:
            checks_run = (" ".join(check_command),)
            ok, check_output = _run_check(sandbox.sandbox_path, check_command)
            if not ok:
                verdict = "FAIL"

        return VerificationArtifact(
            verdict=verdict,
            files_changed=safe_files,
            patch_bytes=patch_bytes,
            patch_sha256=patch_sha,
            checks_run=checks_run,
            check_output=check_output,
        )

    def apply(self, sandbox: SandboxInfo) -> None:
        run_root = sandbox.sandbox_path.parent
        base_manifest: dict[str, str] = json.loads((run_root / "base_manifest.json").read_text(encoding="utf-8"))
        curr_manifest = _snapshot_tree(sandbox.sandbox_path)

        # Copy added/modified files
        for rel, hsh in curr_manifest.items():
            if base_manifest.get(rel) != hsh:
                src = sandbox.sandbox_path / rel
                dst = sandbox.source_path / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)

        # Remove files deleted in sandbox
        for rel in base_manifest:
            if rel not in curr_manifest:
                dst = sandbox.source_path / rel
                if dst.exists():
                    dst.unlink()

    def rollback(self, sandbox: SandboxInfo) -> None:
        run_root = sandbox.sandbox_path.parent
        base_copy = run_root / "base_snapshot"
        base_manifest: dict[str, str] = json.loads((run_root / "base_manifest.json").read_text(encoding="utf-8"))
        current_source = _snapshot_tree(sandbox.source_path)

        # Remove files not in baseline
        for rel in current_source:
            if rel not in base_manifest:
                target = sandbox.source_path / rel
                if target.exists():
                    target.unlink()

        # Restore all baseline files
        for rel in base_manifest:
            src = base_copy / rel
            dst = sandbox.source_path / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


class ReadOnlyWorkspaceDriver(WorkspaceDriver):
    """Zero-copy read-only workspace driver for council_decision and advisory workflows."""

    driver_name = "read_only_ref"

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = ensure_secure_dir(runs_dir)

    def prepare(self, task_id: str, source_path: Path) -> SandboxInfo:
        source_path = source_path.resolve()
        source_path.mkdir(parents=True, exist_ok=True)
        ensure_secure_dir(self.runs_dir / task_id)
        return SandboxInfo(
            driver_name=self.driver_name,
            source_path=source_path,
            sandbox_path=source_path,
            base_snapshot_ref="read_only_ref",
            branch_name=None,
        )

    def capture_and_verify(
        self,
        sandbox: SandboxInfo,
        check_command: tuple[str, ...] | None = None,
    ) -> VerificationArtifact:
        checks_run: tuple[str, ...] = ()
        check_output = ""
        verdict = "PASS"
        if check_command:
            checks_run = (" ".join(check_command),)
            ok, check_output = _run_check(sandbox.sandbox_path, check_command)
            if not ok:
                verdict = "FAIL"
        patch_bytes = b"{}"
        return VerificationArtifact(
            verdict=verdict,
            files_changed=(),
            patch_bytes=patch_bytes,
            patch_sha256=sha256_bytes(patch_bytes),
            checks_run=checks_run,
            check_output=check_output,
        )

    def apply(self, sandbox: SandboxInfo) -> None:
        _ = sandbox  # Read-only deliverables live under runs/<task_id>/

    def rollback(self, sandbox: SandboxInfo) -> None:
        _ = sandbox  # Nothing was mutated in source_path
