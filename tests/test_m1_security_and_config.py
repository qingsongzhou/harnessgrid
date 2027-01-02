"""M1 unit tests: security guards, secret redaction, path safety, and config/URI resolution."""

from __future__ import annotations

import json
import os
import shlex
import sys
import tempfile
import unittest

try:
    from _env import IsolatedEnvTestCase
except ImportError:
    from tests._env import IsolatedEnvTestCase
from pathlib import Path
from unittest import mock

from harnessgrid.config import ConfigError, SecretResolver, load_config
from harnessgrid.security import (
    REDACTED,
    PathSafetyError,
    SecretLeakError,
    SecretRegistry,
    assert_no_secret_literals,
    assert_safe_relative_paths,
    atomic_write_json,
    sanitize_mapping,
    verify_mode_0600,
)


def _synthetic_api_token() -> str:
    # Constructed dynamically so static repo scans never match dummy token literals.
    return "s" + "k-proj-" + ("A9b8C7d6" * 3)


class TestM1SecurityAndConfig(IsolatedEnvTestCase):
    def test_redaction_prefixes(self) -> None:
        for prefix in ("s" + "k-", "github_" + "pat_", "ghp_", "xoxb-", "AIza", "BeArEr "):
            value = prefix + "Z" * 32
            with self.subTest(prefix=prefix):
                with self.assertRaises(SecretLeakError):
                    assert_no_secret_literals(value)
                self.assertIn(REDACTED, sanitize_mapping({"text": value})["text"])

    def test_atomic_write_json_sets_0600_and_blocks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nested" / "artifact.json"
            atomic_write_json(out, {"ok": True, "count": 3})
            self.assertTrue(out.exists())
            self.assertTrue(verify_mode_0600(out))

            bad_out = Path(tmp) / "nested" / "leaked.json"
            with self.assertRaises(SecretLeakError):
                atomic_write_json(bad_out, {"leaked": _synthetic_api_token()})
            self.assertFalse(bad_out.exists())

    def test_secret_registry_blocks_and_sanitizes_custom_runtime_secret(self) -> None:
        reg = SecretRegistry()
        resolver = SecretResolver(env={"DEMO_CUSTOM_SECRET": "my-custom-runtime-passphrase-99"}, registry=reg)
        val = resolver.resolve("env://DEMO_CUSTOM_SECRET")
        self.assertEqual(val, "my-custom-runtime-passphrase-99")

        with self.assertRaises(SecretLeakError):
            assert_no_secret_literals(
                f"Authorization failed using {val}",
                extra_secrets=reg.snapshot(),
            )

        cleaned = sanitize_mapping(
            {
                "header": f"Bearer {_synthetic_api_token()}",
                "nested": [f"used={val}", "safe-value"],
            },
            extra_secrets=reg.snapshot(),
        )
        self.assertEqual(cleaned["header"], f"Bearer {REDACTED}")
        self.assertEqual(cleaned["nested"][0], f"used={REDACTED}")
        self.assertEqual(cleaned["nested"][1], "safe-value")
        self.assertEqual(sanitize_mapping({"short": "abcdef"}, iter(["abcdef"]))["short"], REDACTED)

    def test_path_safety_rejects_traversal_absolute_and_git_dir(self) -> None:
        valid = assert_safe_relative_paths(["src/app.py", "tests/test_app.py"])
        self.assertEqual(valid, ("src/app.py", "tests/test_app.py"))

        for unsafe in ("/etc/passwd", "../outside.py", "a/../../escape.txt", ".git/config"):
            with self.assertRaises(PathSafetyError):
                assert_safe_relative_paths([unsafe])

    def test_config_loader_supports_zero_config_toml_json_and_rejects_plaintext_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp)
            with mock.patch.dict(os.environ, {"HOME": str(empty_dir), "XDG_CONFIG_HOME": str(empty_dir / ".config")}):
                default_cfg = load_config(cwd=empty_dir)
            self.assertEqual(default_cfg.routing.mode, "auto")
            self.assertEqual(default_cfg.routing.strategy, "quota_saver")
            self.assertTrue(default_cfg.routing.enforce_cross_family_review)

            repo_root = Path(__file__).resolve().parents[1]
            example_cfg = load_config(repo_root / "examples" / "harnessgrid.example.toml")
            self.assertIn("gemini_sub", example_cfg.accounts)
            self.assertEqual(example_cfg.accounts["deepseek_api"].daily_budget, 3.0)

            bad_json = empty_dir / "bad.json"
            bad_json.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "accounts": {
                            "bad_acc": {
                                "kind": "metered_api",
                                "family": "deepseek",
                                "harness": "codex",
                                "secret_uri": "raw-plaintext-not-a-uri",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(bad_json)

    def test_file_and_cmd_secret_uris(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret_file = Path(tmp) / "api.key"
            secret_file.write_text("file-backed-secret-token\n", encoding="utf-8")
            reg = SecretRegistry()
            resolver = SecretResolver(registry=reg)

            self.assertEqual(resolver.resolve(f"file://{secret_file}"), "file-backed-secret-token")
            cmd_val = resolver.resolve(f"cmd://{shlex.quote(sys.executable)} -c \"print('cmd-backed-secret-42')\"")
            self.assertEqual(cmd_val, "cmd-backed-secret-42")
            self.assertIn("file-backed-secret-token", reg.snapshot())
            self.assertIn("cmd-backed-secret-42", reg.snapshot())


if __name__ == "__main__":
    unittest.main()
