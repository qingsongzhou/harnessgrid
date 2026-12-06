"""Command-line interface for HarnessGrid (`harnessgrid` / `hgrid`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import ConfigError, default_state_dir, load_config
from .contracts import ModelTier, StageRequirement
from .router.discovery import probe_local_harnesses, sync_discovered_routes
from .router.selector import SmartSelector
from .router.state_db import StateDB, StateStoreUnavailableError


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
    p_check.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_doc = sub.add_parser("doctor", help="Probe local harnesses, state ledger, and active route pool")
    p_doc.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    p_routes = sub.add_parser("routes", help="List and simulate autonomous route ranking for a stage")
    p_routes.add_argument("--role", default="implementer", choices=["architect", "implementer", "verifier"])
    p_routes.add_argument("--cap", action="append", default=[], help="Required capability tag (repeatable)")
    p_routes.add_argument("--exclude-family", action="append", default=[], help="Family to exclude for review")
    p_routes.add_argument("--strategy", default=None, help="Override routing strategy")
    p_routes.add_argument("--json", action="store_true", help="Emit machine-readable JSON")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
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
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"HarnessGrid v{__version__} OK | mode={cfg.routing.mode} | db={db.db_path}")
        return 0

    if args.command == "doctor":
        probed = probe_local_harnesses()
        synced = sync_discovered_routes(cfg, db, probe_report=probed)
        payload = {
            "ok": True,
            "version": __version__,
            "state_db": str(db.db_path),
            "routing": {
                "mode": cfg.routing.mode,
                "strategy": cfg.routing.strategy,
                "enforce_cross_family_review": cfg.routing.enforce_cross_family_review,
            },
            "harnesses": probed,
            "usable_routes": [r.route_id for r in synced if r.usable],
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            installed = [k for k, v in probed.items() if v.get("installed")]
            print(f"HarnessGrid Doctor OK | installed_harnesses={installed} | usable_routes={len(payload['usable_routes'])}")
        return 0

    if args.command == "routes":
        probed = probe_local_harnesses()
        sync_discovered_routes(cfg, db, probe_report=probed)
        selector = SmartSelector(cfg, db)
        stage = StageRequirement(
            stage_id=f"sim_{args.role}",
            role_type=args.role,
            required_capabilities=tuple(args.cap),
            preferred_tier=ModelTier.FLAGSHIP if args.role == "architect" else ModelTier.BALANCED,
            exclude_families=tuple(args.exclude_family),
        )
        ranked = selector.rank_routes(stage, strategy_override=args.strategy)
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
        if args.json:
            print(json.dumps({"ok": True, "role": args.role, "routes": out}, indent=2))
        else:
            for idx, item in enumerate(out, 1):
                print(f"{idx}. {item['route_id']} (score={item['score']}, family={item['family']}, tier={item['tier']})")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
