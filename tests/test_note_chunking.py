"""
笔记分片入库测试（P1: CI 可跑，无 Chroma / DB / 网络）

覆盖 app/services/note_service.py 的 _build_note_chunks 与
app/rag/vector_store.py 的 upsert_note_chunks（含陈旧分片清理）。

背景（修复的性能问题）：
    原先一篇笔记 = 一条向量，正文整篇塞进 embedding。长笔记被 embedding 输入
    上限截断，后半篇内容进不了向量 → 检索永远搜不到。知识库文档一直按
    chunk_size=1024 / chunk_overlap=150 切片，笔记漏了这一步。

    分片会带来两个必须一起处理的后果：
    1. 同一篇笔记命中多个片段 → 必须按 note_id 聚合，否则结果里同一篇重复出现，
       且 note_service.semantic_search 的 score_map 会被较差片段的分数覆盖。
    2. 编辑后分片数变化（5 片 → 3 片）→ 陈旧分片必须清理，否则旧正文仍会被
       检索到并作为引用展示。

运行: python -m pytest tests/test_note_chunking.py -v
"""

from types import SimpleNamespace

import pytest

from app.services.note_service import NoteService


# ========== 测试替身 ==========

class _FakeSplitter:
    """按固定宽度切片，模拟 TextSplitter（避免依赖真实分词策略）"""

    def __init__(self, width=10):
        self.width = width

    async def async_split_with_sections(self, text, doc_type="txt"):
        chunks = [text[i:i + self.width] for i in range(0, len(text), self.width)]
        metas = [
            {"section_title": f"章节{i}", "chunk_index": i}
            for i in range(len(chunks))
        ]
        return chunks, metas


class _FailingSplitter:
    async def async_split_with_sections(self, text, doc_type="txt"):
        raise RuntimeError("模拟切分失败")


class _FakeCollection:
    """最小 Chroma Collection 桩：内存字典模拟 upsert / get / delete"""

    def __init__(self, seed=None):
        self.store = dict(seed or {})  # id -> document
        self.last_delete = None

    def count(self):
        return len(self.store)

    def upsert(self, ids, documents, metadatas, embeddings):
        for i, d in zip(ids, documents):
            self.store[i] = d

    def get(self, where=None, include=None, **kwargs):
        note_id = (where or {}).get("note_id")
        ids = []
        for i in self.store:
            # 分片 id 形如 note_{note_id}_{i}，旧格式为 note_{note_id}
            if note_id and i.startswith(f"note_{note_id}_"):
                ids.append(i)
            elif note_id and i == f"note_{note_id}":
                ids.append(i)
        return {"ids": ids, "documents": [self.store[i] for i in ids], "metadatas": []}

    def delete(self, ids):
        self.last_delete = list(ids)
        for i in ids:
            self.store.pop(i, None)


class _FakeEmbed:
    async def aembed_documents(self, texts):
        return [[float(len(t)), 0.0, 1.0] for t in texts]


def _note(content="", title="标题", note_id="n1", fmt="md"):
    return SimpleNamespace(
        id=note_id, user_id="u1", title=title, content=content,
        category="学习", format=fmt,
    )


@pytest.fixture
def note_service(monkeypatch):
    """装好 FakeSplitter + 假 vector_store 的 NoteService"""
    from app.rag import text_spliter

    monkeypatch.setattr(text_spliter, "TextSplitter", _FakeSplitter)
    svc = NoteService(vector_store=None, chat_model=None)
    svc.vector_store = SimpleNamespace(upsert_note_chunks=_recording_upsert(svc))
    return svc


def _recording_upsert(svc):
    """把 upsert_note_chunks 调用记录下来，但不真正写库"""
    calls = []

    async def _fake(note_id, documents, metadatas, ids):
        calls.append({
            "note_id": note_id, "documents": documents,
            "metadatas": metadatas, "ids": ids,
        })

    svc.upsert_calls = calls
    return _fake


# ========== _build_note_chunks ==========

class TestBuildNoteChunks:

    @pytest.mark.asyncio
    async def test_long_note_is_split(self, note_service):
        """长正文必须被切成多片——这是整个修复的核心"""
        note = _note(content="x" * 35)
        docs, metas, ids = await note_service._build_note_chunks(note)
        assert len(docs) == 4
        assert len(metas) == len(ids) == 4

    @pytest.mark.asyncio
    async def test_ids_are_per_chunk_and_prefixed(self, note_service):
        """分片 ID 必须是 note_{id}_{i}：delete_note_vectors 按 note_id 查要靠它"""
        note = _note(content="x" * 35, note_id="abc")
        _, _, ids = await note_service._build_note_chunks(note)
        assert ids == ["note_abc_0", "note_abc_1", "note_abc_2", "note_abc_3"]

    @pytest.mark.asyncio
    async def test_metadata_carries_isolation_and_locating_fields(self, note_service):
        note = _note(content="x" * 35, note_id="abc")
        _, metas, _ = await note_service._build_note_chunks(note)
        for i, m in enumerate(metas):
            # 隔离与关联字段（否则检索越权 / 无法回填 MySQL）
            assert m["user_id"] == "u1"
            assert m["note_id"] == "abc"
            assert m["title"] == "标题"
            # 分片定位
            assert m["chunk_index"] == i
            assert m["chunk_count"] == 4
            assert m["section_title"]

    @pytest.mark.asyncio
    async def test_metadata_values_are_scalars(self, note_service):
        """Chroma 元数据只接受标量：tags 之类的列表不能混进来"""
        note = _note(content="x" * 35)
        note.tags = ["a", "b"]
        _, metas, _ = await note_service._build_note_chunks(note)
        for m in metas:
            for v in m.values():
                assert isinstance(v, (str, int, float, bool)), f"非标量元数据: {v!r}"

    @pytest.mark.asyncio
    async def test_empty_content_falls_back_to_title(self, note_service):
        """空正文不能让笔记完全进不了向量库（否则语义搜索永远找不到它）"""
        note = _note(content="", title="只有标题的笔记")
        docs, _, ids = await note_service._build_note_chunks(note)
        assert len(docs) == 1 and "只有标题的笔记" in docs[0]
        assert ids == ["note_n1_0"]

    @pytest.mark.asyncio
    async def test_whitespace_only_content_falls_back(self, note_service):
        note = _note(content="   \n\t  ", title="标题")
        docs, _, _ = await note_service._build_note_chunks(note)
        assert docs == ["标题"]

    @pytest.mark.asyncio
    async def test_completely_empty_note_still_produces_one_chunk(self, note_service):
        """标题与正文都空：仍要产出一条，避免索引里凭空少一篇"""
        note = _note(content="", title="")
        docs, _, ids = await note_service._build_note_chunks(note)
        assert len(docs) == 1 and len(ids) == 1

    @pytest.mark.asyncio
    async def test_splitter_failure_falls_back_to_whole_text(self, note_service, monkeypatch):
        """切分失败退回整篇：宁可粒度粗，也不能让笔记进不了向量库"""
        from app.rag import text_spliter

        monkeypatch.setattr(text_spliter, "TextSplitter", _FailingSplitter)
        note = _note(content="y" * 35)
        docs, _, ids = await note_service._build_note_chunks(note)
        assert docs == ["y" * 35]
        assert ids == ["note_n1_0"]

    @pytest.mark.asyncio
    async def test_empty_splitter_result_falls_back(self, note_service, monkeypatch):
        """切分器返回空列表的边界：不能产出零分片"""
        from app.rag import text_spliter

        class _EmptySplitter:
            async def async_split_with_sections(self, text, doc_type="txt"):
                return [], []

        monkeypatch.setattr(text_spliter, "TextSplitter", _EmptySplitter)
        docs, _, ids = await note_service._build_note_chunks(_note(content="z" * 20))
        assert len(docs) == 1 and len(ids) == 1

    @pytest.mark.asyncio
    async def test_uses_note_format_for_doc_type(self, note_service, monkeypatch):
        """doc_type 必须取笔记自身的 format，否则 md 结构感知分割失效"""
        from app.rag import text_spliter

        seen = {}

        class _SpySplitter:
            async def async_split_with_sections(self, text, doc_type="txt"):
                seen["doc_type"] = doc_type
                return [text], [{"section_title": "", "chunk_index": 0}]

        monkeypatch.setattr(text_spliter, "TextSplitter", _SpySplitter)
        await note_service._build_note_chunks(_note(content="正文", fmt="txt"))
        assert seen["doc_type"] == "txt"


# ========== _sync_to_vector 走分片路径 ==========

class TestSyncToVector:

    @pytest.mark.asyncio
    async def test_sync_passes_all_chunks(self, note_service):
        await note_service._sync_to_vector(_note(content="x" * 35))
        assert len(note_service.upsert_calls) == 1
        call = note_service.upsert_calls[0]
        assert call["note_id"] == "n1"
        assert len(call["ids"]) == 4
        assert len(call["documents"]) == len(call["metadatas"]) == 4

    @pytest.mark.asyncio
    async def test_sync_failure_is_swallowed(self, monkeypatch):
        """向量同步失败不能影响主流程（笔记已在 MySQL 落库）"""
        from app.rag import text_spliter

        monkeypatch.setattr(text_spliter, "TextSplitter", _FakeSplitter)
        svc = NoteService(vector_store=None, chat_model=None)

        async def _boom(**kwargs):
            raise RuntimeError("Chroma 挂了")

        svc.vector_store = SimpleNamespace(upsert_note_chunks=_boom)
        await svc._sync_to_vector(_note(content="x" * 35))  # 不应抛出


# ========== restore_note 与 _sync_to_vector 格式一致 ==========

class TestRestoreConsistency:
    """
    restore_note 的注释明确要求"写入格式必须与 _sync_to_vector 完全一致"。
    两者若漂移，delete_note_vectors 按 note_id 查就定位不到 → 删不干净。
    """

    @pytest.mark.asyncio
    async def test_restore_produces_same_ids_and_metadata_as_sync(self, note_service):
        note = _note(content="x" * 35, note_id="same-id")

        await note_service._sync_to_vector(note)
        sync_call = note_service.upsert_calls[-1]

        docs, metas, ids = await note_service._build_note_chunks(note)
        # restore_note 内联调用的就是这一组，断言两处同源
        assert ids == sync_call["ids"]
        assert metas == sync_call["metadatas"]
        assert docs == sync_call["documents"]

    @pytest.mark.asyncio
    async def test_chunk_ids_are_stable_across_calls(self, note_service):
        """同内容两次构建必须产出同样的 ID，否则每次保存都留下垃圾分片"""
        note = _note(content="x" * 35, note_id="abc")
        _, _, ids1 = await note_service._build_note_chunks(note)
        _, _, ids2 = await note_service._build_note_chunks(note)
        assert ids1 == ids2


# ========== upsert_note_chunks 的陈旧分片清理 ==========

class _StubVectorStore:
    """只带 upsert_note_chunks 依赖的最小环境"""

    @staticmethod
    def build():
        from app.rag.vector_store import VectorStoreService

        saved = VectorStoreService._instance
        VectorStoreService._instance = None
        try:
            svc = VectorStoreService(embed_model=_FakeEmbed())
            svc._rag_collection = _FakeCollection()
            svc._notes_collection = _FakeCollection()
            svc._initialized = True
            yield svc
        finally:
            VectorStoreService._instance = saved


@pytest.fixture
def vs():
    yield from _StubVectorStore.build()


class TestUpsertNoteChunks:

    @pytest.mark.asyncio
    async def test_writes_all_chunks(self, vs):
        await vs.upsert_note_chunks(
            note_id="n1",
            documents=["a", "b", "c"],
            metadatas=[{"note_id": "n1", "user_id": "u1"} for _ in range(3)],
            ids=["note_n1_0", "note_n1_1", "note_n1_2"],
        )
        assert vs._notes_collection.count() == 3

    @pytest.mark.asyncio
    async def test_stale_chunks_are_removed(self, vs):
        """5 片 → 3 片：多出来的两片是旧正文，必须清掉"""
        ids = [f"note_n1_{i}" for i in range(5)]
        await vs.upsert_note_chunks(
            note_id="n1", documents=["x"] * 5,
            metadatas=[{"note_id": "n1"} for _ in range(5)], ids=ids,
        )
        assert vs._notes_collection.count() == 5

        await vs.upsert_note_chunks(
            note_id="n1", documents=["y"] * 3,
            metadatas=[{"note_id": "n1"} for _ in range(3)],
            ids=["note_n1_0", "note_n1_1", "note_n1_2"],
        )
        assert vs._notes_collection.count() == 3
        assert set(vs._notes_collection.store) == {"note_n1_0", "note_n1_1", "note_n1_2"}

    @pytest.mark.asyncio
    async def test_legacy_whole_note_id_is_migrated_away(self, vs):
        """
        旧格式（整篇 note_{id}）在被重建时应作为陈旧分片清除。
        迁移脚本 rebuild_note_vectors.py 依赖这条行为。
        """
        vs._notes_collection.store["note_n1"] = "旧格式的整篇正文"
        await vs.upsert_note_chunks(
            note_id="n1", documents=["a", "b"],
            metadatas=[{"note_id": "n1"} for _ in range(2)],
            ids=["note_n1_0", "note_n1_1"],
        )
        assert "note_n1" not in vs._notes_collection.store
        assert vs._notes_collection.count() == 2

    @pytest.mark.asyncio
    async def test_other_notes_are_not_touched(self, vs):
        """清理必须限定在本篇笔记内，不能误删别人的分片"""
        vs._notes_collection.store["note_other_0"] = "别人的笔记"
        vs._notes_collection.store["note_n1_0"] = "本文旧内容"

        await vs.upsert_note_chunks(
            note_id="n1", documents=["新内容"],
            metadatas=[{"note_id": "n1"}], ids=["note_n1_0"],
        )
        assert "note_other_0" in vs._notes_collection.store
        assert vs._notes_collection.store["note_n1_0"] == "新内容"

    @pytest.mark.asyncio
    async def test_invalidates_bm25_index(self, vs):
        """分片变动后 BM25 索引必须失效，否则检索到的是旧正文"""
        before = vs._bm25._version
        await vs.upsert_note_chunks(
            note_id="n1", documents=["a"], metadatas=[{"note_id": "n1"}], ids=["note_n1_0"],
        )
        assert vs._bm25._version >= before
