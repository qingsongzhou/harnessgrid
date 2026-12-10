# HarnessGrid (`hgrid`)

**面向多 AI 订阅与多模型的智能算力电网、协作排班引擎与时光机沙盒。**

[English Documentation (README.md)](README.md) · [安全与隔离模型 (SECURITY.md)](SECURITY.md)

---

## HarnessGrid 是什么？（通俗版）

如果你平时已经订阅或接入了多个 AI 工具，用它们写代码、做产品设计、写方案或做技术调研，大概率遇到过这四个痛点：

1. **干到一半突然限流**：主力 AI 刚做到一半提示额度用完，只能手动复制上下文去另一个工具从头再来。
2. **单一模型的思维盲区**：让同一个 AI 既当“出题人/施工方”又当“验收官”，很容易自我合理化，漏掉关键风险。
3. **担心改坏原始文件**：让 AI 直接在工作目录里动手，一旦改出一半报错，回退和清理非常痛苦。
4. **多模型协作像黑盒**：同时调多个模型时，不知道到底是谁在并行分析、谁在做最后综合拍板，出了错也不知道卡在哪一步。

**HarnessGrid 的作用，就是把你电脑上已有的多个 AI 命令行工具与按量 API 统一编织成一张“协作电网”——让它们像一支有明确分工、会互相审核、还能自动顶班的专业团队一样为你工作。**

你可以用三个直观的比喻理解它的核心原理：

- **智能算力电网（不断电接力）**：不再把任务死绑在某一个模型上。某路订阅遇到 `429` 限流或窗口用尽，电网会自动无缝切到备用算力；若所有通道都在冷却，任务会在检查点安全挂起，等额度恢复后接着干，不丢进度。
- **多专家盲审委员会 + 透明排班播报**：遇到重要的产品方案或架构取舍时，HarnessGrid 会同时派出 **3 位不同模型家族的专家并行盲审**（彼此看不到对方结论，避免随大流），再由 **综合决策者** 对比共识与分歧给出最终裁决。每次开跑前，系统都会第一时间播报**协作排班表**——清清楚楚告诉你哪几个模型在做并行独立分析、哪个模型负责综合拍板或跨家族验收。
- **时光机安全沙盒（零风险试错）**：所有代码或文档修改都在隔离沙盒中完成，并通过自动测试与校验门禁。确认无误后一键 `apply` 落盘；任何时候不满意，一键 `rollback` 精确还原到任务前的原始状态。

---

## 工作原理一览

```text
你的任务目标
      │
      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 1. 自主选路大脑（SmartSelector）                                        │
│    • 自动探测本机已安装的 AI 执行器与可用模型，告别写死模型名             │
│    • 综合能力匹配、策略偏好、成本预算、冷却状态与历史通过率动态打分       │
│    • 启动前立即播报【协作排班表】（并行专家 vs 综合决策 / 跨家族验收）    │
└─────────────────────────────────────────────────────────────────────────┘
      │
      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 2. 契约化工作流引擎（WorkflowEngine）                                    │
│    • 并行盲审综合（A/B/C -> D） 或  架构设计 -> 沙盒实现 -> 跨家族验收    │
│    • 严格三桶故障隔离：                                                  │
│        - 限流 / 额度耗尽  ──► 自动切换备用通道，或检查点挂起等待恢复      │
│        - 测试 / 构建失败  ──► 有界自动修复循环（绝不靠换模型掩盖错误）    │
│        - 安全 / 越界违规  ──► Fail-Closed 立即熔断，原始文件零触碰       │
└─────────────────────────────────────────────────────────────────────────┘
      │
      ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 3. 时光机沙盒与可验交付（Workspace + Proof）                             │
│    • 零拷贝只读模式 | Git 独立工作树 | 文件夹快照沙盒                    │
│    • 生成带 SHA-256 校验的 deliverables.json、proof.md 与 council/*.md   │
│    • 一键 `hgrid apply` 采纳，一键 `hgrid rollback` 精确回滚             │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 内置协作剧本（Playbooks）

| 剧本 ID | 协作模式 | 工作区模式 | 适用场景 |
| :--- | :--- | :--- | :--- |
| **`council_decision`** | A / B / C 三方跨家族并行盲审 → D 综合裁决 | `read_only_ref`（零拷贝只读） | 产品交互设计、架构方案选型、重要技术/策略决策 |
| **`code_strict`** | 架构设计 → 沙盒实现 ⇄ 自动修复 → 跨家族验收 | `git_worktree`（`hgrid/<task_id>` 分支） | 正式代码仓库的功能迭代、重构、带测试门禁的 Bug 修复 |
| **`app_builder`** | 规格设计 → 沙盒构建 ⇄ 冒烟修复 → 验收 | `git_worktree`（无 Git 自动初始化） | 从零新建原型或独立应用 |
| **`research_ops`** | 大纲规划 → 文档起草 → 独立核查 | `folder_sandbox`（文件夹隔离快照） | 非代码目录、研究报告、运营与方案文档 |

---

## 技术架构与实现亮点（面向工程师）

HarnessGrid 核心运行时基于 **零第三方依赖的纯 Python `>=3.11` 标准库** 构建，围绕清晰的系统不变量设计：

- **四信号动态自主选路（`SmartSelector`）**：
  - 自动探测本机已装 CLI 执行器，并通过声明式能力规则（`reasoning`、`architecture`、`frontend_ui`、`backend_code`、`verification`）对模型自动画像；未来新发布模型无需改动代码即可入池参与调度。
  - 按四维信号实时排序：阶段能力与档位匹配、路由策略（`quota_saver` / `balanced` / `quality_first` / `speed_first`）、实时冷却表与本地历史表现记分板、以及**跨家族异构验收约束**（验收阶段自动排除实现阶段所用模型家族）。
  - 默认内置**「订阅套餐优先，按量 API 垫底接力」硬原则**（`prefer_subscription_over_metered = true`）：所有健康可用的包月订阅通道严格排在按量付费 API 之前，确保先用满零边际成本的订阅额度，仅当订阅全部限流/冷却耗尽或显式 `--pin` 时才由按量 API 无缝顶班。
  - 同时支持通过 `--pin stage=route_id` 按阶段显式锁定模型，兼顾自动化与可控性。
- **严格三桶故障分类器（3-Bucket Failure Isolation）**：
  - `FAILOVER_ROUTE`：仅对 `429` 限流、周期配额耗尽、套餐到期或瞬时网络故障触发账号/路由级冷却与自动故障转移；全部耗尽时按策略进入 `waiting_quota` 持久化检查点，到点可无损续跑。
  - `REPAIR_STAGE`：单测不通过、编译报错或验收驳回**绝不**触发换模型掩盖，而是将确定性诊断反馈回灌至有界自动修复循环。
  - `FAIL_CLOSED`：路径穿越、越权 `git commit`、明文密钥泄露或状态库损坏会立即熔断止损。
- **并行扇出/扇入与法定人数降级（Parallel Council & Quorum）**：
  - 架构层强制单写者安全不变量（并行组严格限制为 `read_only`），同组未锁定席位自动跨家族分散。
  - 执行前广播 `execution_plan_announced` 排班表，执行中实时流式输出阶段耗时与错误摘要，所有失败子进程的脱敏 `stderr` 完整落盘至 `stage_errors.log`。
  - 先落盘全部已成功的专家报告，再评估整体状态；若三方并行中至少 **2 席**成功，自动触发 `council_quorum_degraded` 并带着缺席席位说明继续完成综合裁决，避免单点故障导致整单作废。
- **Fail-Closed 原子预算账本**：
  - 基于 SQLite WAL 模式与 `BEGIN IMMEDIATE` 事务按计费域共享按量 API 日消费上限；并发预留严格防超支，状态库异常时直接拒绝付费调用，绝不归零放行。
- **零明文密钥边界（Secret URI）**：
  - 配置文件禁止明文 API Key，运行时日志与产物全程经过密钥脱敏拦截；凭据仅在子进程调用瞬间通过 `op://`（1Password）、`env://`、`file://`、`cmd://` 延迟解析。
- **协议优先的开放接入面 + 内置可视化 MCP App 控制台（SEP-1865）**：
  - 原生提供 CLI（`hgrid`）、零依赖 JSON-RPC 2.0 `stdio` MCP Server（`hgrid mcp`，内置零 Node.js 依赖的 **SEP-1865 MCP App 交互界面** `ui://harnessgrid/app.html`）、带 Bearer Token 与 Origin CSRF 校验的本地 HTTP + SSE 守护进程（`hgrid serve`），以及一键安装 Skill 与可视化插件的 `hgrid connect --target all`。
  - **发车前排班确认卡（`hgrid_plan`）**：在支持 MCP App 的宿主中发起任务前，对话内自动弹出可视化拓扑确认卡（支持 **2 席 `A+B → D` / 3 席 `A+B+C → D`** 一键切换，或 `设计 → 实现 → 验收` 流水线）。点击任意席位卡片即可按 **「渠道（订阅/按量）→ 模型」** 两级微调（仅对本次生效、不污染全局配置），点击 **`▶ 立即执行`** 直接通过脱离式后台子进程（`hgrid worker`）**零 Token 启动**。
  - **外科手术式 TOML 配置修补器（`ControlService`）**：全屏控制台对默认排班、2/3 席切换、渠道开关与家族优先级的修改，均经过 `flock` + `etag` 乐观锁、白名单字段校验、`tomllib` AST 语法校验、`0600` 滚动备份与原子 `os.replace`，完整保留用户注释且全程隐藏敏感 `secret_uri`。

---

## 60 秒免 Key 体验

只需 Python `>=3.11` 与 `git`，**无需任何 API Key、无需安装第三方依赖**：

```bash
git clone <repo-url> harnessgrid
cd harnessgrid
PYTHONPATH=src python3 -m harnessgrid demo
```

演示将完整跑通一条真实链路：主路由触发 `429 RESOURCE_EXHAUSTED` → 秒级切换至备用模型家族 → 首版补丁未过单测 → 自动修复并通过测试 → 跨家族独立验收 → 输出带 SHA-256 签名的 `deliverables.json` 与 `proof.md`。

---

## 快速上手与常用命令

### 1. 本地安装

```bash
pip install -e .
hgrid --version
```

### 2. 探测本机执行器与连通性

```bash
hgrid doctor --json          # 查看本机已发现的 CLI、可用路由与状态库
hgrid doctor --smoke         # 可选：对每个活跃执行器发一条极简真实探活
hgrid playbooks              # 查看内置剧本列表
hgrid routes --role architect
hgrid routes --role verifier --exclude-family gemini
```

### 3. 运行多模型并行决策（带实时排班播报）

```bash
hgrid run --playbook council_decision --workspace . \
  "本地优先同步引擎应该选 SQLite WAL 还是 PostgreSQL？请给出权衡与建议。"
```

终端会在启动瞬间先播报协作排班，再实时流式推进：

```text
[execution_plan_announced] 【HarnessGrid 协作排班｜council_decision（Multi-Model Council & Synthesis (A/B/C -> D)）】
- 并行独立决策（analysts，互不干扰）：analyst_a=gemini-4-carbon (...) | analyst_b=gpt-6.2-astra (...) | analyst_c=claude-opus-5-5 (...)
- 综合决策（汇总 analysts）（decision）：gemini-4-carbon (...)
...
Task tsk_xxxxxxxxxx -> ready_to_apply
```

### 4. 指定模型、查看轨迹、采纳与时光机回滚

```bash
# 需要人工指定某阶段模型时，使用 --pin
hgrid run --playbook code_strict --workspace /path/to/repo \
  --pin design=<route_id> --pin implement=<route_id> --pin verify=<route_id> \
  --check pytest \
  "实现带指数退避的限流重试逻辑"

hgrid status <task_id>       # 查看完整事件轨迹与报错诊断
hgrid apply <task_id>        # 将验收通过的沙盒改动采纳到目标目录
hgrid rollback <task_id>     # 时光机一键撤回至任务前精确状态
hgrid resume                 # 唤醒已到冷却重置时间的挂起任务
```

### 5. 可视化插件、MCP 与本地服务接入

```bash
hgrid connect --target all --dry-run       # 预览统一 SKILL.md 与可视化插件安装
hgrid connect --target all                 # 一键安装本地统一 SKILL.md + 可视化 MCP App 插件
hgrid connect --target antigravity-plugin  # 仅安装可视化 MCP App 插件
hgrid mcp                                  # 启动 JSON-RPC 2.0 stdio MCP 服务（自动识别 SEP-1865 UI 宿主）
hgrid serve                                # 启动带鉴权的本地 HTTP + SSE 服务
```

支持 MCP Apps 的宿主可通过 `hgrid_plan` 打开发车前排班确认卡，查看 2/3 席并行评审或串行工作流，
在卡片里按渠道选模型并调整每席的订阅候补顺序，再点击「确认排班并执行」锁定阵容并启动。Antigravity 的全局控制台还可以编辑默认排班和渠道设置、
查看按量预算、执行订阅探活以及预览脱敏后的配置。

#### Codex 桌面端排班卡

用 Python 3.11 或更高版本构建并注册本地插件目录：

```bash
python3 scripts/build_codex_plugin.py "$HOME/.local/share/harnessgrid/codex-marketplace"
codex plugin marketplace add "$HOME/.local/share/harnessgrid/codex-marketplace"
```

在 Codex 桌面端打开 **插件 → HarnessGrid Local → HarnessGrid**，点击**安装**。如果看不到这个来源，重启桌面端刷新目录。
安装后开一个本地聊天。插件包含 Skill、MCP 服务、工作流和排班卡，并使用构建时的 Python 解释器。
如果之前手动注册过同名 MCP，先确认插件安装成功，再运行 `codex mcp remove harnessgrid` 移除重复的手动配置。
恢复时，可以卸载 `harnessgrid@harnessgrid-local` 并移除 `harnessgrid-local` 来源。

##### 单独注册 MCP

从当前源码安装或更新 `hgrid` 后，安装 Skill 并在 Codex 注册本地 MCP。如果已有
`harnessgrid` 注册项，先用 `codex mcp get harnessgrid` 核对其命令指向更新后的版本。

```bash
hgrid connect --target skills
codex mcp add harnessgrid --env HGRID_MCP_UI=always -- "$(command -v hgrid)" mcp
codex mcp list
```

##### 使用排班卡

在支持 MCP Apps 的 Codex 桌面版本中，打开新的本地聊天，输入
「用 HarnessGrid 调用 `hgrid_plan`，先显示排班，等我点击执行」。点击某个席位可调整本次渠道和模型，
点击「立即执行」后在同一张卡片查看进度。
插件已经设置 `HGRID_MCP_UI=always`，用于兼容未将 MCP Apps 能力转发给本地 MCP 服务的 Codex 版本。
若本地版本将 MCP Apps 列为实验功能，可用 `codex features list` 检查
`enable_mcp_apps`。支持该开关的版本可在 Codex 配置的 `[features]` 下设
`enable_mcp_apps = true`，再重启桌面端。如果仅显示文本排班，可在聊天中确认或调整，运行后用
`hgrid_status` 查询进度。

---

## 开源协议

Apache-2.0 — 详见 [LICENSE](LICENSE) 与 [SECURITY.md](SECURITY.md)。
