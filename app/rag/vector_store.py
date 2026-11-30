"""
向量存储服务

管理 ChromaDB 向量库的所有操作：
- 线程安全单例模式（双重检查锁定）
- 知识库文档向量化与检索
- 笔记向量双写
- 混合检索（BM25 + 向量）
- 动态权重调整
- RAG 路由决策
- MD5 去重存储
- 用户隔离（通过 metadata 过滤）
"""

import os
import time
import hashlib
import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.core.logger_handler import logger
from app.rag.bm25_index import BM25Store, rrf_fuse
from app.utils.config import get_chroma_config


class VectorStoreService:
    """
    向量存储服务（线程安全单例）

    使用双重检查锁定模式确保 ChromaDB 只有一个实例，
    避免多实例导致的并发写入冲突。

    ⚠️ 单例状态规范（生产风险分析·风险1）：本类是进程级全局单例，
    所有用户的请求共享同一实例。**禁止在实例上存储请求级状态**——
    Embedding 缓存为内容寻址（key=文本 MD5，相同文本 → 相同嵌入），
    跨用户命中不构成数据泄漏；新增字段前必须确认其语义与 user_id 无关。

    核心功能：
    - 管理两个 ChromaDB Collection：rag_collection（知识库）+ notes_collection（笔记）
    - 混合检索：向量召回 + BM25 字面召回，RRF 融合（见 app/rag/bm25_index.py）
    - RAG 路由决策（判断是否需要走 RAG 管线）
    """

    # DashScope Embedding API 单次请求最大条数
    EMBEDDING_BATCH_SIZE = 20
    
    _instance = None
    _lock = threading.Lock()
    
    def __new__(cls, *args, **kwargs):
        """双重检查锁定单例"""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
        return cls._instance
    
    def __init__(self, embed_model=None):
        """
        初始化向量存储
        
        Args:
            embed_model: LangChain Embeddings 模型实例
        """
        # 避免重复初始化
        if hasattr(self, '_initialized'):
            return
        
        self._initialized = True
        self.config = get_chroma_config()
        self.embed_model = embed_model
        self._chroma_client = None
        self._rag_collection = None
        self._notes_collection = None
        
        # Embedding 缓存：{text_hash: (embedding, timestamp)}
        # 内容寻址（key=文本 MD5，相同文本 → 相同嵌入），跨用户命中无真实泄漏；
        # 使用 OrderedDict 实现 LRU 上限，防内存无限增长（生产风险分析·风险1）
        self._embedding_cache: "OrderedDict[str, Tuple[List[float], float]]" = OrderedDict()
        self._embedding_cache_ttl = 300          # 5 分钟 TTL
        self._embedding_cache_max_entries = 10000  # LRU 上限（约 10000×8KB ≈ 80MB 封顶）

        # BM25 稀疏通道（混合检索）。
        # 与上面的 embedding 缓存不同：BM25 缓存是**按 (collection, user_id) 分键**的，
        # 每个条目里装的是该用户的文档正文——key 或 loader 过滤任一写错就是跨用户
        # 泄漏。详见 app/rag/bm25_index.py 模块 docstring 与
        # tests/test_hybrid_retrieval.py::TestUserIsolation。
        self._bm25 = BM25Store()
        self._hybrid_cfg = self.config.get("hybrid", {})

        logger.info(
            f"VectorStoreService 初始化（延迟嵌入模式，"
            f"混合检索={'开' if self._hybrid_cfg.get('enable', True) else '关'}）"
        )
    
    def _ensure_initialized(self):
        """
        确保 ChromaDB 已初始化（延迟初始化）
        
        首次调用时才真正连接 ChromaDB 和加载 Collection。
        """
        if self._rag_collection is not None:
            return
        
        try:
            import chromadb
            from chromadb.config import Settings
            
            persist_dir = self.config.get("persist_directory", "data/chroma")
            
            # 创建持久化客户端
            self._chroma_client = chromadb.PersistentClient(
                path=persist_dir,
                settings=Settings(anonymized_telemetry=False)
            )
            
            # 获取或创建 Collection
            rag_name = self.config.get("collections", {}).get("rag", "rag_collection")
            notes_name = self.config.get("collections", {}).get("notes", "notes_collection")
            
            self._rag_collection = self._chroma_client.get_or_create_collection(
                name=rag_name, metadata={"hnsw:space": "cosine"}
            )
            self._notes_collection = self._chroma_client.get_or_create_collection(
                name=notes_name, metadata={"hnsw:space": "cosine"}
            )

            logger.info(
                f"ChromaDB 初始化完成: rag={rag_name}({self._rag_collection.count()}条), "
                f"notes={notes_name}({self._notes_collection.count()}条)"
            )

            # 维度漂移防护（2026-08-22）：集合维度与当前 embedding 模型输出不一致时
            # 直接给出可执行的明确错误，替代运行期晦涩的 InvalidArgumentError
            self._check_embedding_dimension()

        except Exception as e:
            logger.error(f"ChromaDB 初始化失败: {e}")
            raise

    def _check_embedding_dimension(self) -> None:
        """
        维度一致性检查（防 embedding 模型更换导致向量库维度漂移）

        - 非空集合取首条向量的实际维度，与当前 embed_model 的输出维度比对
        - 空集合跳过（首次写入时自然定维）
        - 不一致时抛 RuntimeError，提示运行迁移脚本或恢复原模型配置
        """
        if self.embed_model is None:
            return

        for name, col in (("rag", self._rag_collection), ("notes", self._notes_collection)):
            if col.count() == 0:
                continue
            peek = col.peek(1)
            stored = peek.get("embeddings")
            if stored is None or len(stored) == 0:
                continue
            stored_dim = stored[0].shape[0] if hasattr(stored[0], "shape") else len(stored[0])

            probe = self.embed_model.embed_documents(["__embedding_dim_probe__"])
            if not probe:
                continue
            model_dim = len(probe[0])
            model_name = getattr(self.embed_model, "model", "未知模型")

            if model_dim != stored_dim:
                raise RuntimeError(
                    f"向量库维度不匹配：集合 {name} 为 {stored_dim} 维，"
                    f"当前 embedding 模型 {model_name} 输出 {model_dim} 维。"
                    f"请运行 python scripts/manual/migrate_embeddings_2560.py 迁移向量库，"
                    f"或将 DASHSCOPE_EMBED_MODEL 恢复为建库时的模型。"
                )
            logger.info(f"Embedding 维度一致性检查通过: {name}={stored_dim} 维")
    
    async def upsert_document(
        self,
        documents: List[str],
        metadatas: List[dict],
        ids: List[str],
        collection: str = "rag"
    ) -> None:
        """
        批量写入/更新向量到 ChromaDB
        
        Args:
            documents: 文本内容列表
            metadatas: 元数据列表（包含 user_id 等）
            ids: 向量 ID 列表
            collection: 目标集合（"rag" 或 "notes"）
        """
        self._ensure_initialized()
        
        target = self._rag_collection if collection == "rag" else self._notes_collection
        
        # 生成嵌入向量
        embeddings = await self._generate_embeddings(documents)
        
        # 批量 upsert
        target.upsert(
            ids=ids,
            documents=documents,
            metadatas=metadatas,
            embeddings=embeddings,
        )

        # BM25 索引失效（BM25Okapi 的 idf 依赖全语料，无法增量更新，只能整份重建）
        self._bm25.invalidate()

        logger.debug(f"向量写入完成: collection={collection}, count={len(ids)}")

    async def upsert_note_chunks(
        self,
        note_id: str,
        documents: List[str],
        metadatas: List[dict],
        ids: List[str],
    ) -> None:
        """
        写入笔记分片（notes 集合），并清理该笔记的陈旧分片

        为什么收成一个方法，而不是让调用方「先删旧再写新」：
        删除与写入之间存在检索空窗，期间该笔记完全搜不到（用户刚保存就搜索会
        搜不到自己的笔记）。这里**先写新分片、再删旧分片**——任一时刻都至少
        有一份可检索的副本，且写失败时旧数据仍在。

        陈旧分片必须清掉：笔记被编辑后分片数会变（5 片 → 3 片），
        残留的 note_x_3 / note_x_4 是**旧正文**，会被检索到并当作引用展示给用户。

        Args:
            note_id: 笔记 ID（metadata 中的 note_id 由调用方放入 metadatas）
            documents: 分片正文列表
            metadatas: 分片元数据列表
            ids: 分片 ID 列表（形如 note_{note_id}_{i}）
        """
        self._ensure_initialized()

        await self.upsert_document(documents, metadatas, ids, collection="notes")

        # 清理本次未覆盖的旧分片（含旧格式的整篇 ID note_{id}）
        existing = self._notes_collection.get(where={"note_id": note_id}, include=[])
        keep = set(ids)
        stale = [i for i in (existing.get("ids") or []) if i not in keep]
        if stale:
            self._notes_collection.delete(ids=stale)
            self._bm25.invalidate()
            logger.info(f"笔记陈旧分片已清理: note_id={note_id}, count={len(stale)}")
    
    async def _vector_only_search(
        self, collection: str, query: str, user_id: str, top_k: int
    ) -> List[dict]:
        """
        纯向量检索（混合检索的向量通道，也是 hybrid.enable=false 时的全部逻辑）

        返回条目里带 "id" —— Chroma 无论 include 什么都返回 ids，
        这是后续 RRF 按 id 归并的前提，缺了它两路结果无法对齐。
        """
        target = self._rag_collection if collection == "rag" else self._notes_collection

        query_embedding = await self._generate_embeddings([query])

        results = target.query(
            query_embeddings=query_embedding,
            n_results=top_k,
            where={"user_id": user_id},
            include=["documents", "metadatas", "distances"],
        )

        formatted = []
        if results and results["documents"]:
            for i, doc in enumerate(results["documents"][0]):
                meta = results["metadatas"][0][i] if results["metadatas"] else {}
                formatted.append({
                    "id": results["ids"][0][i],
                    "content": doc,
                    "metadata": meta,
                    "note_id": meta.get("note_id", "") if collection == "notes" else "",
                    "score": 1 - (results["distances"][0][i] if results["distances"] else 1),
                })

        return formatted

    def _load_corpus(
        self, collection: str, user_id: str
    ) -> Tuple[List[str], List[str], List[dict]]:
        """
        BM25 语料加载器：取该用户在该集合下的全部片段

        ⚠️ where 过滤是本方法存在的唯一理由——漏掉 user_id 会让 BM25 通道
        索引到其他用户的文档（向量通道的隔离原本由 query 的 where 保证，
        BM25 没有等价机制，必须在这里自己做）。
        """
        target = self._rag_collection if collection == "rag" else self._notes_collection
        res = target.get(where={"user_id": user_id}, include=["documents", "metadatas"])
        return (
            res.get("ids") or [],
            res.get("documents") or [],
            res.get("metadatas") or [],
        )

    def _aggregate_notes(self, hits: List[dict], top_k: int) -> List[dict]:
        """
        笔记结果按 note_id 聚合：一篇笔记只保留得分最高的那个片段

        笔记入库是切片存储（见 note_service._build_note_chunks），同一篇可能命中
        多个片段。不聚合会有两个后果：
        1. note_service.semantic_search 的 score_map 以 note_id 为键，
           后写的更差片段会覆盖掉最好片段的分数；
        2. rag_service 的笔记候选槽位会被同一篇笔记占满。
        """
        best: Dict[str, dict] = {}
        passthrough: List[dict] = []
        for h in hits:
            nid = (h.get("metadata") or {}).get("note_id") or h.get("note_id")
            if not nid:
                passthrough.append(h)
                continue
            cur = best.get(nid)
            if cur is None or h.get("score", 0) > cur.get("score", 0):
                best[nid] = h

        merged = list(best.values()) + passthrough
        merged.sort(key=lambda x: x.get("score", 0), reverse=True)
        return merged[:top_k]

    async def _hybrid_search(
        self, collection: str, query: str, user_id: str, top_k: int,
        keyword_query: Optional[str] = None
    ) -> List[dict]:
        """
        混合检索：向量 + BM25 双路召回 → RRF 融合

        Args:
            query: 向量通道的查询文本（可能被 HyDE 改写）
            keyword_query: BM25 通道的查询文本，**必须是用户原始查询**。
                HyDE 生成的是"假设性回答"，用它做字面匹配会严重失焦
                （生成文本里的高频词会把真正的关键词淹掉），因此两路刻意用不同文本。
                None 表示退回用 query。
        """
        aggregate = collection == "notes" and self._hybrid_cfg.get("notes_aggregate", True)

        if not self._hybrid_cfg.get("enable", True):
            # 纯向量回退路径（hybrid.enable=false）。
            # 笔记仍要多取候选再聚合：分片入库后，top_k 个片段可能全部来自同一篇
            # 笔记，直接截断会让返回条数少于 top_k（聚合是分片带来的新需求，
            # 与 BM25 开关无关，因此不受 enable 控制）。
            fetch_k = max(int(self._hybrid_cfg.get("fetch_k", 20)), top_k) if aggregate else top_k
            hits = await self._vector_only_search(collection, query, user_id, fetch_k)
        else:
            fetch_k = max(int(self._hybrid_cfg.get("fetch_k", 20)), top_k)

            vec_hits = await self._vector_only_search(collection, query, user_id, fetch_k)
            bm25_hits = self._bm25.search(
                collection, user_id, keyword_query or query, fetch_k,
                loader=lambda: self._load_corpus(collection, user_id),
            )

            hits = rrf_fuse(
                vec_hits, bm25_hits,
                k=int(self._hybrid_cfg.get("rrf_k", 60)),
                w_vec=float(self._hybrid_cfg.get("vector_weight", 1.0)),
                w_bm25=float(self._hybrid_cfg.get("bm25_weight", 1.0)),
                top_n=top_k,
            )

            logger.debug(
                f"混合检索[{collection}]: vec={len(vec_hits)} bm25={len(bm25_hits)} → {len(hits)}"
            )

        if collection == "notes":
            # 归一化顶层 note_id：BM25 通道的条目只在 metadata 里带 note_id，
            # 而调用方 note_service.semantic_search 读的是顶层键（r["note_id"]）。
            # 不归一化时，"仅 BM25 命中的分片"会让那里抛 KeyError。
            for h in hits:
                nid = (h.get("metadata") or {}).get("note_id")
                if nid:
                    h["note_id"] = nid
                else:
                    h.setdefault("note_id", "")

            if aggregate:
                hits = self._aggregate_notes(hits, top_k)

        return hits

    async def search_documents(
        self, query: str, user_id: str, top_k: int = 5,
        keyword_query: Optional[str] = None
    ) -> List[dict]:
        """
        搜索知识库文档（向量 + BM25 混合检索，按 user_id 隔离）

        Args:
            query: 查询文本（向量通道）
            user_id: 用户 ID（用于过滤，两个通道都必须带）
            top_k: 返回结果数量
            keyword_query: BM25 通道的查询文本，默认同 query；
                调用方若用了 HyDE，应把用户原始问题传进来

        Returns:
            [{"id", "content", "metadata", "score", "rrf_score", "vector_score"}, ...]
            score 为 RRF 融合分（重排序不可用时的兜底排序依据）
        """
        self._ensure_initialized()
        return await self._hybrid_search("rag", query, user_id, top_k, keyword_query)

    async def search_notes(
        self, query: str, user_id: str, top_k: int = 5,
        keyword_query: Optional[str] = None
    ) -> List[dict]:
        """
        语义搜索笔记（向量 + BM25 混合检索，结果按 note_id 聚合）

        Args:
            query: 查询文本（向量通道）
            user_id: 用户 ID
            top_k: 返回结果数量
            keyword_query: BM25 通道的查询文本，默认同 query

        Returns:
            检索结果列表，同一篇笔记最多出现一次
        """
        self._ensure_initialized()
        return await self._hybrid_search("notes", query, user_id, top_k, keyword_query)


    async def delete_document_vectors(self, document_id: str) -> None:
        """
        删除知识库文档的向量（按 document_id）
        
        Args:
            document_id: 文档 ID
        """
        self._ensure_initialized()
        
        # 查找匹配的向量 ID
        results = self._rag_collection.get(
            where={"document_id": str(document_id)},
            include=[]
        )
        
        if results and results["ids"]:
            self._rag_collection.delete(ids=results["ids"])
            self._bm25.invalidate()
            logger.info(f"知识库向量删除: document_id={document_id}, count={len(results['ids'])}")
    
    async def delete_note_vectors(self, note_id: str) -> None:
        """
        删除笔记的向量
        
        Args:
            note_id: 笔记 ID
        """
        self._ensure_initialized()
        
        results = self._notes_collection.get(
            where={"note_id": note_id},
            include=[]
        )
        
        if results and results["ids"]:
            self._notes_collection.delete(ids=results["ids"])
            self._bm25.invalidate()
            logger.info(f"笔记向量删除: note_id={note_id}")
    
    async def compute_route_score(self, query: str) -> float:
        """
        计算 RAG 路由决策分数
        
        通过查询向量与知识库 Top-1 的 L2 距离判断是否需要 RAG 管线。
        分数越低表示查询与知识库越相关。
        
        Args:
            query: 用户查询
            
        Returns:
            路由分数（L2 距离，越小越相关）
        """
        self._ensure_initialized()
        
        threshold = float(os.getenv("RAG_ROUTE_THRESHOLD", "0.5"))
        
        query_embedding = await self._generate_embeddings([query])
        
        results = self._rag_collection.query(
            query_embeddings=query_embedding,
            n_results=1,
            include=["distances"]
        )
        
        if results and results["distances"] and results["distances"][0]:
            return results["distances"][0][0]
        
        return float('inf')  # 无结果时不进入 RAG
    
    async def _generate_embeddings(self, texts: List[str]) -> List[List[float]]:
        """
        生成文本的嵌入向量（带 LRU 缓存）
        
        相同文本在 TTL 内直接返回缓存结果，避免重复 API 调用。
        
        Args:
            texts: 文本列表
            
        Returns:
            嵌入向量列表
        """
        if self.embed_model is None:
            raise RuntimeError("Embedding 模型未初始化")
        
        now = time.time()
        results: List[List[float]] = []
        texts_to_embed: List[str] = []
        indices_to_fill: List[int] = []  # 需要回填的索引
        
        # 检查缓存（命中时 move_to_end 维持 LRU 顺序）
        for i, text in enumerate(texts):
            cache_key = hashlib.md5(text.encode()).hexdigest()
            cached = self._embedding_cache.get(cache_key)
            if cached and (now - cached[1]) < self._embedding_cache_ttl:
                results.append(cached[0])
                self._embedding_cache.move_to_end(cache_key)
            else:
                results.append([])  # 占位
                texts_to_embed.append(text)
                indices_to_fill.append(i)
        
        # 分批生成未缓存的 embedding（DashScope API 单次上限 20 条）
        if texts_to_embed:
            new_embeddings: List[List[float]] = []
            batch_size = self.EMBEDDING_BATCH_SIZE
            total_batches = (len(texts_to_embed) + batch_size - 1) // batch_size
            
            for batch_idx in range(total_batches):
                start = batch_idx * batch_size
                end = start + batch_size
                batch_texts = texts_to_embed[start:end]
                
                batch_embeddings = await self.embed_model.aembed_documents(batch_texts)
                new_embeddings.extend(batch_embeddings)
                
                logger.debug(
                    f"Embedding 分批生成: {batch_idx + 1}/{total_batches}, "
                    f"本批 {len(batch_texts)} 条"
                )
            
            for idx, text, emb in zip(indices_to_fill, texts_to_embed, new_embeddings):
                results[idx] = emb
                cache_key = hashlib.md5(text.encode()).hexdigest()
                self._embedding_cache[cache_key] = (emb, now)
                self._embedding_cache.move_to_end(cache_key)
            # LRU 淘汰：超出上限时弹出最久未使用的条目
            while len(self._embedding_cache) > self._embedding_cache_max_entries:
                self._embedding_cache.popitem(last=False)
            logger.debug(
                f"Embedding 缓存命中 {len(texts) - len(texts_to_embed)}/{len(texts)}, "
                f"共 {total_batches} 批"
            )
        
        return results
    
    def get_collection_count(self, collection: str = "rag") -> int:
        """
        获取 Collection 中的向量数量
        
        Args:
            collection: 集合名称（"rag" 或 "notes"）
            
        Returns:
            向量数量
        """
        self._ensure_initialized()
        target = self._rag_collection if collection == "rag" else self._notes_collection
        return target.count()

