# HarnessGrid

### 把手头的 AI 排个班，一起帮你做决定、把事做完。

手机、远程会话或不支持卡片的客户端可直接用文字排班。若桌面宿主显示已打开卡片，手机端却看不到，回复「改用文字」即可查看同一份排班。可以说「切换到议会」「修改第二席替补」「取消」或「确认执行」。说「按默认方案安排模型执行」即可直接使用符合条件的订阅排班。待执行任务确认模型组合一次即可。也可一次说「把 B 换成指定模型并执行」。只改排班不会启动，实际安排超出授权时才需补充确认，按量计费另需明确授权。

识别到手机端、卡片不可用或收到「看不到卡片」的反馈后，本对话后续排班沿用文字。说「切回插件模式」可恢复后续卡片，客户端不支持时会说明原因。切换不提交任务。宿主提供会话 ID 时偏好可跨重连保留，只保存标识的哈希和模式。缺少标识时服务端只记到当前连接结束，助手可依据对话上下文继续使用文字。手机经桌面代理且没有设备信号时，首次可能需要说「改用文字」。

没有插件但能访问本地 HarnessGrid 时，助手可通过 `hgrid plan` 和 `hgrid chat` 完成同一流程。两者都不可用时只能讨论草案，不会启动任务。

你可能同时装了 **Codex、Antigravity、Claude、Grok 或 DeepSeek Harness**，但平时只能在几个窗口之间来回复制粘贴、反复交代背景。

HarnessGrid 帮你把这些 AI 组织成一支听你指挥的小团队：**重要决定可以多方独立评审，复杂任务可以分段接力并交叉验收，还可以按自己的习惯自定义流程、为每个环节指定最顺手的渠道和模型**。在 **Codex、Antigravity** 中可直接用可视化「排班卡」交互，在 **DeepSeek Harness、Claude Code 或终端** 中也可通过通用 Skill / CLI 以纯自然语言全流程驱动——默认先确认排班再执行，也可以按你设定的默认规则直接启动。

[English](README.md) · [它能帮你做什么](#它能帮你做什么) · [如何使用](#如何使用) · [3 分钟上手](#3-分钟上手) · [常见问题](#常见问题) · [桌面安装](docs/hosts.md)

> 🚧 **当前处于 Alpha 阶段（0.2.2rc2）**：建议先用免密钥的本地模拟模式体验，或在非核心项目上试用。

## 它能帮你做什么

| 场景 | 以前怎么做 | 用了 HarnessGrid |
|---|---|---|
| 🧑‍⚖️ **并行决策（Council）**<br>拿不准主意，想多听几家意见 | 把同一个问题复制给 3 个 AI，自己肉眼对比谁说得对 | 2–3 个 AI **背对背独立分析**，再由汇总席梳理共识、分歧与遗漏风险；某个 AI 没交出有效意见也会如实标出 |
| 🤝 **接力实现（Relay）**<br>复杂任务想分工协作、有人把关 | 让同一个 AI 既定方案又动手改文件还自己检查，容易盲目自信 | 按阶段接力推进（如交互设计 → 架构设计 → 研发实现 → 测试验收），改动先落在**独立副本**并跑检查，再交由另一模型交叉核查，满意再采纳、随时可回滚 |
| 🧩 **自定义流程（Custom）**<br>想按自己的套路组合步骤与模型 | 每次都要手动一步步催不同 AI，流程无法沉淀复用 | 自由增删和排序环节，任选「同时进行」或「依次接力」；**每个环节都能单独指定渠道（订阅或按量）和具体模型**，还能保存为模板反复复用 |
| 🔄 **自动替补兜底**<br>做到一半额度用完或工具报错 | 换个 AI 窗口，把前因后果从头再讲一遍 | 按你事先排好的替补名单自动接手，**带着已保存的阶段成果继续完成**；覆盖限流超额、模型不可用及常见 CLI 启动故障 |

## 如何使用

不需要记复杂命令，日常使用只需要 **3 步**：

### 第 1 步：在聊天里像交代同事一样说出你的需求

在 Codex 或 Antigravity 中直接 `@HarnessGrid` 说出目标即可，不同任务会自动匹配最合适的协作方式：

- **重要方案拿主意（并行决策）**：
  > `@HarnessGrid 帮我评估这个项目现在适不适合开源，指出最大的风险和改进建议。`
- **多步骤做功能（接力实现）**：
  > `@HarnessGrid 给登录页加上验证码 60 秒倒计时和防重复提交功能，并补齐单元测试，用接力实现完成。`
- **免确认按默认规则直启（无人值守）**：
  > `@HarnessGrid 按默认配置执行：帮我整理本周仓库的变更风险清单。`（明确授权后，将按你在全局配置中预设的订阅排班直接启动执行，无需再手动点确认）

### 第 2 步：确认排班与各环节模型（支持两种方式）

#### 方式 A：可视化排班卡（Codex / Antigravity 插件已原生适配）

在已安装插件的 Codex 或 Antigravity 中，HarnessGrid 会先弹出一张可视化排班卡，**你点确认前不会消耗任何额度，也不会动你的文件**：

- **并行决策（Council）**：一键切换 2 人或 3 人独立评审 + 1 位汇总席，点击任意席位卡片即可换渠道、换模型或排好 1–4 个替补顺序；想省额度可点「⚡ 轻量省流」。

![并行决策排班卡：选择独立评审人数、各席位渠道/模型与替补顺序](docs/plan-zh.png)

- **接力实现（Relay）与自定义流程（Custom）**：点击上方「接力实现」或「自定义」标签，可以自由增删和调整环节顺序，**为每个环节单独指定渠道（如 Antigravity、Codex、Claude、Grok Build、DeepSeek Harness 等订阅或按量渠道）与具体模型**，还能输入名称「另存为自定义流程」，下次一键复用。

![接力实现排班卡：按顺序分工交接，可自由添加环节、为每一步指定模型并另存为自定义流程](docs/relay-zh.png)

*注：以上排班卡截图均可通过文末的本地模拟模式直接体验，无需配置任何真实 API Key。*

#### 方式 B：纯自然语言全流程（适用于 DeepSeek Harness、Claude Code、仅装 Skill 或纯终端）

如果你使用的工具**未安装可视化插件**（例如 DeepSeek Harness、Claude Code，或只安装了 CLI 与通用 Skill `hgrid connect --target skills`），对话中不会弹出排班卡，直接用自然语言说明每个阶段要用的渠道、模型与替补即可：

> `请用 HarnessGrid 接力实现登录页验证码倒计时：架构设计用 Antigravity 的 gemini-4-carbon，编码实现用 Codex 的 gpt-6.2-astra（替补用 DeepSeek Harness 本机配置模型 profile-default），验收用 Antigravity 的 gemini-4-neon。先列出文字排班方案等我确认，再执行。`

*注：`dsh --profile headless` 当前不提供 `--model` 参数，因此 DeepSeek Harness 渠道不支持逐阶段切换模型，始终使用本机 DSH 配置中的默认模型。*

Agent 会以文字方式列出排班、渠道和计费类型供你确认，随后调用 `hgrid` 完成全流程；如果需要图形界面统一调整全局默认排班或同步模型，也可以随时在终端运行 `hgrid console` 在本机浏览器打开控制台。

### 第 3 步：拿回结构化结果，按需采纳或继续推进

确认启动后，各 AI 按排班自动协作并实时汇报进度：

- **并行决策类任务**：汇总卡会清晰列出各方共识、主要分歧、如实标注的缺失席位以及下一步建议，支持一键「交给接力实现」直接进入落地。
- **接力实现类任务**：所有代码或文件改动都先在独立副本中完成并通过检查，你核对差异满意后点击「采纳」才合入主目录；若不满意可随时一键回滚。

## 适合谁

- ✅ **同时在用多个 AI 工具或渠道的人**（如 Codex、Antigravity、Claude、Grok Build、DeepSeek Harness 等），希望把它们组织起来互相补位、交叉把关
- ✅ **需要按环节精挑模型、沉淀可复用工作流**的创作者、研究者与开发者
- ✅ **既希望关键任务可控确认、又希望常规任务可按默认规则自动执行**的效率用户
- 💡 **只想先看看界面和流程？** 无需多份订阅，直接跑下方的「免安装本地模拟体验」即可

## 常见问题

- **哪些操作会消耗额度？** 离线演示和 `hgrid doctor --smoke` 不发送提示词。默认直启和 `hgrid doctor --live-smoke` 会消耗订阅额度。按量渠道需要在卡片或聊天中单独授权费用。授权后的按量连通性测试也可能收费。预算预留是估算值，实际费用以服务商账单为准。
- **支持无人值守自动执行吗？** 支持。只要在指令中明确说明“按默认配置执行”（或开启相应默认规则），HarnessGrid 就会按你在全局配置中预设的订阅排班直接启动执行，同时依然保留独立副本隔离与防越权护栏。
- **子 CLI 会跳过权限确认吗？Git worktree 等于操作系统沙箱吗？** 不等于。Git worktree 与目录副本只提供**文件编辑隔离**（保护主分支/原目录不被直接改写），**并非操作系统/内核/虚拟机沙箱**，子进程仍拥有当前宿主账号的系统权限。为了在非交互模式下运行，Antigravity（`agy`）会在写入阶段（`sandbox_write`）追加 `--dangerously-skip-permissions`，而 DeepSeek Harness（`dsh`）当前在所有调用阶段都会传入 `--approval-policy never`（不限于写入阶段）。切勿在宿主环境直接对不可信仓库或提示词执行写操作，请放在容器或虚拟机中运行；详见 [SECURITY.md](SECURITY.md)。
- **我的数据会发到哪里？** HarnessGrid 在你本机调度任务，本身不收集或上传任何遥测数据；你的提问、相关文件和阶段成果只会发送给**你在本轮任务中选定的 AI 服务商**。
- **不懂编程也能用吗？** 做方案评审、资料对比、内容撰写这类「并行决策」或「自定义文档流程」，全程用日常中文提问即可。首次安装需要本机具备 Python 与 Git，推荐直接用下方「交给你的 AI 助手代装」。
- **HarnessGrid 自带免费 AI 额度吗？ / 多个 AI 意见一致就一定对吗？** 它本身是本地协作调度工具，真实任务调用你自己的 AI 账号/渠道；多 AI 交叉评审能明显减少单一模型的盲区，但仍可能存在共同误判，关键决策请人工把关。

## 3 分钟上手

### 方式一：复制一句话，交给你的 AI 助手代装（推荐新人）

用 Codex、Antigravity 或 Claude Code 打开下载好的源码目录，复制下面这段话发给它即可（想自己装也可以参考 [Codex](docs/hosts.md#codex) 或 [Antigravity](docs/hosts.md#antigravity) 指南）：

> 请从当前源码目录安装 HarnessGrid。先读 README.zh-CN.md 和 docs/hosts.md，检查 Git 和 Python 3.11–3.14，运行 `python3 install.py` 并跑通两个离线演示。如果不确定我要接入哪个桌面应用，先问我。检查已有插件和 MCP 配置，列出拟改动项，等我确认后再接入插件。保留原配置，不读取密钥、不调用真实模型、不开启付费渠道。最后告诉我版本、演示结果、如何在新对话打开排班卡，以及如何卸载。

### 方式二：终端一条命令安装

在 GitHub 点击 **Code → Download ZIP** 解压，在含 `install.py` 的目录打开终端（需已安装 Python 3.11+ 和 Git），**只选一行运行**：

```bash
python3 install.py               # 只装命令行工具（离线可用，可再配 hgrid connect --target skills 供通用 Skill 宿主使用）
python3 install.py codex         # 同时接入 Codex 可视化插件，需要 Codex CLI
python3 install.py antigravity   # 同时接入 Antigravity 可视化插件
```

运行 `~/.local/bin/hgrid demo --council` 可看一次模拟评审，无需密钥。装了插件请重启应用并新建对话，按[首次运行指南](docs/hosts.md)打开排班卡。重复安装会复用已有 CLI，不自动升级。

### 方式三：免安装本地模拟体验（零门槛试玩）

只需 Python 3.11–3.14，在解压后的源码目录运行：

```bash
PYTHONPATH=src python3 scripts/preview_card.py
```

打开终端打印的本机网址，即可直接体验并行决策、接力实现与自定义流程排班卡；也可以点击 A 席依次添加 **Standby** 和 **Rescue** 两个候补，再点击「确认并开始」体验限流自动替补效果。按 `Ctrl+C` 关闭预览。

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

**离线安装**：GitHub 源码 ZIP 不含 wheel。如已另行取得可信 wheel，放在 `pyproject.toml` 同级目录，将安装命令替换为 `python -m pip install --no-index --no-deps ./harnessgrid-0.2.2rc2-py3-none-any.whl`。

| 你能验证什么 | 观察结果 |
| --- | --- |
| 主模型限额后自动接力 | 连续模拟两次 429，下一位候补收到上一步的设计成果。终端显示 `Failovers: 2` |
| 一个模型写代码，另一个验收 | 真实单测发现折扣算法错误，修复后由另一个模拟模型验收。显示 `Verdict: PASS` 和 `Rollback verified: True` |
| 多模型评估开源准备 | 一席返回空白，只有两份报告进入综合。显示 `2/3 valid reviews` |

可使用 `asciinema play docs/demo.cast` [回放终端演示](docs/demo.cast)。

</details>

## 找回任务，查看订阅用量

```sh
hgrid usage                # 默认只读本地数据，加 --refresh 检查过期用量
hgrid status               # 关闭卡片后也能查最近任务和编号
hgrid status TASK_ID --follow
```

将 `TASK_ID` 换成任务或方案编号。运行时可看到编号、阶段变化和等待心跳。跟随到结束或暂停时自动退出，按 Ctrl+C 可停止查看，后台任务继续执行。宿主未确认聊天通知时，可直接查看卡片或终端。按提示排除阻塞后，用任务编号运行 `hgrid resume TASK_ID`，复用已完成的阶段。

同一订阅的共享额度统一判断。已耗尽的额度池不参与选席，其他条件接近时优先选择近期观测到余量充足的通道。用量按服务商提供的口径显示，有精确 token 数才展示，未知用量不会显示成零。

## 接入自己的 AI 与进阶用法

先用不含私密信息的练习项目，通过已安装的 CLI 登录。以下命令只做本地只读检查，不会发送测试提示词：

```bash
hgrid --version
hgrid playbooks
hgrid doctor --json
hgrid routes --role verifier
```

| 角色分层 | 当前支持范围 | 交互与能力说明 |
| --- | --- | --- |
| **可视化插件宿主（原生桌面验收进度见[发布记录](docs/release.md)）** | Codex、Antigravity | 安装本地插件后自带 MCP Apps 可视化排班卡与任务卡（插件已集成 Skill，无需重复配置） |
| **纯自然语言 / Skill / CLI 宿主** | DeepSeek Harness、Claude Code 及其他支持 Agent Skills 或命令行的工具 | 暂未开发或验证专用可视化插件；通过通用 Skill（`hgrid connect --target skills`）、文本 MCP 或 `hgrid run` 以纯自然语言全流程使用，可随时用 `hgrid console` 打开浏览器控制台 |
| **可被调度的干活渠道（底层 CLI）** | Codex、Antigravity、Claude Code、Grok Build、DeepSeek Harness（`dsh`）等 | 作为后端执行引擎被调度（默认订阅，按量需显式授权）；注：`dsh` 无 `--model` 参数，始终使用本机配置模型（`profile-default`）且传入 `--approval-policy never` |

> 发现本地 CLI 不代表拥有可用额度；模型核实能力、账号权限与卡片支持程度因渠道而异，跨家族评审取决于实际排班。详见[验证范围](docs/release.md)。

### 内部工作流与结果管理

- **并行决策（`council_decision`）**：支持 2 席或 3 席独立评审，至少 2 份有效报告才进入汇总；自动过滤空白和常见开场白，事实仍需人工核实。
- **接力实现细分模板**：`code_strict`（要求干净的 Git 仓库与明确检查命令 `--check` / `check_command`）、`app_builder`（可在指定目录初始化 Git）、`research_ops`（复制目录后起草与核查）。
- **按默认规则直启**：在交互式宿主中，显式 `@HarnessGrid` 任务默认先弹排班卡；明确说“按默认配置执行”时可直接启动订阅工作流并展示进度。
- **CLI 状态与回滚**：`hgrid status TASK_ID` 查看状态，`hgrid apply TASK_ID` 采纳改动，`hgrid rollback TASK_ID` 一键回滚，`hgrid resume TASK_ID` 恢复等待中的任务。参考[配置样例](examples/harnessgrid.example.toml)。`hgrid doctor --smoke` 仅离线检查可执行文件和适配器。`hgrid doctor --live-smoke` 会向订阅路线发送真实提示词并消耗额度。两种模式均不调用按量路线。

### 全局设置

点击左侧插件入口、或在排班卡/任务卡上点击「⚙ 全局配置」，即可打开全局控制台（也可运行 `hgrid console` 打开终端打印的带一次性随机 token 的本机地址，按 `Ctrl+C` 停止）。

- **默认排班**：通过「并行决策」与「接力实现」双 Tab 分别配置默认渠道、主模型与替补顺位。
- **算力与额度**：点击渠道旁的「同步模型」即可实时探测本地 CLI 当前真实可用的模型并自动剔除已下线旧模型；点击「健康探活 (仅订阅)」可并发检查各订阅线路连通性并标注异常原因。

## 费用、安全与卸载

- **费用与数据边界**：AI 服务商可能收到你的提示词、上一步阶段成果及相关项目文件，请提前确认所选订阅或 API 的使用条款。工作区隔离（Git worktree / 文件夹沙盒）仅保护主目录不被直接改写，并非 OS/VM 沙箱，子进程仍具备当前系统账号权限；且非交互调用时 `agy` 写入阶段会追加 `--dangerously-skip-permissions`，`dsh` 所有阶段均传入 `--approval-policy never`。详见[安全说明](SECURITY.md)。
- **干净卸载**：先按[桌面安装指南](docs/hosts.md)移除插件与一键安装的 CLI；仅 pip 安装用户执行 `python -m pip uninstall harnessgrid`。本地配置、任务记录与备份会保留供你检查。

[验收清单](docs/release.md) · [参与贡献](CONTRIBUTING.md) · 采用 [Apache-2.0](LICENSE) 许可证。
