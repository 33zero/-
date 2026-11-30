"""
重排序缓存测试（P1: CI 可跑，不需要 CrossEncoder 模型 / GPU / 网络）

覆盖 app/rag/rag_service.py 的 _rerank 缓存路径。

背景（修复的性能问题）：
    重排序是整条 RAG 链路的 CPU 瓶颈——无 GPU 时 bge-reranker-v2-m3 约 1.7s/对，
    单次检索 12 对就是 20 秒量级。而同一批 (query, 文档) 组合在
    eval_runner 反复回归、以及多轮追问（后半句 query 变、召回文档不变）时会反复出现，
    重复前向完全是在烧 CPU。

    改为内容寻址缓存（key = 模型名 + 截断后的 query + 截断后的文档），
    只对未命中的 pair 调 predict。

运行: python -m pytest tests/test_rerank_cache.py -v
"""

import time

import pytest

from app.rag import rag_service as rs
from app.rag.rag_service import RagService


class _FakeReranker:
    """
    确定性假重排序模型

    记录每次 predict 收到的 pair 列表，便于断言"哪些对被真正算了"。
    打分 = query 各词在文档中出现的次数之和（内容相关且可预测）。
    """

    model_name_or_path = "fake-reranker-v1"

    def __init__(self):
        self.calls = []

    @property
    def predict_count(self):
        return len(self.calls)

    @property
    def predicted_pairs(self):
        return [p for call in self.calls for p in call]

    def predict(self, pairs):
        pairs = list(pairs)
        self.calls.append(pairs)
        return [float(sum(d.lower().count(w) for w in q.lower().split())) for q, d in pairs]


class _FailingReranker:
    """predict 必然抛错，用于验证降级路径"""

    model_name_or_path = "broken-reranker"

    def predict(self, pairs):
        raise RuntimeError("模拟模型推理失败")


def _docs(*texts):
    return [{"id": f"d{i}", "content": t, "metadata": {}} for i, t in enumerate(texts)]


@pytest.fixture(autouse=True)
def clear_cache():
    """模块级缓存是进程全局的，逐用例清理避免相互干扰"""
    rs._rerank_cache.clear()
    yield
    rs._rerank_cache.clear()


def _service(reranker, enable_rerank=True):
    return RagService(
        vector_store=None,
        chat_model=None,
        rerank_model=reranker,
        enable_summarize=False,
        enable_rerank=enable_rerank,
    )


# ========== 命中缓存 ==========

class TestCacheHit:

    @pytest.mark.asyncio
    async def test_second_identical_call_skips_predict(self):
        """核心收益：同一 query + 同一批文档，第二次完全不进模型"""
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis 缓存击穿", "python 装饰器")

        await svc._rerank("redis 缓存", list(docs), 2)
        assert rr.predict_count == 1

        await svc._rerank("redis 缓存", list(docs), 2)
        assert rr.predict_count == 1, "第二次同 query 仍调用了 predict，缓存未生效"

    @pytest.mark.asyncio
    async def test_cached_scores_are_identical(self):
        """命中缓存必须复现同样的排序结果，而不只是"跳过了计算" """
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis 缓存击穿", "python 装饰器 redis redis")

        first = await svc._rerank("redis", _docs(*[d["content"] for d in docs]), 2)
        second = await svc._rerank("redis", _docs(*[d["content"] for d in docs]), 2)

        assert [d["id"] for d in first] == [d["id"] for d in second]
        assert [d["rerank_score"] for d in first] == [d["rerank_score"] for d in second]

    @pytest.mark.asyncio
    async def test_partial_hit_only_predicts_changed_document(self):
        """改一篇文档的内容，只应重算那一对——这是内容寻址（而非按文档 ID）的价值"""
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis 缓存击穿", "python 装饰器", "django orm")

        await svc._rerank("redis", [dict(d) for d in docs], 3)
        assert rr.predict_count == 1

        changed = [dict(d) for d in docs]
        changed[1]["content"] = "python 装饰器（已编辑）"

        await svc._rerank("redis", changed, 3)
        assert rr.predict_count == 2, "应只对改动的那一对重新推理"
        assert rr.calls[1] == [("redis", "python 装饰器（已编辑）")]

    @pytest.mark.asyncio
    async def test_document_id_reuse_does_not_hit_stale_cache(self):
        """
        文档 ID 不变、内容变了 → 必须重算。
        若按 doc["id"] 做 key，这里会拿到旧分数（串味）。
        """
        rr = _FakeReranker()
        svc = _service(rr)

        await svc._rerank("redis", [{"id": "d0", "content": "redis 缓存", "metadata": {}}], 1)
        await svc._rerank("redis", [{"id": "d0", "content": "完全不同的新内容", "metadata": {}}], 1)
        assert rr.predict_count == 2

    @pytest.mark.asyncio
    async def test_different_query_is_a_miss(self):
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis 缓存击穿")

        await svc._rerank("redis", docs, 1)
        await svc._rerank("django", docs, 1)
        assert rr.predict_count == 2


# ========== ⚠ 查表逻辑本身不额外调 predict ==========

class TestNoRedundantInference:

    @pytest.mark.asyncio
    async def test_all_hits_never_enters_predict(self):
        """全部命中时连一次 predict 都不该发生（原实现对空列表也会调一次）"""
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("a b c", "b c d")

        await svc._rerank("b", [dict(d) for d in docs], 2)
        before = rr.predict_count
        await svc._rerank("b", [dict(d) for d in docs], 2)
        assert rr.predict_count == before

    @pytest.mark.asyncio
    async def test_all_hits_are_logged(self, monkeypatch):
        """
        全命中时必须留下日志。

        这不是锦上添花：全命中与"重排序被整体跳过"在日志上都表现为
        **没有「重排序完成」那一行**（路由判定未进 RAG、enable_rerank=false、
        上游异常都长这样）。没有这行就只能靠响应耗时倒推，现场排查分不清。
        用 monkeypatch 换掉模块 logger，避免依赖 logger_handler 的 handler 配置。
        """
        import logging

        records = []

        class _Recorder(logging.Logger):
            def debug(self, msg, *a, **kw):
                records.append(msg)

        monkeypatch.setattr(rs, "logger", _Recorder("rerank-test"))

        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("a b c", "b c d")

        await svc._rerank("b", [dict(d) for d in docs], 2)
        before = rr.predict_count
        records.clear()
        await svc._rerank("b", [dict(d) for d in docs], 2)

        assert rr.predict_count == before, "第二次不该再推理"
        assert any("全部命中缓存" in m for m in records), f"未记录全命中: {records}"

    @pytest.mark.asyncio
    async def test_duplicate_documents_predicted_once(self):
        """同批里出现两条一模一样的文档，只应算一次（key 相同）"""
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis 缓存", "redis 缓存")

        result = await svc._rerank("redis", docs, 2)
        assert rr.predict_count == 1
        assert rr.calls[0] == [("redis", "redis 缓存")]
        # 两条都要拿到分数，不能只填第一条
        assert all("rerank_score" in d for d in result)
        assert result[0]["rerank_score"] == result[1]["rerank_score"]


# ========== 缓存键的正确性 ==========

class TestCacheKey:

    def test_separator_prevents_field_collision(self):
        """("ab","c") 与 ("a","bc") 拼接后不能撞成同一个 key"""
        k1 = RagService._rerank_cache_key("m", "ab", "c")
        k2 = RagService._rerank_cache_key("m", "a", "bc")
        assert k1 != k2

    def test_model_name_is_part_of_key(self):
        """换重排序模型后不得命中旧分数"""
        assert (RagService._rerank_cache_key("model-A", "q", "d")
                != RagService._rerank_cache_key("model-B", "q", "d"))

    @pytest.mark.asyncio
    async def test_switching_model_invalidates_cache(self):
        rr_old = _FakeReranker()
        rr_new = _FakeReranker()
        rr_new.model_name_or_path = "fake-reranker-v2"

        docs = _docs("redis 缓存")
        await _service(rr_old)._rerank("redis", [dict(d) for d in docs], 1)
        await _service(rr_new)._rerank("redis", [dict(d) for d in docs], 1)

        assert rr_old.predict_count == 1
        assert rr_new.predict_count == 1, "换模型后仍命中了旧模型的缓存"

    def test_model_id_falls_back_through_attribute_layouts(self):
        """CrossEncoder 各版本把模型名放在不同位置，探测必须都能拿到"""
        from app.rag.rag_service import _rerank_model_id

        class WithNameOrPath:
            model_name_or_path = "v2-layout"

        class WithModelConfig:
            class model:  # noqa: N801
                class config:  # noqa: N801
                    _name_or_path = "v3-layout"

        class Bare:
            pass

        assert _rerank_model_id(WithNameOrPath()) == "v2-layout"
        assert _rerank_model_id(WithModelConfig()) == "v3-layout"
        assert _rerank_model_id(Bare()) == "Bare"


# ========== TTL / LRU ==========

class TestEviction:

    @pytest.mark.asyncio
    async def test_expired_entry_is_recomputed(self, monkeypatch):
        monkeypatch.setattr(rs, "_RERANK_CACHE_TTL", 0)
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis 缓存")

        await svc._rerank("redis", [dict(d) for d in docs], 1)
        time.sleep(0.01)
        await svc._rerank("redis", [dict(d) for d in docs], 1)
        assert rr.predict_count == 2

    @pytest.mark.asyncio
    async def test_lru_evicts_oldest(self, monkeypatch):
        """超过上限时淘汰最久未用条目，且缓存不会无限增长"""
        monkeypatch.setattr(rs, "_RERANK_CACHE_MAX", 2)
        rr = _FakeReranker()
        svc = _service(rr)

        for i in range(3):
            await svc._rerank(f"query{i}", _docs("redis 缓存"), 1)

        assert len(rs._rerank_cache) == 2
        # 第一条（最久未用）已被淘汰 → 再查会重新推理
        before = rr.predict_count
        await svc._rerank("query0", _docs("redis 缓存"), 1)
        assert rr.predict_count == before + 1

    @pytest.mark.asyncio
    async def test_recently_used_entry_survives(self, monkeypatch):
        """LRU 语义：命中后应刷新位置，不被后续写入挤掉"""
        monkeypatch.setattr(rs, "_RERANK_CACHE_MAX", 2)
        rr = _FakeReranker()
        svc = _service(rr)

        await svc._rerank("q0", _docs("redis"), 1)
        await svc._rerank("q1", _docs("redis"), 1)
        await svc._rerank("q0", _docs("redis"), 1)   # 命中 q0 → 刷新为最近使用
        await svc._rerank("q2", _docs("redis"), 1)   # 淘汰的应是 q1

        before = rr.predict_count
        await svc._rerank("q0", _docs("redis"), 1)
        assert rr.predict_count == before, "q0 被误淘汰了"


# ========== 边界与降级 ==========

class TestBoundaries:

    @pytest.mark.asyncio
    async def test_empty_documents(self):
        rr = _FakeReranker()
        assert await _service(rr)._rerank("q", [], 3) == []
        assert rr.predict_count == 0

    @pytest.mark.asyncio
    async def test_no_rerank_model(self):
        svc = RagService(vector_store=None, chat_model=None, rerank_model=None)
        docs = _docs("redis")
        assert await svc._rerank("q", docs, 1) == docs[:1]

    @pytest.mark.asyncio
    async def test_disabled_flag_skips_model(self):
        rr = _FakeReranker()
        svc = _service(rr, enable_rerank=False)
        docs = _docs("redis")
        assert await svc._rerank("q", docs, 1) == docs[:1]
        assert rr.predict_count == 0

    @pytest.mark.asyncio
    async def test_document_without_content(self):
        """缺 content 键不能让整条链路崩（缓存 key 用空串兜底）"""
        rr = _FakeReranker()
        result = await _service(rr)._rerank("q", [{"id": "d0", "metadata": {}}], 1)
        assert len(result) == 1 and "rerank_score" in result[0]

    @pytest.mark.asyncio
    async def test_none_query(self):
        rr = _FakeReranker()
        result = await _service(rr)._rerank(None, _docs("redis"), 1)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_model_failure_falls_back_to_original_order(self):
        """推理失败必须降级为原始顺序，不能抛穿到调用方"""
        svc = _service(_FailingReranker())
        docs = _docs("redis 缓存", "python 装饰器")
        result = await svc._rerank("redis", docs, 2)
        assert [d["id"] for d in result] == ["d0", "d1"]

    @pytest.mark.asyncio
    async def test_top_k_truncates_after_sorting(self):
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis", "redis redis redis", "redis redis")
        result = await svc._rerank("redis", docs, 2)
        assert len(result) == 2
        # 命中次数最多的排在前面
        assert result[0]["content"] == "redis redis redis"


# ========== 与上层管线的契约 ==========

class TestServiceContract:

    @pytest.mark.asyncio
    async def test_rerank_larger_document_count_than_top_k(self):
        """混合检索 fetch_k=20 → top_k 6 的真实形状：20 对进、6 条出"""
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs(*[f"redis 缓存 第{i}篇" for i in range(20)])

        result = await svc._rerank("redis 缓存", docs, 6)
        assert len(result) == 6
        assert rr.predict_count == 1
        assert len(rr.calls[0]) == 20

    @pytest.mark.asyncio
    async def test_does_not_mutate_input_list_order(self):
        """documents 列表本身会被排序（既有行为），但调用方传的是自己的副本"""
        rr = _FakeReranker()
        svc = _service(rr)
        docs = _docs("redis", "redis redis redis")
        original_ids = [d["id"] for d in docs]
        await svc._rerank("redis", docs, 2)
        assert sorted(d["id"] for d in docs) == sorted(original_ids)
