"""
RAG 核心服务

实现完整的 RAG（Retrieval-Augmented Generation）管线：
- HyDE 技术：LLM 生成假设性回答提升检索准确率
- 双源检索：同时从知识库和笔记库检索
- 重排序：CrossEncoder 对检索结果重排序
- 分批总结：Top 3 文档并发总结后合并
- 思考过程推送：通过 callback 实时推送阶段事件
"""

import asyncio
import concurrent.futures
import hashlib
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.core.logger_handler import logger

# 重排序专用线程池：CrossEncoder 无原生异步，需 run_in_executor。
# 使用独立小线程池（而非默认线程池），避免与 LLM 等任务竞争线程，
# 且重排序是 CPU 密集计算，2 个 worker 即可。
_rerank_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="rerank"
)

# HyDE 响应缓存 TTL（秒）
_HYDE_CACHE_TTL = 3600

# 重排序单文档截断长度（字符）
# 两侧都截到 512：query 侧在聊天链路里是整条用户消息（引用卡片正文可达数千字符），
# 文档侧则是 1024 字符的检索分片（chroma.yaml 的 chunk_size）。不截断会让每对都按
# 模型 max_length（8192 token）跑整段前向——CPU 上单次检索实测超过 5 分钟
# （无 GPU 时 bge-reranker-v2-m3 约 1.7s/对）。重排序只需要相对相关性，取开头即可：
# 实测 7 对 × 1024 字符约 12s，降到 512 约 6s。
_RERANK_MAX_DOC_CHARS = 512

# 重排序结果缓存：{cache_key: (score, timestamp)}，与 VectorStoreService._embedding_cache
# 同构（进程内 OrderedDict 实现 LRU + TTL）。放在模块级而非实例上：RagService 可能被
# 构造多次（chat.py:288 在 init_manager 未就绪时会当场新建），挂实例上会各存一份。
#
# 为什么不上 Redis：瓶颈是 CPU 前向（1.7s/对），Redis 省不掉这份计算，还要多一趟
# 序列化往返——与跨进程共享收益不成正比。
# 收益的诚实评估：**新查询命中率为 0**。真实收益落在 eval_runner 反复回归（同一批
# 用例重跑）与多轮追问（后半句 query 变、文档不变）这两类场景。
_rerank_cache: "OrderedDict[str, Tuple[float, float]]" = OrderedDict()
_RERANK_CACHE_TTL = 600    # 10 分钟
_RERANK_CACHE_MAX = 5000   # LRU 上限（每条 ~100 字节，封顶约 0.5MB）


def _rerank_model_id(model: Any) -> str:
    """
    重排序模型标识，用于缓存 key

    换模型后必须无法命中旧分数，因此标识要尽量唯一。CrossEncoder 各版本把模型名
    放在不同位置（v2 的 model_name_or_path / v3+ 内部 transformer 的 config），
    逐个探测；全都取不到时退回类名——那是唯一会跨模型碰撞的情形，此时宁可少命中
    也不要串味（串味的后果是排序错乱，比多算一次严重得多）。
    """
    for attr in ("model_name_or_path", "model_name"):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value:
            return value
    inner_cfg = getattr(getattr(model, "model", None), "config", None)
    value = getattr(inner_cfg, "_name_or_path", None)
    if isinstance(value, str) and value:
        return value
    return type(model).__name__



class RagService:
    """
    RAG 核心服务
    
    完整管线流程：
    1. 路由决策 → 判断是否需要 RAG
    2. HyDE → LLM 生成假设性回答
    3. 双源检索 → 知识库 + 笔记库
    4. 重排序 → CrossEncoder
    5. 分批总结 → Top 3 并发总结
    6. 注入 Agent → 作为 system_prompt 上下文
    """
    
    def __init__(
        self,
        vector_store=None,
        chat_model=None,
        rerank_model=None,
        enable_summarize: bool = False,
        enable_rerank: bool = True,
    ):
        """
        初始化 RAG 服务

        Args:
            vector_store: 向量存储服务实例
            chat_model: LLM Chat 模型
            rerank_model: CrossEncoder 重排序模型
            enable_summarize: 是否启用 LLM 文档总结（False 时用截断替代，大幅降低延迟）
            enable_rerank: 是否启用重排序（CPU 推理约 1.7s/对，无 GPU 时可关闭换速度）
        """
        self.vector_store = vector_store  # 向量存储服务
        self.chat_model = chat_model      # LLM Chat 模型
        self.rerank_model = rerank_model  # CrossEncoder 重排序模型
        self.enable_summarize = enable_summarize  # LLM 总结开关
        self.enable_rerank = enable_rerank        # 重排序开关
    
    async def query(
        self,  # 这个self是指当前类的实例对象
        query_text: str,    # 用户查询文本
        user_id: str,       # 用户 ID
        top_k: int = 3,     # 返回文档数量
        use_hyde: bool = True,  # 是否使用 HyDE 技术
        thinking_callback: Optional[Callable] = None,  # 思考过程推送回调函数
    ) -> Dict[str, Any]:  # 返回值是一个字典，包含上下文、来源和路由分数
        """
        执行完整的 RAG 查询管线
        
        Args:
            query_text: 用户查询文本
            user_id: 用户 ID
            top_k: 返回文档数量
            use_hyde: 是否使用 HyDE 技术
            thinking_callback: 思考过程推送回调函数
            
        Returns:
            {
                "context": str,          # 总结后的上下文
                "sources": List[dict],   # 引用的文档来源
                "route_score": float,    # 路由分数
            }
        """
        # 阶段 1: 推送思考状态
        await self._notify(thinking_callback, "thinking", "正在分析您的问题...")
        
        # 阶段 2: HyDE - 生成假设性回答
        hyde_text = query_text
        if use_hyde and self.chat_model:
            await self._notify(thinking_callback, "hyde", "生成假设性回答...")
            hyde_text = await self._generate_hyde(query_text, user_id)
            logger.debug(f"HyDE 生成: {hyde_text[:100]}...")
        
        # 阶段 3: 双源检索
        await self._notify(thinking_callback, "retrieval", "检索相关文档...")
        # 向量通道用 HyDE 文本，BM25 通道用**用户原始查询**：
        # HyDE 是 LLM 生成的假想答案，拿它做字面匹配会失焦（生成文本的高频词
        # 会淹掉真正的关键词），所以 keyword_query 显式传 query_text。
        rag_results, note_results = await asyncio.gather(
            self.vector_store.search_documents(
                hyde_text, user_id, top_k=top_k * 2, keyword_query=query_text
            ),
            self.vector_store.search_notes(
                hyde_text, user_id, top_k=top_k * 2, keyword_query=query_text
            ),
        )
        
        # 合并结果并标记来源
        all_results = []
        for r in rag_results:
            r["source"] = "knowledge"
            all_results.append(r)
        for r in note_results:
            r["source"] = "notes"
            all_results.append(r)
        
        if not all_results:
            await self._notify(thinking_callback, "retrieval", "未找到相关文档")
            return {"context": "", "sources": [], "route_score": float('inf')}
        
        # 阶段 4: 重排序
        await self._notify(thinking_callback, "reorder", "对检索结果重排序...")
        if self.rerank_model:
            all_results = await self._rerank(query_text, all_results, top_k)
        else:
            all_results = all_results[:top_k]
        
        # 阶段 5: 分批总结 / 轻量截断
        if self.enable_summarize:
            await self._notify(thinking_callback, "summarize", "正在总结文档内容...")
            context = await self._summarize_documents(query_text, all_results[:top_k])
        else:
            await self._notify(thinking_callback, "summarize", "截取文档内容...")
            context = self._truncate_documents(all_results[:top_k])
        
        # 构建返回结果
        sources = [
            {
                "content": r["content"][:200],
                "source": r["source"],
                "score": r.get("score", 0),
                "metadata": r.get("metadata", {}),
            }
            for r in all_results[:top_k]
        ]
        
        return {
            "context": context,
            "sources": sources,
            "route_score": 0.0,
        }
    
    async def _generate_hyde(self, query: str, user_id: str = "") -> str:
        """
        HyDE: 让 LLM 生成假设性回答

        用假设性回答去向量库检索，比直接用问题检索更准确。
        相同用户 + 相同查询命中 Redis 缓存时跳过 LLM 调用。

        Args:
            query: 用户原始查询
            user_id: 用户 ID（进入缓存键，避免跨用户命中）

        Returns:
            假设性回答文本
        """
        try:
            # 先查 Redis 缓存（缓存异常静默降级，不影响主流程）
            cache_key = self._hyde_cache_key(query, user_id)
            cached = await self._get_hyde_cache(cache_key)
            if cached:
                logger.debug(f"HyDE 命中缓存: {cache_key}")
                return cached

            prompt = (
                "请根据以下问题，生成一个假设性的回答（不需要完全准确，"
                "用于帮助检索相关文档）：\n\n"
                f"问题：{query}\n\n"
                "假设性回答："
            )

            # ainvoke 走 ChatOpenAI 的共享异步 http 客户端（连接复用），
            # 同时避免 run_in_executor 的线程切换开销
            response = await self.chat_model.ainvoke(prompt)
            result = response.content if hasattr(response, 'content') else str(response)

            # 仅缓存成功结果（LLM 失败回退原文不入缓存）
            if result and result.strip():
                await self._set_hyde_cache(cache_key, result)

            return result

        except Exception as e:
            logger.warning(f"HyDE 生成失败，使用原始查询: {e}")
            return query

    def _hyde_cache_key(self, query: str, user_id: str) -> str:
        """生成 HyDE 缓存键（含模型名，防止切换模型后命中旧缓存）"""
        model_name = getattr(self.chat_model, "model_name", "unknown")
        query_hash = hashlib.md5(query.encode("utf-8")).hexdigest()[:16]
        return f"hyde:v1:{model_name}:{user_id}:{query_hash}"

    async def _get_hyde_cache(self, key: str) -> Optional[str]:
        """读取 HyDE 缓存；Redis 异常时静默降级返回 None"""
        try:
            from app.db.redis_client import get_redis
            cached = await get_redis().get(key)
            return cached or None
        except Exception:
            return None

    async def _set_hyde_cache(self, key: str, value: str) -> None:
        """写入 HyDE 缓存；Redis 异常时静默忽略"""
        try:
            from app.db.redis_client import get_redis
            await get_redis().set(key, value, ex=_HYDE_CACHE_TTL)
        except Exception:
            pass
    
    @staticmethod
    def _rerank_cache_key(model_id: str, query_part: str, doc_part: str) -> str:
        """
        重排序缓存键（内容寻址）

        - 用**截断后的文本**（真正送进模型的内容）而非文档 ID：文档更新后 ID 不变
          但内容变，按 ID 缓存会拿到过期分数。
        - 模型名入 key：换重排序模型后不能命中旧分数。
        - 以 \\x00 分隔：避免 ("ab","c") 与 ("a","bc") 拼出同一个 key。
        """
        raw = f"{model_id}\x00{query_part}\x00{doc_part}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    async def _rerank(self, query: str, documents: List[dict], top_k: int) -> List[dict]:
        """
        使用 CrossEncoder 对检索结果重排序（带内容寻址 LRU 缓存）

        缓存命中时完全不进线程池——CPU 推理是这里唯一的瓶颈，省掉就省掉了。

        Args:
            query: 查询文本
            documents: 检索结果列表
            top_k: 返回数量

        Returns:
            重排序后的结果列表
        """
        if not documents or not self.rerank_model or not self.enable_rerank:
            return documents[:top_k]

        try:
            # 构建 (query, document) 对：两侧都按 _RERANK_MAX_DOC_CHARS 截断。
            # query 侧在聊天链路里是整条用户消息（引用卡片正文可达数千字符），
            # 不截断会让每对都按模型 max_length（8192 token）跑整段前向——实测同一批
            # 7 对，短 query 8s、整条卡片消息 107s。用户问题在消息开头（卡片拼在末尾），
            # 取开头即可；与文档侧的截断共同把单次重排序控制在秒级。
            pairs = [
                (
                    (query or "")[:_RERANK_MAX_DOC_CHARS],
                    (doc.get("content") or "")[:_RERANK_MAX_DOC_CHARS],
                )
                for doc in documents
            ]

            model_id = _rerank_model_id(self.rerank_model)
            keys = [self._rerank_cache_key(model_id, q, d) for q, d in pairs]
            now = time.time()

            # 先查缓存，把未命中的 pair 收集起来。全部命中时 miss_keys 为空，
            # 下面连线程池都不会进（原实现对空列表也会调一次 predict，白跑一趟）。
            scores_by_key: Dict[str, float] = {}
            miss_keys: "OrderedDict[str, int]" = OrderedDict()  # key -> 首个 pair 下标
            for i, key in enumerate(keys):
                entry = _rerank_cache.get(key)
                if entry is not None and (now - entry[1]) < _RERANK_CACHE_TTL:
                    scores_by_key[key] = entry[0]
                    _rerank_cache.move_to_end(key)  # 维持 LRU 顺序
                elif key not in miss_keys:
                    miss_keys[key] = i

            if miss_keys:
                # CrossEncoder 无原生异步，使用专用线程池避免与默认线程池竞争
                loop = asyncio.get_event_loop()
                miss_pairs = [pairs[i] for i in miss_keys.values()]
                # 打分接口是 predict()：compute_score 是 FlagEmbedding 的 API，
                # sentence-transformers 的 CrossEncoder 没有该方法 → 原实现每次必然
                # AttributeError 被 except 吞掉，重排序长期静默降级为原始排序。
                # predict 返回 np.ndarray（每对 1 个分数）；个别版本单对输入返回裸标量，
                # 统一成浮点列表——原先的 isinstance(list) 判定会把整个数组赋给每一篇
                # 文档，即使接口名对了排序也恒等于原顺序。
                t0 = time.perf_counter()
                raw_scores = await loop.run_in_executor(
                    _rerank_pool,
                    lambda: self.rerank_model.predict(miss_pairs)
                )
                logger.debug(
                    f"重排序完成: 未命中 {len(miss_pairs)}/{len(pairs)} 对 "
                    f"× ≤{_RERANK_MAX_DOC_CHARS} 字符, "
                    f"耗时 {(time.perf_counter() - t0) * 1000:.0f}ms（CPU 推理，无 GPU 时较慢）"
                )
                if hasattr(raw_scores, "__len__"):
                    new_scores = [float(s) for s in raw_scores]
                else:
                    new_scores = [float(raw_scores)] * len(miss_pairs)

                for key, score in zip(miss_keys, new_scores):
                    scores_by_key[key] = score
                    _rerank_cache[key] = (score, now)

                # LRU 淘汰。缓存只在事件循环线程里读写（executor 只跑纯计算），
                # 中间虽有 await，但并发协程最多重复算同一个 key，不会破坏字典结构，
                # 因此无需加锁。
                while len(_rerank_cache) > _RERANK_CACHE_MAX:
                    _rerank_cache.popitem(last=False)
            else:
                # 全部命中：一对方程都没跑，predict 完全没被调用。
                # 这行日志是缓存生效的**唯一**运行时证据——缺了它，"没有
                # 「重排序完成」日志"既可能是缓存全中，也可能是重排序被整体
                # 跳过（路由未进 RAG、enable_rerank=false、上游异常），
                # 排查时分不清这两者。
                logger.debug(f"重排序全部命中缓存: {len(pairs)}/{len(pairs)} 对（未调用推理）")

            # 按重排序分数排序。同一文档重复出现时共用同一 key，自然取到同一分数。
            for i, doc in enumerate(documents):
                doc["rerank_score"] = scores_by_key[keys[i]]

            documents.sort(key=lambda x: x.get("rerank_score", 0), reverse=True)

            return documents[:top_k]

        except Exception as e:
            logger.warning(f"重排序失败，使用原始排序: {e}")
            return documents[:top_k]
    
    async def _summarize_documents(self, query: str, documents: List[dict]) -> str:
        """
        分批总结检索到的文档
        
        对 Top 文档并发总结，然后合并生成最终上下文。
        
        Args:
            query: 用户查询
            documents: 检索结果列表
            
        Returns:
            合并后的上下文文本
        """
        if not documents:
            return ""
        
        if not self.chat_model:
            # 无 LLM 时直接拼接文档内容
            return "\n\n---\n\n".join(doc["content"] for doc in documents)
        
        # 并发总结每个文档
        tasks = [
            self._summarize_single(query, doc["content"])
            for doc in documents
        ]
        summaries = await asyncio.gather(*tasks, return_exceptions=True)
        
        # 过滤异常结果并合并
        valid_summaries = [
            s for s in summaries if isinstance(s, str) and s.strip()
        ]
        
        return "\n\n".join(valid_summaries)
    
    async def _summarize_single(self, query: str, document: str) -> str:
        """
        总结单个文档
        
        Args:
            query: 用户查询
            document: 文档内容
            
        Returns:
            总结文本
        """
        try:
            prompt = (
                f"请根据以下文档内容，提取与问题相关的信息并简要总结：\n\n"
                f"问题：{query}\n\n"
                f"文档内容：\n{document[:2000]}\n\n"
                f"相关总结："
            )
            
            # ainvoke 走共享异步 http 客户端（连接复用），减少线程切换开销
            response = await self.chat_model.ainvoke(prompt)

            return response.content if hasattr(response, 'content') else str(response)
            
        except Exception as e:
            logger.warning(f"文档总结失败: {e}")
            return document[:500]
    
    def _truncate_documents(self, documents: List[dict], max_chars: int = 800) -> str:
        """
        轻量级文档截断（替代 LLM 总结，大幅降低延迟）
        
        将每篇文档截断到 max_chars 字符后直接拼接，
        让 Agent 在生成回答时自行理解原始内容。
        
        Args:
            documents: 检索结果列表
            max_chars: 每篇文档最大字符数
            
        Returns:
            拼接后的上下文文本
        """
        if not documents:
            return ""
        
        parts = []
        for doc in documents:
            content = doc.get("content", "")
            if len(content) > max_chars:
                content = content[:max_chars]
            parts.append(content)
        
        return "\n\n---\n\n".join(parts)
    
    async def _notify(self, callback: Optional[Callable], event_type: str, message: str) -> None:
        """
        推送思考过程事件
        
        Args:
            callback: 回调函数
            event_type: 事件类型（thinking/hyde/retrieval/reorder/summarize）
            message: 事件消息
        """
        if callback:
            try:
                await callback({"event": event_type, "message": message})
            except Exception as e:
                logger.debug(f"思考过程推送失败: {e}")
