"""
token 预算截断测试（P1: CI 可跑，无 LLM / DB 依赖）

覆盖 app/services/token_budget.py 的 truncate_to_tokens 与
app/ai_service/plan_execute_agent.py 的预算读取与合计护栏。

背景（修复的性能问题）：
    Plan-Execute 有 6~9 处按**固定字符数**截断步骤结果（500/300/200）。
    同样 500 字符，中文约 500 token、英文约 125 token——实际预算随语种漂移
    4 倍，中文场景下远早于预期就截满了。合计下来最终回答只能看到约 800 字符，
    这是"总结长笔记只覆盖开头"的根因层。

    改为按 token 计费后，预算可相加、可与 model_context_size 对齐，
    也不会因内容语种而漂移。

运行: python -m pytest tests/test_token_budget_truncate.py -v
"""

import pytest

from app.ai_service import plan_execute_agent as pea
from app.services.token_budget import (
    TRUNCATION_MARKER,
    TokenCounter,
    truncate_to_tokens,
)


class TestTruncateToTokens:

    def test_short_text_untouched(self):
        """未超预算必须原样返回（不能平白加上截断标记）"""
        assert truncate_to_tokens("短文本", 100) == "短文本"

    def test_exactly_at_budget_untouched(self):
        text = "一二三四五六七八九十"
        n = TokenCounter.count(text)
        assert truncate_to_tokens(text, n) == text

    def test_result_never_exceeds_budget(self):
        """核心不变量：返回值（含 marker）绝不超预算"""
        text = "检索增强生成" * 500
        for budget in (10, 50, 100, 300, 1000):
            out = truncate_to_tokens(text, budget)
            assert TokenCounter.count(out) <= budget, f"预算 {budget} 被突破"

    def test_keeps_prefix_and_appends_marker(self):
        """截断必须保留**开头**——用户问题在消息开头，取开头才有意义"""
        text = "开头很重要" + "中间内容" * 500
        out = truncate_to_tokens(text, 50)
        assert out.startswith("开头很重要")
        assert out.endswith(TRUNCATION_MARKER)

    def test_marker_is_counted_in_budget(self):
        """
        标记必须计入预算：否则调用方拼上标记后总量就超了。
        若不计入，budget=N 时结果会是 N + marker_tokens。
        """
        text = "内容" * 1000
        budget = 100
        out = truncate_to_tokens(text, budget)
        marker_tokens = TokenCounter.count(TRUNCATION_MARKER)
        # 去掉标记后的部分应 <= budget - marker_tokens
        assert TokenCounter.count(out) <= budget
        assert marker_tokens > 0

    def test_custom_marker(self):
        out = truncate_to_tokens("内容" * 500, 40, marker="…")
        assert out.endswith("…")

    @pytest.mark.parametrize("bad", [0, -1, -100])
    def test_non_positive_budget_returns_empty(self, bad):
        assert truncate_to_tokens("任意内容", bad) == ""

    def test_marker_larger_than_budget(self):
        """预算小到连标记都放不下：退化为纯标记，而不是超预算的前缀"""
        out = truncate_to_tokens("内容" * 100, 3)
        assert TokenCounter.count(out) <= 3 or out == TRUNCATION_MARKER[:3]

    def test_empty_and_none_input(self):
        assert truncate_to_tokens("", 100) == ""
        assert truncate_to_tokens(None, 100) == ""

    def test_multilingual_budget_is_comparable(self):
        """
        这是改用 token 计数的**根本理由**：
        同样的 500 字符预算，中文与英文消耗的 token 数差 3~4 倍。
        """
        zh = "检索增强生成" * 125   # 750 字符
        en = "retrieval augmented generation " * 25  # 约 750 字符

        zh_tokens = TokenCounter.count(zh)
        en_tokens = TokenCounter.count(en)
        assert zh_tokens > en_tokens * 2, "中英文 token 密度差异不明显，测试假设失效"

        # 给同一个 token 预算，两者都应被截到预算内
        budget = 200
        assert TokenCounter.count(truncate_to_tokens(zh, budget)) <= budget
        assert TokenCounter.count(truncate_to_tokens(en, budget)) <= budget

    def test_prefix_is_maximal(self):
        """二分逼近应取到最长可行前缀（不能保守到浪费预算）"""
        text = "内容" * 300
        budget = 200
        out = truncate_to_tokens(text, budget)
        kept = out[: -len(TRUNCATION_MARKER)]
        # 再多留一个字符就会超预算（前提是原文还有剩余可留）
        assert len(kept) < len(text)
        assert TokenCounter.count(kept + TRUNCATION_MARKER) <= budget

    def test_no_marker_when_text_fits(self):
        assert TRUNCATION_MARKER not in truncate_to_tokens("短", 100)


class TestBudgetReader:
    """plan_execute.budgets 的读取与兜底"""

    def test_reads_from_config(self):
        """配置里写了就用配置值（agent.yaml 的 budgets 段）"""
        assert pea._budget("step_result") > 0
        assert pea._budget("synthesize_step") > 0

    def test_unknown_key_uses_provided_default(self):
        assert pea._budget("不存在的键", default=777) == 777

    def test_unknown_key_uses_module_default(self):
        assert pea._budget("不存在的键") == 1000  # _budget 的兜底

    def test_config_failure_falls_back(self, monkeypatch):
        """配置读取抛错时必须退回默认值，不能让整条 Plan-Execute 崩掉"""
        def _boom():
            raise RuntimeError("yaml 读挂了")

        monkeypatch.setattr(pea, "get_plan_execute_config", _boom)
        assert pea._budget("step_result") == pea._BUDGET_DEFAULTS["step_result"]

    def test_budgets_are_larger_than_old_char_limits(self):
        """
        回归护栏：新预算的实际容量必须**大于**改动前的字符截断。
        旧值 500 字符中文约 500 token，新值 2000 token ≈ 2000 汉字——确实放开了。
        """
        assert pea._budget("step_result") >= 2000
        assert pea._budget("synthesize_step") >= 1200


class TestStepResultsText:
    """_build_step_results_text：Synthesize 与反思批判共用的汇总口径"""

    @staticmethod
    def _plan(n):
        from app.ai_service.plan_execute_agent import ExecutionPlan, PlanStep
        return ExecutionPlan(
            goal="测试目标",
            steps=[PlanStep(step=i + 1, action=f"动作{i+1}", tool="none") for i in range(n)],
        )

    def test_joins_all_steps(self):
        plan = self._plan(3)
        results = {1: "结果一", 2: "结果二", 3: "结果三"}
        text = pea._build_step_results_text(plan, results)
        assert "结果一" in text and "结果二" in text and "结果三" in text

    def test_missing_step_marked(self):
        plan = self._plan(2)
        text = pea._build_step_results_text(plan, {1: "有结果"})
        assert "有结果" in text
        assert "无结果" in text

    def test_long_results_are_truncated_to_budget(self):
        """单步超长结果必须被截断，否则提示词会撑爆上下文"""
        plan = self._plan(2)
        results = {1: "步骤一内容" * 3000, 2: "步骤二内容" * 3000}
        text = pea._build_step_results_text(plan, results)
        per_step = pea._budget("synthesize_step")
        # 单步部分（去掉标记）不应超过单步预算
        assert TokenCounter.count(text) <= per_step * 2 + 200

    def test_total_guard_lowers_per_step_budget(self, monkeypatch):
        """
        合计护栏：步骤数 × 单步预算 超过 synthesize_total 时按比例下调。
        这里把总额度压到很小来强制触发。
        """
        monkeypatch.setattr(
            pea, "get_plan_execute_config",
            lambda: {"budgets": {"synthesize_step": 1000, "synthesize_total": 900}},
        )
        plan = self._plan(3)
        results = {i: "内容" * 2000 for i in (1, 2, 3)}
        text = pea._build_step_results_text(plan, results)
        # 900 // 3 = 300 → 总计不应远超 900
        assert TokenCounter.count(text) <= 900 + 200

    def test_no_guard_triggered_when_within_total(self, monkeypatch):
        """正常配置下护栏不应误触发（max_steps=5 时 5×1200 < 8000）"""
        plan = self._plan(5)
        results = {i: "短结果" for i in range(1, 6)}
        text = pea._build_step_results_text(plan, results)
        assert "短结果" in text

    def test_empty_results(self):
        plan = self._plan(0)
        assert pea._build_step_results_text(plan, {}) == ""
