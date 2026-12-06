"""Command-line interface bootstrap for HarnessGrid (`harnessgrid` / `hgrid`).

M1 implements `version` and `config-check` foundation; M2-M4 extend subcommands
(`doctor`, `routes`, `run`, `demo`, `serve`, `mcp`, `connect`, `apply`, `rollback`).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import ConfigError, default_state_dir, load_config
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

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    if args.command == "config-check":
        try:
            cfg = load_config(args.config)
            sdir = Path(args.state_dir) if args.state_dir else default_state_dir()
            db = StateDB(sdir)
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
        except (ConfigError, StateStoreUnavailableError) as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 2

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
