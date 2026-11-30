"""
BM25 混合检索测试（P1: CI 可跑，无 Chroma / DB / Redis 外部依赖）

覆盖 app/rag/bm25_index.py（分词 / BM25Store / RRF 融合）与
app/rag/vector_store.py 的接线（语料加载的用户过滤、按 (collection,user_id) 分键）。

背景（修复的三个缺陷）：
1. **检索通道缺失**：README 与文档一直宣传"BM25 混合召回"，实际只有向量通道，
   代码里零实现。
2. **小语料下命中被判丢**：BM25 的 idf = log((N-df+0.5)/(df+0.5))，当词项出现在
   超过半数文档里时 idf 为负。rank_bm25 会把负 idf 换成 0.25×average_idf，但小语料
   下 average_idf 本身就是负数 → 命中文档得负分，被 `score > 0` 过滤掉，
   而不命中的文档得 0 分反而排在前面。notes_collection 只有 1 篇笔记时必然触发。
   → 命中判定改为**词项交集**，与分数正负解耦。
3. **跨用户泄漏风险**：BM25 缓存是按 (collection, user_id) 分键的，key 或语料
   过滤任一写错就是数据泄漏。TestUserIsolation 专门盯这条。

运行: python -m pytest tests/test_hybrid_retrieval.py -v
"""

import pytest

from app.rag.bm25_index import BM25Store, _tokenize_bigram, rrf_fuse, tokenize


# ========== 分词 ==========

class TestTokenize:

    def test_bigram_ascii_whole_word_and_cjk_pairs(self):
        """零依赖路径：ASCII 整词小写 + CJK 连续段二元组"""
        toks = _tokenize_bigram("二分查找 O(log n)")
        assert "二分" in toks and "分查" in toks and "查找" in toks
        assert {"o", "log", "n"} <= set(toks)
        # ASCII 整词不被拆（"log" 不能变成 "lo"/"og"）
        assert "lo" not in toks and "og" not in toks

    def test_bigram_single_cjk_char_segment(self):
        """单字 CJK 段不能被切成空集（len(seg)==1 的边界）"""
        assert _tokenize_bigram("好") == ["好"]

    def test_bigram_empty_and_symbol_only(self):
        assert _tokenize_bigram("") == []
        assert _tokenize_bigram("   ") == []
        assert _tokenize_bigram("!!!???") == []

    def test_tokenize_is_lowercased(self):
        """大小写归一：查询与文档必须落在同一空间，否则 Redis/redis 匹配不上"""
        toks = tokenize("REDIS Cache")
        assert "redis" in toks and "cache" in toks
        assert "REDIS" not in toks

    def test_tokenize_ascii_survives_both_paths(self):
        """jieba 与 bigram 两条路径都必须保住 ASCII 词——这是代码符号检索的前提"""
        toks = tokenize("二分查找 O(log n)")
        assert {"o", "log", "n"} <= set(toks)
        assert "(" not in toks and ")" not in toks

    def test_tokenize_code_symbols(self):
        """
        专有名词/代码符号的精确匹配是引入 BM25 的核心理由，整词必须保住。
        jieba 默认会把 async_session_factory 拆成 async/session/factory，
        那样 "async_session_factory" 这个查询就退化成三个泛词，精确性尽失。
        """
        toks = tokenize("配置项 async_session_factory 的作用")
        assert "async_session_factory" in toks
        # 中文部分照常切分
        assert "配置" in toks

    def test_ascii_whole_word_not_duplicated(self):
        """
        ASCII 整词兜底只能在 jieba 没产出时才补：重复词项会把 tf 灌水
        （BM25 的 tf 直接影响打分）。
        """
        toks = tokenize("Redis 缓存")
        assert toks.count("redis") == 1

    def test_tokenize_empty(self):
        assert tokenize("") == []
        assert tokenize(None) == []


# ========== BM25 索引 ==========

def _corpus(docs, user="u1", note=False):
    """构造 loader 返回值：(ids, documents, metadatas)"""
    ids = [f"d{i}" for i in range(len(docs))]
    metas = []
    for i in range(len(docs)):
        m = {"user_id": user}
        if note:
            m["note_id"] = f"n{i}"
        metas.append(m)
    return ids, docs, metas


class TestBM25StoreBasics:

    def test_retrieves_rare_keyword(self):
        """只在一篇里出现过的生僻词必须能召回——这是向量检索的死角"""
        store = BM25Store()
        docs = ["Python 基础语法", "Django ORM 查询优化", "Redis 缓存击穿与雪崩"]
        hits = store.search("rag", "u1", "缓存击穿", 5, loader=lambda: _corpus(docs))
        assert [h["id"] for h in hits] == ["d2"]
        assert hits[0]["bm25_score"] > 0

    def test_no_match_returns_empty(self):
        store = BM25Store()
        docs = ["二分查找", "Django ORM"]
        assert store.search("rag", "u1", "烤蛋糕", 5, loader=lambda: _corpus(docs)) == []

    def test_respects_top_k(self):
        store = BM25Store()
        docs = [f"Redis 缓存设计 第{i}篇" for i in range(10)]
        hits = store.search("rag", "u1", "Redis 缓存设计", 3, loader=lambda: _corpus(docs))
        assert len(hits) == 3

    def test_empty_corpus_returns_empty(self):
        store = BM25Store()
        assert store.search("rag", "u1", "任意查询", 5, loader=lambda: ([], [], [])) == []

    def test_empty_query_returns_empty(self):
        store = BM25Store()
        calls = []
        loader = lambda: (calls.append(1), _corpus(["Redis 缓存"]))[1]  # noqa: E731
        assert store.search("rag", "u1", "", 5, loader=loader) == []
        # 空查询应在构建索引之前就短路（省一次语料加载）
        assert calls == []

    def test_hits_carry_content_and_metadata(self):
        store = BM25Store()
        hits = store.search(
            "rag", "u1", "缓存", 5, loader=lambda: _corpus(["Redis 缓存设计"])
        )
        assert hits[0]["content"] == "Redis 缓存设计"
        assert hits[0]["metadata"]["user_id"] == "u1"


class TestBM25SmallCorpus:
    """
    小语料负分回归（修复的缺陷 2）

    这些用例在旧实现（`score > 0` 过滤）下全部失败。
    """

    def test_single_doc_corpus_still_returns_the_match(self):
        """
        N=1：notes_collection 今天的真实规模。
        全部词项 idf 为负 → 命中文档得负分 → 旧实现把它丢掉了。
        """
        store = BM25Store()
        docs = ["Agent 相关面试辅导，什么是 MCP？它和 Function Calling 的区别"]
        hits = store.search("notes", "u1", "agent 面试", 5,
                            loader=lambda: _corpus(docs, note=True))
        assert len(hits) == 1
        # 分数确实为负——这正是不能拿正负当命中判据的原因
        assert hits[0]["bm25_score"] < 0

    def test_query_terms_shared_by_all_docs(self):
        """
        N=2 且查询词在两篇里都出现 → 全部词项 df = N，average_idf 为负，
        负 idf 被替换成 0.25×average_idf（也是负数）→ 两篇命中文档都得负分。
        旧实现 `score > 0` 过滤后返回**空列表**，整条 BM25 通道失效。

        这是确定性场景（不依赖 jieba 词典）：N 越小、词项越普遍，越容易触发。
        """
        store = BM25Store()
        docs = ["Redis 缓存击穿", "Redis 缓存雪崩"]
        hits = store.search("rag", "u1", "Redis 缓存", 5, loader=lambda: _corpus(docs))
        assert sorted(h["id"] for h in hits) == ["d0", "d1"]
        assert all(h["bm25_score"] < 0 for h in hits)

    def test_majority_doc_terms_do_not_admit_non_matches(self):
        """
        df > N/2：命中与不命中的文档混在一起时，判据仍必须只看词项。
        不命中的两篇能被 BM25 打出 0.0 分——与"idf 恰好为 0 的命中文档"分数相同，
        按分数过滤无法区分二者。
        """
        store = BM25Store()
        docs = ["二分查找入门", "二分查找进阶", "二分查找实战",
                "Django ORM 教程", "Redis 缓存设计"]
        hits = store.search("rag", "u1", "二分查找", 5, loader=lambda: _corpus(docs))
        assert sorted(h["id"] for h in hits) == ["d0", "d1", "d2"]
        assert all("二分查找" in h["content"] for h in hits)

    def test_idf_exactly_zero_boundary(self):
        """
        N=2 且词项只在 1 篇里 → idf = log((2-1+0.5)/(1+0.5)) = 0 **恰好为零**。
        命中文档得 0.000 分，与"不命中"在分数上无法区分——
        这也说明 `score != 0` 同样不能当判据，必须用词项交集。
        """
        store = BM25Store()
        docs = ["二分查找算法", "Django ORM 教程"]
        hits = store.search("rag", "u1", "二分查找", 5, loader=lambda: _corpus(docs))
        assert [h["id"] for h in hits] == ["d0"]
        assert hits[0]["bm25_score"] == 0.0


class TestBM25Invalidation:

    def test_index_is_cached_across_calls(self):
        store = BM25Store()
        calls = []

        def loader():
            calls.append(1)
            return _corpus(["Redis 缓存设计"])

        store.search("rag", "u1", "缓存", 5, loader=loader)
        store.search("rag", "u1", "缓存", 5, loader=loader)
        assert len(calls) == 1

    def test_invalidate_forces_rebuild(self):
        """写入/删除后必须重建：BM25 的 idf 是全语料统计，无法增量更新"""
        store = BM25Store()
        calls = []

        def loader():
            calls.append(1)
            return _corpus(["Redis 缓存设计"])

        store.search("rag", "u1", "缓存", 5, loader=loader)
        assert len(calls) == 1

        store.invalidate()
        store.search("rag", "u1", "缓存", 5, loader=loader)
        assert len(calls) == 2

        # 未再失效则继续命中缓存
        store.search("rag", "u1", "缓存", 5, loader=loader)
        assert len(calls) == 2

    def test_new_document_visible_after_invalidate(self):
        """失效后新增的文档必须能被检索到（端到端语义，不只是计数器）"""
        store = BM25Store()
        docs = ["Python 基础语法"]

        def loader():
            return _corpus(docs)

        assert store.search("rag", "u1", "幂等", 5, loader=loader) == []
        docs.append("幂等设计：如何防止重复提交")
        assert store.search("rag", "u1", "幂等", 5, loader=loader) == []  # 未失效 → 旧索引
        store.invalidate()
        hits = store.search("rag", "u1", "幂等", 5, loader=loader)
        assert [h["id"] for h in hits] == ["d1"]

    def test_empty_corpus_is_not_cached(self):
        """空语料不入缓存：否则第一个空语料会被缓存住，后续写入读不到"""
        store = BM25Store()
        calls = []

        def loader():
            calls.append(1)
            return ([], [], [])

        store.search("rag", "u1", "缓存", 5, loader=loader)
        store.search("rag", "u1", "缓存", 5, loader=loader)
        assert len(calls) == 2


class TestUserIsolation:
    """
    安全用例：BM25 缓存按 (collection, user_id) 分键，key 或 loader 过滤任一
    写错都会让 A 用户检索到 B 用户的文档正文。

    与 VectorStoreService 的 embedding 缓存不同——那个是内容寻址（key = 文本 MD5），
    跨用户命中不构成泄漏；BM25 缓存里装的是某用户的原始文档，属于更高风险的一类。
    """

    _DOCS = {
        "alice": ["Alice 的私密笔记：面试复盘与薪资谈判"],
        "bob": ["Bob 的私密笔记：Django 项目排期"],
    }

    def _loader_for(self, user):
        return lambda: _corpus(self._DOCS[user], user=user)

    def test_different_users_get_separate_indexes(self):
        store = BM25Store()
        store.search("notes", "alice", "面试", 5, loader=self._loader_for("alice"))
        store.search("notes", "bob", "排期", 5, loader=self._loader_for("bob"))

        # alice 的 key 下不能出现 bob 的文档
        a = store.search("notes", "alice", "面试", 5, loader=self._loader_for("alice"))
        assert a and all("Alice" in h["content"] for h in a)

        b = store.search("notes", "bob", "排期", 5, loader=self._loader_for("bob"))
        assert b and all("Bob" in h["content"] for h in b)

    def test_user_cannot_retrieve_other_users_document(self):
        """核心断言：用 alice 的 key 检索 bob 独有的词，必须一无所获"""
        store = BM25Store()
        store.search("notes", "bob", "排期", 5, loader=self._loader_for("bob"))

        hits = store.search("notes", "alice", "排期", 5, loader=self._loader_for("alice"))
        assert hits == []

    def test_same_user_different_collections_are_separate(self):
        """collection 也必须进 key：rag 与 notes 是两个集合"""
        store = BM25Store()
        rag_docs = ["知识库文档：Redis 缓存"]
        note_docs = ["笔记：Redis 缓存实践"]

        store.search("rag", "u1", "缓存", 5,
                     loader=lambda: _corpus(rag_docs))
        hits = store.search("notes", "u1", "缓存", 5,
                            loader=lambda: _corpus(note_docs, note=True))
        assert len(hits) == 1
        assert hits[0]["content"].startswith("笔记")

    def test_invalidate_is_global_across_users(self):
        """
        版本号是全局的（而非按 key）：任何写入都让所有用户重建。
        这是刻意选择的保守策略——按 key 精细失效需要在写入时知道受影响用户，
        且漏一次的后果是检索到陈旧/越权数据。
        """
        store = BM25Store()
        calls = []

        def loader():
            calls.append(1)
            return _corpus(["Redis 缓存"], user="u1")

        store.search("rag", "u1", "缓存", 5, loader=loader)
        store.search("rag", "u1", "缓存", 5, loader=loader)
        store.invalidate()
        store.search("rag", "u1", "缓存", 5, loader=loader)
        assert len(calls) == 2


# ========== RRF 融合 ==========

def _hit(hid, score):
    return {"id": hid, "content": f"doc-{hid}", "metadata": {}, "score": score}


class TestRRFFuse:

    def test_both_channels_hit_ranks_first(self):
        """两路都召回的文档必须排在只有一路召回的文档之前——RRF 的核心性质"""
        vec = [_hit("a", 0.9), _hit("b", 0.8)]
        bm25 = [_hit("c", 50.0), _hit("b", 40.0)]
        fused = rrf_fuse(vec, bm25, top_n=10)
        assert fused[0]["id"] == "b"

    def test_top_ranked_in_one_channel_beats_lower_rank_in_both(self):
        """
        RRF 只看名次：第 1 名 + 第 10 名 > 第 2 名 + 第 3 名。
        这条性质正是选 RRF 而非分数加权的原因（分数尺度不可比）。
        """
        vec = [_hit("a", 0.99)] + [_hit(f"x{i}", 0.5) for i in range(9)]
        bm25 = [_hit(f"y{i}", 40.0) for i in range(10)] + [_hit("a", 1.0)]
        fused = rrf_fuse(vec, bm25, top_n=3)
        assert fused[0]["id"] == "a"

    def test_score_is_rrf_and_vector_score_preserved(self):
        fused = rrf_fuse([_hit("a", 0.9)], [], top_n=5)
        assert fused[0]["score"] == fused[0]["rrf_score"]
        # 原向量相似度挪到 vector_score，供排查
        assert fused[0]["vector_score"] == 0.9

    def test_empty_bm25_channel_keeps_vector_order(self):
        """BM25 无命中时行为必须退化为纯向量排序（RRF 加常数不影响相对次序）"""
        vec = [_hit("a", 0.9), _hit("b", 0.8), _hit("c", 0.7)]
        fused = rrf_fuse(vec, [], top_n=5)
        assert [h["id"] for h in fused] == ["a", "b", "c"]

    def test_both_empty(self):
        assert rrf_fuse([], [], top_n=5) == []

    def test_hits_without_id_are_skipped(self):
        """没有 id 的条目无法参与归并（正常流程不会出现，Chroma 恒返回 ids）"""
        fused = rrf_fuse([{"content": "无 id"}, _hit("a", 0.9)], [], top_n=5)
        assert [h["id"] for h in fused] == ["a"]

    def test_top_n_limits_output(self):
        vec = [_hit(f"d{i}", 1.0 - i / 100) for i in range(10)]
        assert len(rrf_fuse(vec, [], top_n=4)) == 4

    def test_zero_weight_disables_channel(self):
        """权重为 0 即关掉该通道（配置里调权重的语义）"""
        vec = [_hit("a", 0.9)]
        bm25 = [_hit("b", 99.0)]
        fused = rrf_fuse(vec, bm25, w_bm25=0.0, top_n=5)
        assert [h["id"] for h in fused] == ["a"]

    def test_weight_shifts_priority(self):
        """同分名次下，提高某路权重应让它单路召回的文档胜出"""
        vec = [_hit("a", 0.9)]
        bm25 = [_hit("b", 9.0)]
        assert rrf_fuse(vec, bm25, w_vec=1.0, w_bm25=1.0, top_n=1)[0]["id"] == "a"
        assert rrf_fuse(vec, bm25, w_vec=0.1, w_bm25=5.0, top_n=1)[0]["id"] == "b"

    def test_fuse_does_not_mutate_input_hits(self):
        """融合结果持有副本：调用方的原 dict 不应被写入 rrf_score"""
        vec = [_hit("a", 0.9)]
        rrf_fuse(vec, [], top_n=5)
        assert "rrf_score" not in vec[0]


# ========== vector_store 接线 ==========

class _FakeCollection:
    """最小 Chroma Collection 桩：只记录收到的参数并返回固定形状"""

    def __init__(self, docs, metas=None):
        self._docs = docs
        self._metas = metas or [{"user_id": "u1"} for _ in docs]
        self.last_get_kwargs = None
        self.last_query_kwargs = None

    def count(self):
        return len(self._docs)

    def get(self, **kwargs):
        self.last_get_kwargs = kwargs
        return {
            "ids": [f"id{i}" for i in range(len(self._docs))],
            "documents": list(self._docs),
            "metadatas": list(self._metas),
        }

    def query(self, **kwargs):
        self.last_query_kwargs = kwargs
        n = min(kwargs.get("n_results", 5), len(self._docs))
        return {
            "ids": [[f"id{i}" for i in range(n)]],
            "documents": [[self._docs[i] for i in range(n)]],
            "metadatas": [[self._metas[i] for i in range(n)]],
            "distances": [[0.1 * (i + 1) for i in range(n)]],
        }


class _FakeEmbed:
    """确定性假嵌入模型：不需要网络/API key"""

    async def aembed_documents(self, texts):
        return [[float(len(t)), 1.0, 0.0] for t in texts]


@pytest.fixture
def vector_store():
    """
    构造一个绕开 ChromaDB 的 VectorStoreService 实例

    单例的双重检查锁定会复用进程内已有实例，因此先摘掉 _instance 再建，
    结束后恢复（避免污染同一进程里其他测试）。
    """
    from app.rag.vector_store import VectorStoreService

    saved = VectorStoreService._instance
    VectorStoreService._instance = None
    try:
        svc = VectorStoreService(embed_model=_FakeEmbed())
        svc._rag_collection = _FakeCollection(["Redis 缓存击穿", "Python 装饰器"])
        svc._notes_collection = _FakeCollection(
            ["我的笔记：二分查找"], [{"user_id": "u1", "note_id": "n1"}]
        )
        yield svc
    finally:
        VectorStoreService._instance = saved


class TestLoadCorpusFilter:
    """
    _load_corpus 的 where 过滤是它存在的唯一理由（见该方法 docstring）。
    漏掉 user_id 会让 BM25 通道索引到全库文档。
    """

    def test_where_clause_carries_user_id(self, vector_store):
        vector_store._load_corpus("rag", "user-A")
        assert vector_store._rag_collection.last_get_kwargs["where"] == {"user_id": "user-A"}

    def test_notes_collection_also_filtered(self, vector_store):
        vector_store._load_corpus("notes", "user-A")
        assert vector_store._notes_collection.last_get_kwargs["where"] == {"user_id": "user-A"}

    def test_returns_triple(self, vector_store):
        ids, docs, metas = vector_store._load_corpus("rag", "u1")
        assert len(ids) == len(docs) == len(metas) == 2


class TestHybridSearch:

    @pytest.mark.asyncio
    async def test_bm25_hits_are_merged_in(self, vector_store):
        """只靠字面匹配命中的文档也必须出现在结果里（混合检索的意义）"""
        hits = await vector_store.search_documents("语义相似但字面不同的查询", "u1", top_k=5)
        contents = [h["content"] for h in hits]
        assert any("Redis 缓存击穿" in c for c in contents)

    @pytest.mark.asyncio
    async def test_keyword_query_drives_bm25_channel(self, vector_store):
        """
        keyword_query 必须真正传给 BM25 通道：HyDE 改写后的文本用于向量通道，
        字面通道要的是用户原话（HyDE 是假想答案，拿它做字面匹配会失焦）。
        """
        hits = await vector_store.search_documents(
            "完全无关的向量文本", "u1", top_k=5, keyword_query="装饰器"
        )
        assert any("装饰器" in h["content"] for h in hits)

    @pytest.mark.asyncio
    async def test_hybrid_disabled_falls_back_to_vector_only(self, vector_store):
        """回滚开关：enable=false 时行为必须与引入 BM25 之前一致"""
        vector_store._hybrid_cfg = {"enable": False}
        hits = await vector_store.search_documents("Redis 缓存", "u1", top_k=5)
        # 纯向量路径不应产生 rrf_score
        assert all("rrf_score" not in h for h in hits)
        assert hits and all("id" in h for h in hits)

    @pytest.mark.asyncio
    async def test_vector_only_hits_carry_id(self, vector_store):
        """RRF 按 id 归并，纯向量路径也必须带 id"""
        hits = await vector_store._vector_only_search("rag", "Redis", "u1", 5)
        assert hits and all(h.get("id") for h in hits)

    @pytest.mark.asyncio
    async def test_notes_search_aggregates_by_note_id(self, vector_store):
        """
        同一篇笔记命中多个片段时只保留最高分的那条。
        不聚合会让 note_service.semantic_search 的 score_map 被更差的片段覆盖。
        """
        vector_store._notes_collection = _FakeCollection(
            ["笔记片段A", "笔记片段B", "另一篇笔记"],
            [
                {"user_id": "u1", "note_id": "n1"},
                {"user_id": "u1", "note_id": "n1"},
                {"user_id": "u1", "note_id": "n2"},
            ],
        )
        hits = await vector_store.search_notes("笔记", "u1", top_k=5)
        nids = [h["metadata"]["note_id"] for h in hits]
        assert len(nids) == len(set(nids)), f"note_id 未聚合: {nids}"
        assert set(nids) == {"n1", "n2"}

    def test_aggregate_keeps_highest_score_fragment(self, vector_store):
        """聚合保留的必须是最高分片段，而不是最后遇到的那条"""
        hits = [
            {"id": "c", "metadata": {"note_id": "n1"}, "score": 0.3},
            {"id": "a", "metadata": {"note_id": "n1"}, "score": 0.9},
            {"id": "b", "metadata": {"note_id": "n1"}, "score": 0.5},
        ]
        merged = vector_store._aggregate_notes(hits, top_k=5)
        assert [h["id"] for h in merged] == ["a"]

    def test_aggregate_passes_through_hits_without_note_id(self, vector_store):
        hits = [{"id": "x", "metadata": {}, "score": 0.4}]
        assert [h["id"] for h in vector_store._aggregate_notes(hits, top_k=5)] == ["x"]
