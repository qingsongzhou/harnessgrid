# HarnessGrid

**把你已有的 AI 订阅，变成一支协同工作的团队。**

自由组合 Codex、Claude、Gemini 等多个 AI，独立评审、自动接力、隔离写码与跨模型验收，全程在你熟悉的工具中完成任务。

[English](README.md) · [桌面安装](docs/hosts.md) · [验收清单](docs/release.md) · [参与贡献](CONTRIBUTING.md)

**0.2.2rc1 · Alpha** · Python 3.11–3.14 · Git · 目标平台为 macOS 和 Linux · 核心运行时仅依赖 Python 标准库 · [让 Agent 帮你装](#交给你的-agent-安装)

## 它解决什么问题

如果你手里已有两份及以上 AI 订阅，经常在不同窗口之间搬运上下文，HarnessGrid 把三个高频场景收拢到同一套协作流程里：

- **主模型限额，候补按约定自动接力** —— 做完设计或写到一半遇到额度上限，系统按你确认的订阅替补顺序把已保存的阶段成果交给下一位接着干，不重新解释，也不未经授权转付费 API。
- **多个 AI 独立评审重要决策（`council_decision`）** —— 派出两席或三席互不可见的独立评审，再由综合席汇总共识、保留分歧并标出缺失视角。
- **隔离写码 + 另一模型独立验收（`code_strict` / `app_builder` / `research_ops`）** —— 在独立 Git Worktree 或文件夹沙盒中实现并跑自动测试，由另一模型家族独立复核差异；满意一键采纳，随时一键回滚。

## 一条命令安装

下载可信的源码 ZIP，解压后在含 `install.py` 的目录打开终端。确认已安装 Python 3.11+ 和 Git，**只选一行运行**。

```bash
python3 install.py               # 只装命令行工具，离线可用
python3 install.py codex         # 同时接入 Codex，需要 Codex CLI
python3 install.py antigravity   # 同时接入 Antigravity
```

运行 `~/.local/bin/hgrid demo --council` 看一次模拟评审，无需密钥。装了插件请重启应用并新建对话，按[首次运行指南](docs/hosts.md)打开排班卡。重复安装复用已有 CLI，不自动升级。已安装可跳过下方 pip 步骤。

## 插件长什么样

**第一步，选谁来评。** 以评估项目能否开源为例，点击 A、B、C 席选择模型和替补，D 席负责汇总。想减少用量，可以点「轻量省流」改为两席评审。核对计费方式后再点「确认排班并执行」。

![排班卡展示三席独立评审、A 席替补和 D 席汇总](docs/plan-zh.png)

**第二步，看哪些意见被采纳。** 这次 A 席连续两次遇到限额，由第二替补 Rescue 完成。C 席交了空白报告，所以 D 只汇总了两份有效意见，并指出还缺用户体验评审。

![结论卡显示收到两份有效评审，并标出 C 席缺失](docs/result-zh.png)

以上是插件共用卡片的浏览器截图，使用模拟模型。**免安装体验**只需要 Python 3.11–3.14。在 GitHub 点击 **Code → Download ZIP**，解压后进入含 `pyproject.toml` 的目录，运行下面这条命令。

```bash
PYTHONPATH=src python3 scripts/preview_card.py
```

打开终端打印的本机网址，点击 A 席，依次添加 **Standby** 和 **Rescue**，再确认排班即可复现。按 Ctrl+C 关闭预览。

## 交给你的 Agent 安装

用 Agent 打开可信的源码目录，复制下面这段话。想自己安装，也可以先按下一节装好命令行工具，再接入 [Codex](docs/hosts.md#codex) 或 [Antigravity](docs/hosts.md#antigravity)。

> 请从当前源码目录安装 HarnessGrid。先读 README.zh-CN.md 和 docs/hosts.md，检查 Git 和 Python 3.11–3.14，运行 `python3 install.py`并跑通两个离线演示。如果不确定我要接入哪个桌面应用，先问我。检查已有插件和 MCP 配置，列出拟改动项，等我确认后再接入插件。保留原配置，不读取密钥、不调用真实模型、不开启付费渠道。最后告诉我版本、演示结果、如何在新对话打开排班卡，以及如何卸载。

## 手动安装命令行工具

下载并解压源码，在包含 `pyproject.toml` 的目录打开终端。源码安装可能联网获取构建工具。两个演示都在临时 Git 仓库中运行，使用模拟模型，无需 API Key。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
hgrid demo
hgrid demo --council
```

**离线安装** · GitHub 源码 ZIP 不含 wheel。如果已另行取得可信的 wheel，把它放在 `pyproject.toml` 同级目录，将安装命令换成 `python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc1-py3-none-any.whl`。

| 你能验证什么 | 观察结果 |
| --- | --- |
| 主模型限额后自动接力 | 连续模拟两次 429，下一位候补收到上一步的设计成果。终端显示 `Failovers: 2` |
| 一个模型写代码，另一个验收 | 真实单测发现折扣算法错误，修复后由另一个模拟模型验收。显示 `Verdict: PASS` 和 `Rollback verified: True` |
| 多模型评估开源准备 | 一席返回空白，只有两份报告进入综合。显示 `2/3 valid reviews` |

使用 `asciinema play docs/demo.cast` [回放终端演示](docs/demo.cast)。

## 接入自己的 AI

先用不含私密信息的练习项目，通过已安装的 CLI 登录。检查可用渠道，不会发送测试提示词。

```bash
hgrid --version
hgrid playbooks
hgrid doctor --json
hgrid routes --role verifier
```

按[桌面安装指南](docs/hosts.md)接入插件。在新对话里输入 **“请用 HarnessGrid 的 council_decision 评估当前目录的开源发布准备，先展示排班，等我确认。”** 点击席位，选择渠道、主模型和订阅候补顺序。点确认后才会启动。候补用完会暂停，核对原因后再恢复。

| 从哪里发起 | 可以调用什么 |
| --- | --- |
| Codex 本地插件、Antigravity 插件、其他兼容宿主中的 `hgrid mcp` | 本机 Codex、Claude Code、Antigravity 等 CLI。Grok、DSH 通用命令依赖本机版本和配置 |
| 终端 `hgrid run` | 当前配置中的可用渠道。该命令直接执行，不弹确认卡 |

发现 CLI 不代表有额度。模型能否核实、账号权限、卡片支持程度因渠道而异。独立评审能否跨模型家族取决于实际排班。见[验证范围](docs/release.md)。

## 工作流和结果管理

- `council_decision` 支持两席或三席独立评审，至少两份有效报告才综合。过滤空白和常见开场白，事实仍需核实。
- 交互式 MCP 宿主默认一律先通过 `hgrid_plan` 展示排班卡并等待用户确认；免卡片直启（`hgrid_start_council`，仅订阅无替补）默认关闭，需显式设置环境变量 `HGRID_ALLOW_DIRECT_COUNCIL=1` 开启。聊天卡默认按需刷新，可手动开启实时进度。
- `code_strict` 要求干净的 Git 仓库和明确的检查命令（CLI 用 `--check`，MCP 用 `check_command`）。`app_builder` 可能在指定目录初始化 Git，`research_ops` 复制目录后起草和核查。
- 真实调用示例为 `hgrid run "评估发布清单" --playbook council_decision --workspace .`，会消耗额度。
- 用 `hgrid status TASK_ID` 查看状态。检查差异后用 `hgrid apply TASK_ID` 采纳。已采纳的任务可用 `hgrid rollback TASK_ID` 回滚，发生冲突先核对文件。等待中的任务用 `hgrid resume TASK_ID` 恢复。
- 参考[配置样例](examples/harnessgrid.example.toml)。用 `hgrid run --help` 查看指定路线和自动检查选项。`hgrid doctor --smoke` 会发送真实提示词。

### 全局设置

在支持 MCP Apps 的排班卡或任务卡点击「⚙ 全局设置」，可返回原卡片。也可运行 `hgrid console`，打开终端打印的带一次性随机 token 的本机地址。保持终端运行，按 Ctrl+C 停止，用 `--port` 更换端口。仅在可信的本机环境运行，勿泄露控制台链接中的 token。

在「算力与额度」选择 Codex 渠道的「同步模型」，勾选后保存。模型来自 `$CODEX_HOME/models_cache.json`（默认 `~/.codex/models_cache.json`），缓存不可用时使用内置候选。已配置的模型列表优先，新排班使用保存后的选择。

## 费用、数据和卸载

提供商可能收到提示词、上一步结果及项目文件。先确认订阅条款和授权范围。按量计费的主模型可能产生费用，预留额度是估算值。工作区隔离文件修改，子进程仍拥有本机账号权限。参阅[安全说明](SECURITY.md)。

先按[指南](docs/hosts.md)卸载插件，按同页说明移除一键安装的 CLI。仅 pip 安装用户执行 `python -m pip uninstall harnessgrid`。本地配置、任务记录、工作区和备份保留，供你检查处理。采用 [Apache-2.0](LICENSE) 许可证。
