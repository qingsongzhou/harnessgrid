"""Full command-line interface for HarnessGrid (`harnessgrid` / `hgrid`)."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import ConfigError, default_state_dir, load_config
from .connect import connect_local_hosts
from .contracts import HarnessRequest, ModelTier, StageRequirement
from .control import ControlService
from .demo import run_zero_key_demo
from .mcp_server import HarnessGridMCPServer, workflow_options, workflow_template
from .router.discovery import probe_local_harnesses, sync_discovered_routes
from .router.selector import SmartSelector
from .router.state_db import StateDB, StateStoreUnavailableError
from .server.app import create_daemon_server
from .workflow.engine import WorkflowEngine
from .workflow.playbooks import list_playbooks


NO_ROUTES_HINT = ("  No usable routes. Try hgrid demo --council offline, or sign in to a supported CLI "
                  "and rerun hgrid doctor --smoke.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hgrid",
        description="HarnessGrid: Quota-aware orchestration grid across AI coding harnesses.",
    )
    parser.add_argument("--version", action="version", version=f"harnessgrid {__version__}")
    parser.add_argument("--config", type=str, default=None, help="Path to harnessgrid.toml or .json")
    parser.add_argument("--state-dir", type=str, default=None, help="Override state directory")

    sub = parser.add_subparsers(dest="command")

    p_check = sub.add_parser("config-check", help="Validate configuration and initialize state ledger")
    p_check.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor", help="Probe local harnesses, state ledger, and active route pool")
    smoke_mode = p_doc.add_mutually_exclusive_group()
    smoke_mode.add_argument("--smoke", action="store_true", help="Offline adapter and executable checks (no prompts or charges)")
    smoke_mode.add_argument("--live-smoke", action="store_true",
                       help="Send real prompts to subscription harnesses only, consuming quota")
    p_doc.add_argument("--json", action="store_true")

    p_routes = sub.add_parser("routes", help="List and simulate autonomous route ranking for a stage")
    p_routes.add_argument("--role", default="implementer", choices=["architect", "implementer", "verifier", "adjudicator"])
    p_routes.add_argument("--cap", action="append", default=[])
    p_routes.add_argument("--exclude-family", action="append", default=[])
    p_routes.add_argument("--strategy", default=None)
    p_routes.add_argument("--json", action="store_true")

    p_pbs = sub.add_parser("playbooks", help="List available workflow playbooks")
    p_pbs.add_argument("--json", action="store_true")

    p_plan = sub.add_parser("plan", help="Preview smart workflow plan, stage pruning, and quota-aware routes (0 tokens)")
    p_plan.add_argument("goal", help="Task goal description")
    p_plan.add_argument("--workspace", default=".", help="Target repository or folder")
    p_plan.add_argument("--mode", choices=["council", "relay"], default=None, help="Explicit workflow mode")
    p_plan.add_argument("--profile", choices=["fast_impl", "arch_impl", "ui_impl", "full_relay"], default=None)
    p_plan.add_argument("--design-context", default=None)
    p_plan.add_argument("--strategy", default=None)
    p_plan.add_argument(
        "--council-policy",
        choices=["adjudicator_first", "preview_only_compare", "legacy"],
        default=None,
        help="Council roster scheduling policy or offline comparison preview switch",
    )
    p_plan.add_argument("--check", nargs="+", default=None)
    p_plan.add_argument("--json", action="store_true")

    p_beval = sub.add_parser("blind-eval", help="Run offline zero-token blind evaluation suite on recorded annotations")
    p_beval.add_argument("suite_json", help="Path to offline blind evaluation JSON fixture")
    p_beval.add_argument("--json", action="store_true")

    chat = sub.add_parser("chat", help="Review or confirm an existing plan without a plugin UI")
    chat.add_argument("action", choices=["show", "edit", "cancel", "confirm"])
    chat.add_argument("plan_id")
    chat.add_argument("--preview-id")
    chat.add_argument("--mode", dest="workflow_mode", choices=["relay", "council"])
    chat.add_argument("--pins", dest="pinned_routes", type=json.loads)
    chat.add_argument("--backups", dest="fallback_routes", type=json.loads)
    chat.add_argument("--approve-metered", action="store_true", default=None)

    p_replay = sub.add_parser("replay", help="Offline deterministic replay of a saved or exported decision snapshot")
    p_replay.add_argument("target", help="Decision record ID, plan ID, task ID, or path to a JSON snapshot file")
    p_replay.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="Run a workflow playbook inside an isolated workspace")
    p_run.add_argument("goal", help="Task goal description")
    p_run.add_argument("--workspace", default=".", help="Target repository or folder")
    p_run.add_argument(
        "--playbook",
        default="code_strict",
        help="Playbook ID (code_strict, app_builder, research_ops, council_decision)",
    )
    p_run.add_argument("--strategy", default=None)
    p_run.add_argument("--design-context", default=None, help="Optional frozen design text from host chat")
    p_run.add_argument("--pin", action="append", default=[], help="Pin a stage to a route_id (format: stage=route_id)")
    p_run.add_argument("--check", nargs="+", default=None, help="Deterministic test/check command")
    p_run.add_argument("--quiet", action="store_true", help="Suppress live event streaming on stdout")
    p_run.add_argument("--json", action="store_true")

    usage = sub.add_parser("usage", help="Show subscription limits, usage windows and reset times")
    usage.add_argument("--refresh", action="store_true", help="Refresh stale local subscription data without sending prompts")
    usage.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", help="Inspect task status, deliverables, and events")
    p_status.add_argument("task_id", nargs="?", help="Task or plan ID. Omit to list recent tasks")
    status_mode = p_status.add_mutually_exclusive_group()
    status_mode.add_argument("--json", action="store_true")
    status_mode.add_argument("--follow", "-f", action="store_true", help="Stream through completion or pause")

    p_apply = sub.add_parser("apply", help="Promote verified sandbox changes to target workspace")
    p_apply.add_argument("task_id")
    p_apply.add_argument("--json", action="store_true")

    p_rb = sub.add_parser("rollback", help="Time-machine revert an applied task to pre-task snapshot")
    p_rb.add_argument("task_id")
    p_rb.add_argument("--json", action="store_true")

    p_res = sub.add_parser("resume", help="Resume a paused or waiting_quota task")
    p_res.add_argument("task_id", nargs="?", default=None, help="Task ID (omit to resume all due waiting_quota tasks)")
    p_res.add_argument("--quiet", action="store_true", help="Suppress progress on stderr")
    p_res.add_argument("--json", action="store_true", help="Print only the result JSON")

    p_worker = sub.add_parser("worker", help="Internal detached background worker for async MCP tasks")
    p_worker.add_argument("spec_path", help="Path to worker_spec.json")

    p_demo = sub.add_parser("demo", help="Run 60-second zero-API-key failover & auto-repair demonstration")
    p_demo.add_argument("--json", action="store_true")
    p_demo.add_argument("--council", action="store_true", help="Simulate a release decision with one empty review")

    console = sub.add_parser("console", help="Serve the local settings dashboard")
    console.add_argument("--port", type=int, default=8766)
    p_serve = sub.add_parser("serve", help="Start local authenticated HTTP + SSE daemon API")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)

    sub.add_parser("mcp", help="Run JSON-RPC 2.0 stdio MCP Server")

    p_conn = sub.add_parser("connect", help="Install or uninstall unified HarnessGrid Skill & Antigravity Plugin")
    p_conn.add_argument(
        "--target",
        default="skills",
        choices=["skills", "antigravity-plugin", "all"],
        help="Target integration bundle to install or uninstall",
    )
    p_conn.add_argument("--dry-run", action="store_true")
    p_conn.add_argument("--uninstall", action="store_true")
    p_conn.add_argument("--home", default=None, help="Override target HOME directory (useful for testing)")
    p_conn.add_argument("--json", action="store_true")

    return parser


def _print_usage(report: dict) -> None:
    def percent(value):
        if value is None:
            return "unknown"
        if 0 < value < .01:
            return "<1%"
        return f"{value:.1%}" if 0 < value < 1 else f"{value:.0%}"

    if not report["subscription_usage"]:
        print("No subscription channels discovered. Run hgrid doctor to check local clients.")
    for account in report["subscription_usage"]:
        print(account["channel_label"] + ("" if account["enabled"] else " (disabled)"))
        if not account["quota_pools"]:
            print("  Usage unknown")
        for pool in account["quota_pools"]:
            status = "exhausted" if pool["exhausted"] else "left " + percent(pool["remaining_fraction"])
            latest = pool.get("latest_reading")
            if latest:
                status = "excluded | " + latest["hold_reason"] + " | prior reset " + (pool.get("reset_time") or "unknown")
            print(f"  {pool['pool']} | {status} | {pool['freshness']} | {pool['source']} | "
                  f"observed {pool['observed_at'] or 'unknown'}")
            if latest:
                pool = latest
                print(f"    latest reading {percent(latest['remaining_fraction'])} left | "
                      f"{latest['freshness']} | observed {latest['observed_at']}")
            for w in pool["windows"] or [pool]:
                left = w.get("remaining_fraction")
                fields = [w.get("window") or "limit", "used " + percent(1 - left if left is not None else None),
                          "left " + percent(left)]
                for key in ("used", "remaining", "total"):
                    count = w.get(key + "_tokens")
                    if count is not None:
                        fields.append(f"{key} {count} tokens")
                fields.append("reset " + (w.get("reset_time") or "unknown"))
                print("    " + " | ".join(fields))
    if report.get("pending"):
        print("Refresh pending for " + ", ".join(report["pending"]))
    if report.get("refresh_failed"):
        print("Refresh failed, showing previous readings if available for " + ", ".join(report["refresh_failed"]))


def _follow_progress(db: StateDB, task_id: str) -> int:
    """Read each new event once. The caller fetches the final snapshot and any tail."""
    from .workflow.runtime import inspect_worker
    seq, stage = 0, ""
    start = last = time.monotonic()
    print(f"{task_id} | Ctrl-C stops watching only", flush=True)
    while (row := inspect_worker(db, task_id)) and row["status"] == "running":
        for ev in db.list_events(task_id, after_seq=seq):
            seq = ev["seq"]
            stage = ev.get("stage_id") or stage
            print(f"  [{seq}] ({ev['event_type']}) {ev['user_message']}", flush=True)
            last = time.monotonic()
        now = time.monotonic()
        if now - last >= 15:
            age = row.get("heartbeat_age_seconds")
            pulse = f" | last heartbeat {age}s ago" if age is not None else ""
            print(f"{task_id} | running | watching {int(now - start)}s | last stage {stage or '-'}{pulse}", flush=True)
            last = now
        time.sleep(1)
    return seq


_HEARTBEAT_SECONDS = 15


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    if args.command not in {"run", "resume"} or args.quiet or getattr(args, "json", False):
        return _dispatch(args)

    # Keep resume stdout machine-readable for existing callers.
    stream = sys.stderr if args.command == "resume" else sys.stdout
    stopped = threading.Event()
    lock = threading.Lock()
    started = last = time.monotonic()
    task = stage = ""

    def progress(ev):
        nonlocal task, stage, last
        with lock:
            if ev["task_id"] != task:
                task, stage = ev["task_id"], ""
                print(f"Follow: hgrid status {task} --follow", file=stream, flush=True)
            stage = ev.get("stage_id") or stage
            print(f"[{ev['event_type']}] {ev['user_message']}", file=stream, flush=True)
            last = time.monotonic()

    def heartbeat():
        delay = _HEARTBEAT_SECONDS
        while not stopped.wait(delay):
            with lock:
                now = time.monotonic()
                if now - last >= _HEARTBEAT_SECONDS:
                    label = " | ".join(x for x in (task, stage) if x) or args.command
                    print(f"[{int(now - started)}s] {label} | waiting for the next update…", file=stream, flush=True)
                    delay = _HEARTBEAT_SECONDS
                else:
                    delay = _HEARTBEAT_SECONDS - (now - last)

    reporter = threading.Thread(target=heartbeat, name="hgrid-cli-progress", daemon=True)
    reporter.start()
    try:
        return _dispatch(args, progress)
    finally:
        stopped.set()
        reporter.join()


def _dispatch(args, progress=None) -> int:

    if args.command == "demo":
        res = run_zero_key_demo(council=args.council)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.council:
            print(f"Offline simulation | {res['valid_reviews']}/{res['total_reviews']} valid reviews")
            print(res["decision"])
        else:
            print("=== HarnessGrid | Offline simulation with a temporary Git repository ===")
            for ev in res["events"]:
                print(f"  [{ev['seq']}] ({ev['type']}) {ev['message']}")
            ver = res["deliverables"]["verification"]
            print(f"Applied in temporary repository | Rollback verified: {res['rollback_verified']}")
            print(f"\nVerdict: {ver['verdict']} | Failovers: {len(ver['failovers'])} | Patch SHA-256: {ver['patch_sha256'][:16]}...")
        return 0 if res["ok"] else 1

    if args.command == "connect":
        home_override = Path(args.home) if args.home else None
        res = connect_local_hosts(
            home_dir=home_override,
            target=args.target,
            dry_run=args.dry_run,
            uninstall=args.uninstall,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for act in res["actions"]:
                print(f"- [{act['action']}] {act['target']} -> {act['path']}")
            if not args.uninstall:
                print("\nMCP snippet (for Cursor / Orca / T3 Code / Claude):")
                print(json.dumps(res["mcp_snippet"], indent=2))
        return 0

    if args.command == "blind-eval":
        from .workflow.blind_eval import (
            AdjudicatorAnnotationCase,
            evaluate_adjudicator_swap,
            evaluate_release_gate_and_efficiency,
        )

        raw_suite = json.loads(Path(args.suite_json).read_text(encoding="utf-8"))
        adj_cases = [
            AdjudicatorAnnotationCase(
                case_id=str(item["case_id"]),
                root_task_id=str(item["root_task_id"]),
                split=str(item.get("split", "acceptance")),
                task_category=str(item["task_category"]),
                difficulty_level=str(item["difficulty_level"]),
                goal=str(item["goal"]),
                archetype=str(item["archetype"]),
                reports=dict(item["reports"]),
                expected_outcome=str(item["expected_outcome"]),
                required_evidence_anchors=tuple(item.get("required_evidence_anchors", ())),
                severe_misrelease_on_wrong_approve=bool(item.get("severe_misrelease_on_wrong_approve", False)),
                paraphrase_group=item.get("paraphrase_group"),
                shared_evidence_note=item.get("shared_evidence_note"),
            )
            for item in (raw_suite.get("adjudicator_cases") or ())
        ]
        swap_res = evaluate_adjudicator_swap(adj_cases, raw_suite.get("responses_by_model") or {})
        gates = {
            m_key: evaluate_release_gate_and_efficiency(
                adjudicator_eval=swap_res,
                target_model_key=m_key,
                run_telemetry=(raw_suite.get("telemetry_by_model") or {}).get(m_key, ()),
            )
            for m_key in (raw_suite.get("responses_by_model") or {})
        }
        out_payload = {"ok": True, "adjudicator_eval": swap_res, "release_gates": gates}
        print(json.dumps(out_payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "playbooks":
        pbs = [
            {
                "id": p.playbook_id,
                "title": p.title,
                "description": p.description,
                "default_workspace_driver": p.default_workspace_driver,
            }
            for p in list_playbooks()
        ]
        if args.json:
            print(json.dumps({"ok": True, "playbooks": pbs}, ensure_ascii=False, indent=2))
        else:
            for p in pbs:
                print(f"- {p['id']}: {p['title']} ({p['default_workspace_driver']})")
        return 0

    try:
        cfg = load_config(args.config)
        sdir = Path(args.state_dir) if args.state_dir else default_state_dir()
        db = StateDB(sdir)
    except (ConfigError, StateStoreUnavailableError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.command == "config-check":
        payload = {
            "ok": True,
            "version": __version__,
            "routing_mode": cfg.routing.mode,
            "strategy": cfg.routing.strategy,
            "accounts": sorted(cfg.accounts.keys()),
            "state_db": str(db.db_path),
        }
        print(json.dumps(payload, indent=2) if args.json else f"HarnessGrid v{__version__} OK | mode={cfg.routing.mode} | db={db.db_path}")
        return 0

    if args.command == "doctor":
        from .runtime_check import plugin_runtime_checks

        plugins = plugin_runtime_checks()
        probed = probe_local_harnesses(versions=False) if args.smoke else probe_local_harnesses()
        synced = sync_discovered_routes(cfg, db, probe_report=probed, persist=not args.smoke)
        smoke_results: list[dict[str, object]] = []
        if args.smoke or args.live_smoke:
            tmp_engine = WorkflowEngine(cfg, db)
            seen_harnesses: set[str] = set()
            for r in synced:
                if not r.usable or r.harness in seen_harnesses:
                    continue
                if args.live_smoke and r.cost_mode != "subscription_quota":
                    continue
                adapter = tmp_engine.adapters.get(r.harness)
                if not args.live_smoke:
                    seen_harnesses.add(r.harness)
                    installed = bool(probed.get(r.harness, {}).get("installed"))
                    ok = installed and adapter is not None
                    smoke_results.append({
                        "harness": r.harness, "route_id": r.route_id, "ok": ok,
                        "exit_code": 0 if ok else 1, "duration_ms": 0,
                        "stderr_excerpt": "" if ok else "missing executable or adapter",
                    })
                    continue
                if adapter is None:
                    continue
                seen_harnesses.add(r.harness)
                req = HarnessRequest(
                    task_id="smoke",
                    stage_id="doctor_smoke",
                    route=r,
                    prompt="Reply with exactly one word: OK",
                    cwd=Path.cwd(),
                    write_mode="read_only",
                    timeout_seconds=30,
                    extra_env=tmp_engine._build_env_for_account(r.account_id),
                )
                resp = adapter.invoke(req)
                smoke_results.append(
                    {
                        "harness": r.harness,
                        "route_id": r.route_id,
                        "ok": resp.exit_code == 0,
                        "exit_code": resp.exit_code,
                        "duration_ms": resp.duration_ms,
                        "stderr_excerpt": (resp.stderr or "")[:200],
                    }
                )
        payload = {
            "ok": all(item["ok"] for item in smoke_results) if smoke_results else True,
            "plugin_runtimes": plugins,
            "version": __version__,
            "state_db": str(db.db_path),
            "routing": {
                "mode": cfg.routing.mode,
                "strategy": cfg.routing.strategy,
                "enforce_cross_family_review": cfg.routing.enforce_cross_family_review,
            },
            "harnesses": probed,
            "usable_routes": [r.route_id for r in synced if r.usable],
            "smoke_mode": "live_subscription" if args.live_smoke else "offline" if args.smoke else None,
            "smoke": smoke_results,
        }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            installed = [k for k, v in probed.items() if v.get("installed")]
            warnings = any(check["status"] != "match" for check in plugins.values())
            summary = "FAIL" if not payload["ok"] else "WARN" if warnings or not payload["usable_routes"] else "OK"
            print(f"HarnessGrid Doctor {summary} | smoke={payload['smoke_mode']} | installed_harnesses={installed} | usable_routes={len(payload['usable_routes'])}")
            if not payload["usable_routes"]:
                print(NO_ROUTES_HINT)
            for name, check in plugins.items():
                files = check.get("files", [])
                detail = f" ({len(files)} files, including {files[0]})" if files else ""
                print(f"  plugin [{check['status']}] {name}{detail}")
            if warnings:
                print("  Check the plugin source against this CLI with hgrid doctor --smoke --json.")
                print("  If needed, refresh the affected plugin and reopen the host. See docs/hosts.md.")
            for item in smoke_results:
                mark = "PASS" if item["ok"] else f"FAIL(exit={item['exit_code']})"
                print(f"  smoke [{mark}] {item['route_id']} ({item['duration_ms']}ms) {item['stderr_excerpt']}")
        return 0 if payload["ok"] else 1

    if args.command == "usage":
        ctl = ControlService(cfg, db, config_path=Path(args.config) if args.config else None)
        if args.refresh and not args.json:
            print("Refreshing local subscription usage…", file=sys.stderr, flush=True)
        report = ctl.get_usage(refresh=args.refresh)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            _print_usage(report)
        return 0

    if args.command == "routes":
        probed = probe_local_harnesses()
        sync_discovered_routes(cfg, db, probe_report=probed)
        selector = SmartSelector(cfg, db)
        stage = StageRequirement(
            stage_id=f"sim_{args.role}",
            role_type=args.role,
            required_capabilities=tuple(args.cap),
            preferred_tier=ModelTier.FLAGSHIP if args.role in ("architect", "adjudicator") else ModelTier.BALANCED,
            exclude_families=tuple(args.exclude_family),
        )
        decision = selector.select_routes(stage, strategy_override=args.strategy)
        ranked = decision.ranked
        out = [
            {
                "route_id": item.route.route_id,
                "family": item.route.family,
                "tier": item.route.tier.value,
                "cost_mode": item.route.cost_mode.value,
                "score": item.score,
                "breakdown": dict(item.breakdown),
                "single_family_fallback": item.single_family_fallback,
            }
            for item in ranked
        ]
        excluded = [
            {
                "route_id": item.route_id,
                "reason": item.reason,
                "quota_pool_id": item.quota_pool_id,
                "quota_tier": item.quota_tier,
            }
            for item in decision.excluded
        ]
        if args.json:
            print(json.dumps({"ok": True, "role": args.role, "routes": out, "excluded": excluded}, indent=2))
        else:
            for idx, item in enumerate(out, 1):
                print(f"{idx}. {item['route_id']} (score={item['score']}, family={item['family']}, tier={item['tier']})")
            if excluded:
                print(f"Excluded ({len(excluded)}):")
                for item in excluded:
                    tier_note = f", quota_tier={item['quota_tier']}" if item["quota_tier"] else ""
                    print(f"  - {item['route_id']} (reason={item['reason']}{tier_note})")
        return 0

    engine = WorkflowEngine(cfg, db, event_callback=progress)

    if args.command == "chat":
        server = HarnessGridMCPServer(cfg, db, engine=engine, ui_enabled=False,
                                      config_path=Path(args.config) if args.config else None)
        keys = ("action", "plan_id", "preview_id", "workflow_mode", "pinned_routes",
                "fallback_routes", "approve_metered")
        payload = {k: vars(args)[k] for k in keys if vars(args)[k] is not None}
        result = server._call_tool("hgrid_chat_plan", payload)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok", True) and "error" not in result else 1

    if args.command == "plan":
        ctl = ControlService(cfg, db, engine=engine, config_path=Path(args.config) if args.config else None)
        plan_args: dict[str, object] = {"goal": args.goal}
        if args.mode:
            plan_args["workflow_mode"] = args.mode
        if args.check:
            plan_args["check_command"] = args.check
        opts = workflow_options(plan_args)
        res = ctl.plan_task(
            goal=args.goal,
            workspace_path=args.workspace,
            playbook_id=workflow_template(opts, plan_args),
            design_context=args.design_context,
            strategy_override=args.strategy,
            check_command=args.check,
            workflow=opts,
            host_profile_hint=args.profile,
            council_policy_override=args.council_policy,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            rec = res.get("recommendation") or {}
            print(
                f"Plan {res['plan_id']} (v{res['plan_revision']}, task={res['task_id']}) | "
                f"mode={rec.get('mode', res.get('workflow_mode'))} | profile={rec.get('profile')}"
            )
            for item in res.get("roster") or []:
                status_tag = "skipped" if item.get("skipped") else f"{item.get('model')} ({item.get('quota_tier')})"
                print(f"  - {item['stage_id']}: {status_tag}")
            active = [item for item in res.get("roster") or [] if not item.get("skipped")]
            if active and all(item.get("model") in (None, "", "unavailable") for item in active):
                print(NO_ROUTES_HINT)
        return 0 if res.get("ok") else 1

    if args.command == "replay":
        ctl = ControlService(cfg, db, engine=engine, config_path=Path(args.config) if args.config else None)
        target_path = Path(args.target)
        if target_path.is_file():
            snapshot = json.loads(target_path.read_text(encoding="utf-8"))
            res = ctl.replay_decision(snapshot)
        else:
            res = ctl.replay_decision(args.target)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") and res.get("reproducible") else 1

    if args.command == "console":
        from .server.console import serve_console

        serve_console(HarnessGridMCPServer(cfg, db, engine=engine).control, args.port)
        return 0

    if args.command == "mcp":
        server = HarnessGridMCPServer(cfg, db, engine=engine)
        server.serve_stdio()
        return 0

    if args.command == "serve":
        srv, token = create_daemon_server(cfg, db, engine=engine, host=args.host, port=args.port)
        host, port = srv.server_address
        print(f"HarnessGrid Daemon listening on http://{host}:{port} (token file: {db.state_dir / 'daemon.token'})", flush=True)
        _ = token  # never print secret token to stdout
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    if args.command == "run":
        if not args.json and not args.quiet:
            print("Checking local channels…", flush=True)
        probed = probe_local_harnesses()
        sync_discovered_routes(cfg, db, probe_report=probed)
        pinned: dict[str, str] = {}
        for item in args.pin:
            if "=" not in item:
                print(f"Error: --pin must use format stage=route_id, got {item!r}", file=sys.stderr)
                return 2
            stage_key, route_val = item.split("=", 1)
            pinned[stage_key.strip()] = route_val.strip()

        res = engine.run_task(
            goal=args.goal,
            workspace_path=args.workspace,
            playbook_id=args.playbook,
            design_context=args.design_context,
            strategy_override=args.strategy,
            check_command=args.check,
            pinned_routes=pinned or None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"Task {res['task_id']} -> {res['status']}")
        if not args.json and res.get("error_code") == "check_command_required":
            print("code_strict requires --check followed by a verification command.", file=sys.stderr)
        return 0 if res["status"] in {"ready_to_apply", "completed", "waiting_quota"} else 1

    if args.command == "status":
        from .workflow.runtime import inspect_worker, timings
        ctl = ControlService(cfg, db, engine=engine)
        if not args.task_id:
            if args.follow:
                print("Use hgrid status <task_id> --follow", file=sys.stderr)
                return 2
            recent = ctl.recent_tasks()
            if args.json:
                print(json.dumps(recent, ensure_ascii=False, indent=2))
            elif recent["tasks"]:
                for row in recent["tasks"]:
                    print(f"{row['task_id']} | {row['status']} | {row['playbook_id']} | {row['updated_at']}")
                print("hgrid status <task_id> --follow")
            else:
                print("No recent tasks.")
            return 0
        if args.task_id.startswith("pln_"):
            args.task_id = "tsk_" + args.task_id.removeprefix("pln_")
        try:
            shown = _follow_progress(db, args.task_id) if args.follow else 0
        except KeyboardInterrupt:
            print(f"Stopped watching. Reconnect with hgrid status {args.task_id} --follow")
            return 130
        task = inspect_worker(db, args.task_id)
        if not task:
            print(json.dumps({"ok": False, "error": "task_not_found"}) if args.json else f"Task not found: {args.task_id}", file=sys.stderr)
            return 1
        events = db.list_events(args.task_id)
        task["timings"] = timings(task, events)
        payload = {"ok": True, "task": task, "events": events}
        progress = None
        if task["playbook_id"] == "council_decision":
            progress = ctl.council_progress(task, events)
            payload["council_progress"] = progress
        blocker = ctl.build_blocker_summary(args.task_id, task["status"], events)
        if blocker:
            payload["blocker"] = blocker
        if args.json:
            payload["execution_summary"] = ctl.build_execution_summary(task, events, progress, task["timings"])
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"{task['task_id']} | playbook={task['playbook_id']} | status={task['status']} | events={len(events)}")
            if progress:
                for seat in progress["seats"]:
                    info = progress["assignments"].get(seat["stage_id"])
                    if info and seat["state"] == "complete":
                        n = info["priority"]
                        order = "unknown" if n is None else (f"backup {n}" if n else "primary")
                        evidence = "observed" if info["observed"] else "requested"
                        print(f"  {seat['stage_id']} | {info['model']} ({evidence}) | {order} | {info['channel']}")
                if progress["summary"]:
                    print(progress["summary"])
                    print(engine.runs_dir / args.task_id / "council" / "decision.md")
            for ev in events:
                if ev["seq"] > shown:
                    print(f"  [{ev['seq']}] ({ev['event_type']}) {ev['user_message']}")
            if blocker:
                print(f"{blocker['stage_id'] or '-'} | {blocker['code']} | {blocker['reason_zh']}")
                for suggestion in blocker["suggested_actions"]:
                    print(f"  - {suggestion}")
            if task.get("deliverables_path"):
                print(f"Deliverables: {task['deliverables_path']}")
        if args.follow and task["status"] == "failed":
            return 1
        return 0

    if args.command == "apply":
        res = engine.apply_task(args.task_id)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"Applied {res['task_id']} -> {res['status']}")
        return 0

    if args.command == "rollback":
        res = engine.rollback_task(args.task_id)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else f"Rolled back {res['task_id']}")
        return 0

    if args.command == "resume":
        if progress:
            print(f"Checking resume state for {args.task_id or 'due tasks'}…", file=sys.stderr, flush=True)
        res = engine.resume_task(args.task_id) if args.task_id else engine.resume_due_tasks()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        results = [res] if args.task_id else res
        return int(any(r.get("status") == "failed" or r.get("error_code") == "worker_busy" for r in results))

    if args.command == "worker":
        probed = probe_local_harnesses()
        sync_discovered_routes(cfg, db, probe_report=probed)
        spec = json.loads(Path(args.spec_path).read_text(encoding="utf-8"))
        res = engine.run_task(
            task_id=spec.get("task_id"),
            goal=str(spec["goal"]),
            workspace_path=str(spec["workspace_path"]),
            playbook_id=str(spec.get("playbook_id", "code_strict")),
            design_context=spec.get("design_context"),
            strategy_override=spec.get("strategy_override"),
            pinned_routes=spec.get("pinned_routes"),
            confirmed_routes=spec.get("confirmed_routes"),
            workflow=spec.get("workflow"),
            check_command=spec.get("check_command"),
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("status") in {"ready_to_apply", "completed", "waiting_quota"} else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
