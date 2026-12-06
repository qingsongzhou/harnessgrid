# HarnessGrid (`hgrid`)

**面向多订阅与多 AI 工具的智能配额电网、动态自主选路与契约门禁引擎。**

> *Orca、T3 Code、Antigravity、Cursor 是你桌前的「交互驾驶舱」；**HarnessGrid** 则是底层「智能配额电网与自动驾驶仪」——让你手头的多份 AI 订阅与按量 API 自动接力、跨家族互审、报错自修，并为未来的非技术向个人助理 GUI 预备完整的本地事件流底座。*

---

## 核心特性

1. **动态模型自动发现与四信号自主选路（告别写死模型名）**：
   - 自动探测本机已装的 `codex`、`antigravity (agy)`、`claude-code`、`dsh`、`grok` 等执行器；
   - 按阶段能力需求、策略旋钮（`quota_saver` / `balanced` / `quality_first` / `speed_first`）、**跨家族异构互审原则**、冷却状态与本地历史通过率自主决策最佳路线；未来新出模型无需改代码即可自动入池。
2. **限流自动变道 vs 单测失败自修（严格三桶分流）**：
   - `429` 限流、套餐过期、网络超时自动切入备用订阅或挂起至 `waiting_quota` 等窗口重置唤醒；
   - 单测不通过或产出缺失**严禁换模型掩盖**，自动进入有界自修循环；越权 `git commit` 或越界路径立即 `fail-closed` 熔断。
3. **SQLite WAL 原子预算账本**：
   - 按计费域共享每日额度，`BEGIN IMMEDIATE` 并发预留零超支；状态库异常直接拒绝付费调用，绝不归零放行。
4. **双模时光机沙盒（代码与非代码通吃）**：
   - 代码仓自动开具名分支 `hgrid/<task_id>`（可在 Orca / Cursor 侧栏直接查看 Diff）；无 Git 的普通文档或产品构建目录支持安全沙盒与一键 `apply` / `rollback` 时光机还原。
5. **任意主力窗口一句话唤起（`hgrid connect`）**：
   - 一次挂载统一 `SKILL.md` 与 `stdio` MCP，无需另开终端，直接在你常用的 Antigravity / Cursor / Orca / Codex / DSH 对话框里驱动整张电网。

---

## 60 秒免 Key 体验（零第三方依赖）

```bash
PYTHONPATH=src python3 -m harnessgrid demo
```

## 常用命令

```bash
PYTHONPATH=src python3 -m harnessgrid doctor --json      # 自动探测本机可用 Harness 与算力池
PYTHONPATH=src python3 -m harnessgrid routes --role verifier --exclude-family openai
PYTHONPATH=src python3 -m harnessgrid connect --dry-run  # 预览统一 Skill 与 MCP 挂载
PYTHONPATH=src python3 -m harnessgrid serve              # 启动带 Bearer 鉴权的本地 HTTP + SSE 服务
```

协议：Apache-2.0（详见 [LICENSE](LICENSE) 与 [SECURITY.md](SECURITY.md)）。
