# HarnessGrid

### 把手头的 AI 排个班，一起帮你做决定、把事做完。

你可能同时装了 **Codex、Antigravity、Claude、Grok 或 DeepSeek Harness**，但平时只能在几个窗口之间来回复制粘贴、反复交代背景。

HarnessGrid 帮你把这些 AI 组织成一支听你指挥的小团队：**有人出主意、有人动手干活、有人负责挑错，还能按你的习惯自定义流程、给每个环节挑最顺手的模型**。一切都在你熟悉的桌面工具（如 Codex、Antigravity）里点一张「排班卡」就能安排——**谁上场、怎么做、能不能动用按量付费渠道，全由你拍板。**

[English](README.md) · [它能帮你做什么](#它能帮你做什么) · [如何使用](#如何使用) · [3 分钟上手](#3-分钟上手) · [常见问题](#常见问题) · [桌面安装](docs/hosts.md)

> 🚧 **当前处于 Alpha 阶段（0.2.2rc1）**：建议先用免密钥的本地模拟模式体验，或在非核心项目上试用。

![在排班卡中自由选择协作模式、各环节渠道/模型与替补顺序](docs/plan-zh.png)

## 它能帮你做什么

| 场景 | 以前怎么做 | 用了 HarnessGrid |
|---|---|---|
| 🧑‍⚖️ **并行决策（Council）**<br>拿不准主意，想多听几家意见 | 把同一个问题复制给 3 个 AI，自己肉眼对比谁说得对 | 2–3 个 AI **背对背独立思考**，再由汇总席梳理共识、分歧与遗漏风险；哪个 AI 没交出有效意见也会如实标出 |
| 🤝 **接力实现（Relay）**<br>复杂任务想分工协作、有人把关 | 让同一个 AI 既定方案又动手改文件还自己检查，容易盲目自信 | 一个 AI 定方案，一个在**独立副本**里实现并跑测试，再换**另一家 AI 交叉验收**；你看完满意再合并，不满意一键撤回 |
| 🧩 **自定义流程（Custom）**<br>想按自己的套路组合步骤与模型 | 每次都要手动一步步催不同 AI，流程无法沉淀复用 | 自由增删和排序环节，任选「同时进行」或「依次接力」；**每个环节都能单独指定渠道（订阅或按量）和具体模型**，还能保存成你的专属模板 |
| 🔄 **自动替补兜底**<br>做到一半额度用完或工具报错 | 换个 AI 窗口，把前因后果从头再讲一遍 | 按你事先排好的替补名单自动接手，**带着已保存的进度继续完成**；覆盖限流超额及常见模型不可用、CLI 启动故障 |

## 如何使用

不需要记复杂命令，日常使用只需要 **3 步**：

### 第 1 步：在聊天里像交代同事一样说出你的需求

在 Codex 或 Antigravity 中直接 `@HarnessGrid` 说出目标即可（写方案、做评审、查资料、改代码都可以）：

> `@HarnessGrid 帮我评估这个项目现在适不适合开源，指出最大的风险和改进建议。`

### 第 2 步：在弹出的「排班卡」里选模式、挑模型

HarnessGrid 会先弹出一张可视化排班卡（见顶部截图），**确认前不会消耗任何额度，也不会动你的文件**：

- **选协作方式**：一键切换 **并行决策**、**接力实现** 或 **自定义流程**（支持自由增删环节，并保存为「我的流程」下次复用）。
- **按环节挑渠道与模型**：点任意一张环节卡片，即可自由指定该环节用哪家渠道（如 Antigravity、Codex、Claude、Grok Build、DeepSeek Harness 等订阅或按量渠道）、具体哪个模型，以及排好 1–4 个替补顺序。
- **一键确认启动**：核对无误后点击「确认并开始」，各 AI 自动分工协作，进度实时可见。

### 第 3 步：直接拿回结构化结论，满意再采纳

运行结束后，结论会直接汇总在同一张结果卡里（见下图）：

- **决策/调研类任务**：清晰呈现各方共识、关键分歧、缺失席位提示和可执行建议，并可一键「交给接力实现」进入下一步。
- **代码/文件类任务**：所有改动都先落在独立副本里，你预览差异满意后点「采纳」才合入主目录，随时可一键回滚。

![查看汇总后的共识、分歧、缺失席位提示与下一步行动](docs/result-zh.png)

*注：以上排班与结果界面均可通过本地模拟模式直接体验，无需配置任何真实 API Key。*

## 适合谁（以及不适合谁）

- ✅ **同时在用多个 AI 工具或渠道的人**（如 Codex、Antigravity、Claude、Grok Build、DeepSeek Harness 等），想把它们串起来互相补位、交叉把关
- ✅ **希望按环节精挑模型、搭建可复用工作流**的创作者、研究者与开发者
- 💡 **只想先体验一下界面和流程？** 无需多份订阅，直接跑下方的「免密钥模拟体验」即可
- ❌ **想要完全无人值守、不经确认就自动改文件或刷卡花钱的机器人**：HarnessGrid 坚持「你确认才执行」，不为全自动黑盒场景设计

## 常见问题

- **会不会偷偷花钱？** 默认只使用你已有的订阅渠道；**只有你在排班卡上主动选择了「按量计费」渠道**（如 DeepSeek Harness 按量 API）并确认启动，才会产生按量费用。
- **我的数据会发到哪里？** HarnessGrid 在你本机调度任务，本身不收集或上传任何数据；你的提问、相关文件和阶段成果只会发给**你在卡片上选定的 AI 服务商**。
- **不懂编程也能用吗？** 做方案评审、资料对比、头脑风暴这类「并行决策」或「自定义文档流程」，全程用日常中文提问即可。首次安装需要本机有 Python 与 Git，推荐直接用下方「交给你的 AI 助手代装」。
- **HarnessGrid 自带免费 AI 额度吗？ / 多个 AI 意见一致就一定对吗？** 它本身是本地协作调度工具，真实任务调用你自己的 AI 账号/渠道；多 AI 交叉评审能大幅减少盲区，但仍可能存在共同盲点，关键决策请人工把关。

## 3 分钟上手

### 方式一：复制一句话，交给你的 AI 助手代装（推荐新人）

用 Codex、Antigravity 或 Claude Code 打开下载好的源码目录，复制下面这段话发给它即可（想自己装也可以参考 [Codex](docs/hosts.md#codex) 或 [Antigravity](docs/hosts.md#antigravity) 指南）：

> 请从当前源码目录安装 HarnessGrid。先读 README.zh-CN.md 和 docs/hosts.md，检查 Git 和 Python 3.11–3.14，运行 `python3 install.py` 并跑通两个离线演示。如果不确定我要接入哪个桌面应用，先问我。检查已有插件和 MCP 配置，列出拟改动项，等我确认后再接入插件。保留原配置，不读取密钥、不调用真实模型、不开启付费渠道。最后告诉我版本、演示结果、如何在新对话打开排班卡，以及如何卸载。

### 方式二：终端一条命令安装

在 GitHub 点击 **Code → Download ZIP** 解压，在含 `install.py` 的目录打开终端（需已安装 Python 3.11+ 和 Git），**只选一行运行**：

```bash
python3 install.py               # 只装命令行工具，离线可用
python3 install.py codex         # 同时接入 Codex，需要 Codex CLI
python3 install.py antigravity   # 同时接入 Antigravity
```

运行 `~/.local/bin/hgrid demo --council` 可看一次模拟评审，无需密钥。装了插件请重启应用并新建对话，按[首次运行指南](docs/hosts.md)打开排班卡。重复安装会复用已有 CLI，不自动升级。

### 方式三：免安装本地模拟体验（零门槛试玩）

只需 Python 3.11–3.14，在解压后的源码目录运行：

```bash
PYTHONPATH=src python3 scripts/preview_card.py
```

打开终端打印的本机网址，点击 A 席，依次添加 **Standby** 和 **Rescue** 两个候补，再点击「确认并开始」即可复现顶部和上方的两张截图效果。按 `Ctrl+C` 关闭预览。

<details>
<summary>🔧 进阶安装（pip、离线安装包与环境要求）</summary>

- **运行环境**：Python 3.11–3.14 · Git · 目标平台为 macOS 和 Linux · 核心运行时仅依赖 Python 标准库（零第三方依赖）

在包含 `pyproject.toml` 的目录打开终端（源码安装可能联网获取构建工具；两个演示都在临时 Git 仓库中运行，使用模拟模型，无需 API Key）：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
hgrid demo
hgrid demo --council
```

**离线安装**：GitHub 源码 ZIP 不含 wheel。如已另行取得可信 wheel，放在 `pyproject.toml` 同级目录，将安装命令替换为 `python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc1-py3-none-any.whl`。

| 你能验证什么 | 观察结果 |
| --- | --- |
| 主模型限额后自动接力 | 连续模拟两次 429，下一位候补收到上一步的设计成果。终端显示 `Failovers: 2` |
| 一个模型写代码，另一个验收 | 真实单测发现折扣算法错误，修复后由另一个模拟模型验收。显示 `Verdict: PASS` 和 `Rollback verified: True` |
| 多模型评估开源准备 | 一席返回空白，只有两份报告进入综合。显示 `2/3 valid reviews` |

可使用 `asciinema play docs/demo.cast` [回放终端演示](docs/demo.cast)。

</details>

## 接入自己的 AI 与进阶用法

先用不含私密信息的练习项目，通过已安装的 CLI 登录。以下命令只做本地只读检查，不会发送测试提示词：

```bash
hgrid --version
hgrid playbooks
hgrid doctor --json
hgrid routes --role verifier
```

| 从哪里发起 | 可以调用什么 |
| --- | --- |
| Codex 本地插件、Antigravity 插件、其他兼容宿主中的 `hgrid mcp` | 本机已登录的 Codex、Antigravity、Claude Code、Grok Build、DeepSeek Harness（`dsh`）等 CLI |
| 终端 `hgrid run` | 当前配置中的可用渠道（该命令直接执行，不弹确认卡） |

> 发现本地 CLI 不代表拥有可用额度；模型核实能力、账号权限与卡片支持程度因渠道而异，跨家族评审取决于实际排班。详见[验证范围](docs/release.md)。

### 内部工作流与结果管理

- **并行决策（`council_decision`）**：支持 2 席或 3 席独立评审，至少 2 份有效报告才进入汇总；自动过滤空白和常见开场白，事实仍需人工核实。
- **接力实现细分模板**：`code_strict`（要求干净的 Git 仓库与明确检查命令 `--check` / `check_command`）、`app_builder`（可在指定目录初始化 Git）、`research_ops`（复制目录后起草与核查）。
- **免确认快捷直启**：在交互式宿主中，显式 `@HarnessGrid` 任务默认先弹排班卡；仅当你明确说“按默认配置执行”时才直接启动订阅工作流并展示进度。
- **CLI 状态与回滚**：`hgrid status TASK_ID` 查看状态，`hgrid apply TASK_ID` 采纳改动，`hgrid rollback TASK_ID` 一键回滚，`hgrid resume TASK_ID` 恢复等待中的任务。参考[配置样例](examples/harnessgrid.example.toml)，`hgrid doctor --smoke` 会并发发送真实探活提示词。

### 全局设置

点击左侧插件入口、或在排班卡/任务卡上点击「⚙ 全局配置」，即可打开全局控制台（也可运行 `hgrid console` 打开终端打印的带一次性随机 token 的本机地址，按 `Ctrl+C` 停止）。

- **默认排班**：通过「并行决策」与「接力实现」双 Tab 分别配置默认渠道、主模型与替补顺位。
- **算力与额度**：点击渠道旁的「同步模型」即可实时探测本地 CLI 当前真实可用的模型并自动剔除已下线旧模型；点击「健康探活 (仅订阅)」可并发检查各订阅线路连通性并标注异常原因。

## 费用、安全与卸载

- **费用与数据边界**：AI 服务商可能收到你的提示词、上一步阶段成果及相关项目文件，请提前确认所选订阅或 API 的使用条款。工作区隔离（Git worktree / 文件夹沙盒）保护主目录不被直接改写，但子进程仍具备当前系统账号权限。详见[安全说明](SECURITY.md)。
- **干净卸载**：先按[桌面安装指南](docs/hosts.md)移除插件与一键安装的 CLI；仅 pip 安装用户执行 `python -m pip uninstall harnessgrid`。本地配置、任务记录与备份会保留供你检查。

[验收清单](docs/release.md) · [参与贡献](CONTRIBUTING.md) · 采用 [Apache-2.0](LICENSE) 许可证。
