"""Independent intent examples, including reviews that mention code changes."""

import unittest

from harnessgrid.contracts import ModelTier, StageRequirement
from harnessgrid.mcp_server import workflow_options
from harnessgrid.workflow.planner import plan_workflow, preferred_tier_for_task, task_complexity


SAMPLES = {
    "council": (
        "评估登录方案",
        "比较三个存储引擎",
        "审查计费模块",
        "分析启动慢的原因",
        "请列出同步方案的风险",
        "只读查看日志",
        "诊断支付故障",
        "帮我检查内存泄漏",
        "讨论接力模式架构",
        "对比两种实现方式",
        "只解释这段代码",
        "读一下接口给建议",
        "评审数据库迁移计划",
        "评估这次改动是否值得上线",
        "并行决策选出最佳方案",
        "议会讨论重试机制",
        "检查测试覆盖率",
        "Review this patch only",
        "Compare these APIs",
        "Diagnose the build failure",
        "只读，给出修复建议",
        "不要改代码，评估重构方案",
        "仅分析如何实现导出",
        "先评估再决定是否开发",
        "只给方案，不要实现",
        "不要执行，只分析部署脚本",
        "先诊断，修不修稍后决定",
        "评估前端页面和后端接口的实现成本",
        "只读检查 bug 并提出修复策略",
        "暂时不改，排查超时",
        "不要修改文件，但请修复报错",
        "禁止写入，直接实现登录",
        "只做评审，别动代码",
        "分析是否需要重构后端",
        "Read only, suggest a fix",
        "Review without implementing changes",
        "只看不改，找出错误",
        "仅给出修复 SQL 的思路",
        "不动源码，分析 UI 重构风险",
        "不要执行接力，议会评估",
    ),
    "fast_impl": (
        "修复空指针报错",
        "改正 README 拼写错误",
        "修复配置键拼写错误",
        "把默认超时从 3 秒改到 5 秒",
        "修复路径拼接 bug",
        "修复列表越界",
        "修复除零异常",
        "修正帮助文案错别字",
        "修改版本号到 1.2.3",
        "Fix the typo in README",
        "修复导入失败",
        "修复状态码错误",
        "补一个空值单测",
        "修复重复打印日志",
        "修复负数显示 bug",
    ),
    "ui_impl": (
        "调整登录按钮布局",
        "优化卡片样式",
        "实现暗色主题",
        "修改页面字体与行高",
        "重新设计前端导航栏",
        "美化弹窗样式",
        "调整表单布局",
        "优化移动端页面适配",
        "增加前端加载动画",
        "设计网页布局并实现",
        "开发纯前端仪表盘",
        "调整侧栏配色",
        "改进 CSS 样式",
        "实现按钮悬停动画",
        "优化界面间距",
    ),
    "arch_impl": (
        "重构数据库连接池",
        "实现后端鉴权服务",
        "重构路由引擎",
        "设计并实现缓存架构",
        "开发服务端限流中间件",
        "实现 API 网关",
        "重构 SQLite 账本",
        "实现分布式任务队列",
        "重构后端日志系统",
        "实现服务间通信协议",
        "重构调度器架构",
        "实现数据库迁移工具",
        "重构模型选择算法",
        "开发后端订单接口",
        "设计并实现并发控制引擎",
    ),
    "full_relay": (
        "实现登录页面与后端认证服务",
        "开发前后端完整应用",
        "开发管理界面及数据库存储",
        "实现前端表单与后端接口",
        "搭建全栈订单系统",
        "实现仪表盘 UI 和 API",
        "开发前端列表与服务端查询接口",
        "重构网页布局和后端架构",
        "开发用户界面及数据库迁移",
        "实现完整的前后端权限管理",
        "开发全栈博客应用",
        "实现设置页面和后端存储",
        "开发卡片交互与后端路由引擎",
        "实现登录 UI 与服务端 API",
        "开发前端仪表盘及数据库查询服务",
    ),
}


# External review cases captured before the planner change. Keep these separate
# from the original suite so their recall can be checked independently.
REVIEW_CASES = {
    "council": [
        "评估当前hgrid的产品竞争力",
        "Review the implementation plan for a new backend API",
        "Could you review the failed build and tell me how to fix it?",
        "请审阅上次我们评估的方案并说明是否值得实现",
        "给这段代码写一份重构建议，不要直接动手",
        "请分析生产数据库迁移风险，暂不执行",
        "Compare two designs and recommend one",
        "Explain how to implement retries without editing any files"
    ],
    "fast_impl": [
        "修正 README 中的一个错别字",
        "Fix a spelling mistake in README.md",
        "仅修改帮助说明中的版本号",
        "把取消按钮文案改成停止",
        "Add one regression test for the timeout case",
        "补齐路由测试中的一个边界条件"
    ],
    "arch_impl": [
        "修复生产环境重复扣款并迁移历史账本，补齐回滚和审计",
        "Fix duplicate billing and migrate all account ledgers with rollback",
        "修复跨租户身份校验漏洞并重构会话协议",
        "Design and implement a distributed job scheduler with recovery",
        "重构后端路由与配额账本",
        "Write a migration, then implement the new billing API and verify it in staging"
    ],
    "ui_impl": [
        "开发全新的卡片交互与视觉设计",
        "Build a dark theme for the dashboard UI"
    ],
    "full_relay": [
        "开发实时监控前端与后端状态机",
        "Build the frontend UI and backend database from scratch"
    ]
}


class IntentRegressionTests(unittest.TestCase):
    def test_review_language_scope_and_operational_risk(self):
        cases = {
            "council": [
                "请判断是否有必要改造缓存，先别动现有实现",
                "How would you fix this bug? Leave the repository untouched.",
                "Audit our retry handler. Suggest a patch but do not apply it.",
                "只要设计文档，不允许提交代码，怎样实现多租户隔离？",
                "Should we fix the typo? Review only.",
            ],
            "fast_impl": [
                "只把登录按钮上的“提交”换成“下一步”",
                "Correct the typo in CONTRIBUTING.md",
                "把 README 标题里的拼写改正",
                "Rename one local variable in parser.py",
            ],
            "arch_impl": [
                "修复线上用户数据重复写入并无损迁移现有数据，确保可回滚",
                "Fix production payments, backfill the transaction ledger and ensure idempotency",
                "修复拼写并回填历史数据",
            ],
        }
        for profile, goals in cases.items():
            for goal in goals:
                with self.subTest(goal=goal):
                    plan = plan_workflow(goal)
                    self.assertEqual(plan["profile"], profile)
                    self.assertEqual(workflow_options({"goal": goal})["workflow_mode"], plan["mode"])

    def test_review_cases_through_planner_and_mcp(self):
        for profile, goals in REVIEW_CASES.items():
            for goal in goals:
                with self.subTest(goal=goal):
                    mode = "council" if profile == "council" else "relay"
                    result = plan_workflow(goal)
                    self.assertEqual(result["mode"], mode)
                    self.assertEqual(result["profile"], profile)
                    self.assertEqual(workflow_options({"goal": goal})["workflow_mode"], mode)

    def test_complexity_adjusts_only_balanced_execution(self):
        impl = StageRequirement("impl", "implementer")
        verify = StageRequirement("verify", "verifier")
        small = task_complexity("Fix a typo in the README")
        critical = task_complexity("修复跨租户权限漏洞和错别字")
        self.assertEqual(preferred_tier_for_task(impl, small, "balanced"), ModelTier.ECONOMY_FAST)
        self.assertEqual(preferred_tier_for_task(verify, small, "balanced"), ModelTier.BALANCED)
        self.assertEqual(preferred_tier_for_task(verify, critical, "balanced"), ModelTier.FLAGSHIP)
        self.assertEqual(preferred_tier_for_task(impl, critical, "quota_saver"), ModelTier.BALANCED)
        self.assertNotEqual(task_complexity("调整按钮文案以及布局"), "small_edit")

    def test_review_subject_is_not_an_instruction(self):
        for profile, goals in SAMPLES.items():
            for goal in goals:
                with self.subTest(goal=goal):
                    result = plan_workflow(goal)
                    self.assertEqual(result["mode"], "council" if profile == "council" else "relay")
                    self.assertEqual(result["profile"], profile)
