# Contributing to HarnessGrid

Start with a small reproducible case. Use synthetic projects, mock providers and secret references. Remove user names, tokens, prompts, internal URLs and personal paths from logs and screenshots.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install build
PYTHONPATH=src python -m unittest discover -s tests -v
python -m build
python scripts/check_wheel.py dist/harnessgrid-0.2.2rc1-py3-none-any.whl
```

For a CLI adapter, implement the contract in `src/harnessgrid/harnesses`, register it in `default_adapter_registry`, and add discovery and mock tests. Demonstrate offline discovery, success, 429, invalid output and billing behavior. Keep playbooks capability-based in `src/harnessgrid/workflow/templates`. Core runtime code must use the Python standard library. Never infer an observed model from a request.

For UI changes, run `PYTHONPATH=src python scripts/preview_card.py`, record the expected result and check both languages. In a pull request include scope, reproduction, tests, data exposure and rollback steps. Report sensitive issues privately using [SECURITY.md](SECURITY.md).

中文贡献者可直接用中文描述问题和提交说明。请附最小复现、验证命令、预期和实际结果。禁止使用真实凭证或个人项目作为测试夹具。
