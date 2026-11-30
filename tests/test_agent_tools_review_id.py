"""
回顾工具链的 ID 传递测试（P1: CI 可跑，无 DB / Redis / LLM 外部依赖）

覆盖 app/ai_service/agent_tools.py 的 get_today_reviews_tool / mark_reviewed_tool。

背景（修复的缺陷）：
    get_today_reviews_tool 只输出笔记标题和回顾次数，唯独丢掉了 review_id，
    而 mark_reviewed_tool(review_id: int) 恰恰只认这个整数 ID。
    -> 「查今日待回顾 → 标记某条完成」这个动作链在 LLM 侧永远走不通：
       Agent 知道有 3 篇待回顾，却无法把其中任何一篇标记为已回顾。

修复方式：工具输出里带上 review_id=N，并在 mark_reviewed_tool 的 docstring
         里写死"必须取自该工具输出、禁止编造"。

运行: python -m pytest tests/test_agent_tools_review_id.py -v
"""

import pytest

from app.ai_service.agent_tools import create_agent_tools

FAKE_REVIEWS = [
    {"review_id": 77, "note_title": "二分查找笔记", "review_count": 2},
    {"review_id": 88, "note_title": "Django ORM 笔记", "review_count": 0},
]


class _FakeReviewService:
    def __init__(self, reviews=None):
        self.reviews = FAKE_REVIEWS if reviews is None else reviews
        self.marked = []

    async def get_today_reviews(self, db, user_id):
        return self.reviews

    async def mark_reviewed(self, db, review_id, user_id, quality=3):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        self.marked.append(review_id)
        return SimpleNamespace(next_review_at=datetime(2026, 10, 20, tzinfo=timezone.utc))


class _FakeSession:
    """最小异步会话桩：工具只用它做 db 上下文 + commit"""
    async def commit(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


def _make_tools(review_service):
    tools = create_agent_tools(
        "user-1",
        review_service=review_service,
        db_session_factory=_FakeSession,
        groups=["review"],
    )
    return {t.name: t for t in tools}


# ========== 待回顾列表必须携带 ID ==========

class TestReviewsListCarriesId:

    @pytest.mark.asyncio
    async def test_output_contains_review_id(self):
        tools = _make_tools(_FakeReviewService())
        out = await tools["get_today_reviews_tool"].ainvoke({})

        assert "review_id=77" in out
        assert "review_id=88" in out
        # 标题和次数仍在（不能为了加 ID 而丢信息）
        assert "二分查找笔记" in out
        assert "第3次回顾" in out

    @pytest.mark.asyncio
    async def test_empty_list(self):
        tools = _make_tools(_FakeReviewService(reviews=[]))
        out = await tools["get_today_reviews_tool"].ainvoke({})
        assert "没有待回顾" in out


# ========== 列表里给出的 ID 必须能直接用于标记 ==========

class TestIdRoundTrip:
    """从列表输出里抠出 ID 喂给标记工具——这是 LLM 实际要做的事"""

    @pytest.mark.asyncio
    async def test_id_from_list_is_accepted_by_mark(self):
        import re
        svc = _FakeReviewService()
        tools = _make_tools(svc)

        listing = await tools["get_today_reviews_tool"].ainvoke({})
        ids = [int(m) for m in re.findall(r"review_id=(\d+)", listing)]
        assert ids == [77, 88]

        result = await tools["mark_reviewed_tool"].ainvoke({"review_id": ids[0]})
        assert svc.marked == [77]
        assert "下次回顾时间" in result

    @pytest.mark.asyncio
    async def test_mark_docstring_points_back_to_list_tool(self):
        """docstring 必须告诉模型 ID 的来源，否则它仍会靠猜"""
        tools = _make_tools(_FakeReviewService())
        desc = tools["mark_reviewed_tool"].description
        assert "get_today_reviews_tool" in desc
