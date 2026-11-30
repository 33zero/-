"""
BM25 稀疏检索通道（混合检索用）

为什么需要它：
    向量检索擅长语义（问「怎么防重复提交」能召回「幂等设计」），
    但对手面特征无能为力——专有名词、编号（RFC 7231）、代码符号
    （async_session_factory）这类精确匹配，用向量检索经常召回不到。
    BM25 是经典的字面匹配打分（TF-IDF 的改进：词频饱和 + 文档长度归一化），
    正好补上这个盲区。两路召回后用 RRF 融合。

设计要点：
1. **索引放进程内内存**，按 (collection, user_id) 惰性构建。
   本项目语料仅数十条（Chroma 库 2.2MB），全量构建 < 100ms。
2. **不做增量更新**。BM25Okapi 的 idf 是**全语料统计**得到的，新增一篇文档会
   改变所有词项的 idf——所谓"增量更新"在数学上不存在。语料小，重建最便宜
   也最正确，因此用"全局版本号失效 + 下次查询重建"。
3. **命中判定用词项交集，不用分数正负**。小语料下 BM25 分数会变负（详见
   BM25Store.search 里的说明），拿 `score > 0` 当"是否命中"的代理会丢结果。
3. **语料由调用方通过 loader 注入**，本模块不 import chromadb，
   保证 CI（无 Chroma/DB）也能跑单元测试。

⚠️ 安全约束：本模块的缓存是**按 user_id 分键**的（与 VectorStoreService 里
内容寻址的 embedding 缓存不是一类风险）。key 必须同时包含 collection 与
user_id，loader 也必须带 user_id 过滤——两者任一缺失都会造成跨用户数据泄漏。
测试 tests/test_hybrid_retrieval.py 的 TestUserIsolation 专门盯这一点。
"""

import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Dict, List, Tuple

from app.core.logger_handler import logger

# ========== 分词 ==========

# 中文（CJK 统一汉字 U+4E00-U+9FFF + 扩展 A U+3400-U+4DBF）连续段
# 或 ASCII 词（字母数字下划线）
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[㐀-䶿一-鿿]+")

# 纯符号/空白 token 过滤器（jieba 会把 () 、空格 等单独切出来）
_MEANINGLESS_RE = re.compile(r"^[\W_]+$", re.UNICODE)

_JIEBA_READY = False
_JIEBA_FAILED = False


def _ascii_whole_tokens(text: str) -> List[str]:
    """
    抽出所有 ASCII 标识符整词（小写）

    `async_session_factory`、`RFC7231`、`O(log n)` 里的 log/n 都属此类。
    """
    return [
        m.group(0).lower()
        for m in _TOKEN_RE.finditer(text or "")
        if m.group(0)[0].isascii()
    ]


def _tokenize_bigram(text: str) -> List[str]:
    """
    零依赖分词：ASCII 整词小写 + CJK 连续段二元组

    「二分查找」→ ["二分", "分查", "查找"]。二元组对中文是够用的粗糙切分，
    与本项目 MySQL FULLTEXT 的 ngram 双字分词路线一致。
    """
    tokens: List[str] = []
    for m in _TOKEN_RE.finditer(text or ""):
        seg = m.group(0)
        if seg[0].isascii():
            tokens.append(seg.lower())
        elif len(seg) == 1:
            tokens.append(seg)
        else:
            tokens.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    return tokens


def tokenize(text: str) -> List[str]:
    """
    分词入口：优先 jieba，不可用时降级为二元组方案

    **ASCII 标识符整词兜底**：jieba 的默认切分会把 `async_session_factory`
    拆成 ["async", "session", "factory"]——而"代码符号/专有名词的精确匹配"
    恰恰是引入 BM25 的核心理由（见模块 docstring），拆散了就白搭。
    因此在 jieba 结果之上补充 ASCII 整词（仅补 jieba 未产出的那些，避免同一
    词项出现两次把 tf 灌水）。二元组路径本身就出整词，不需要补。

    降级是静默的（只记一次 warning）：BM25 只是补充召回通道，
    分词器退化不应让整条检索链路失败。
    """
    global _JIEBA_READY, _JIEBA_FAILED

    text = text or ""
    if not _JIEBA_FAILED:
        if not _JIEBA_READY:
            try:
                import jieba  # noqa: F401  首次导入会加载词典（约 1s，仅一次）
                _JIEBA_READY = True
            except ImportError:
                _JIEBA_FAILED = True
                logger.warning("jieba 未安装，BM25 分词降级为二元组方案（检索精度略降）")

    if not _JIEBA_READY:
        return _tokenize_bigram(text)

    import jieba
    tokens = [
        t.lower() for t in jieba.lcut(text)
        if t.strip() and not _MEANINGLESS_RE.match(t)
    ]

    present = set(tokens)
    tokens.extend(t for t in _ascii_whole_tokens(text) if t not in present)
    return tokens


# ========== 索引 ==========

@dataclass
class _Corpus:
    """某个 (collection, user_id) 的语料快照 + 其上的 BM25 索引"""
    ids: List[str]
    docs: List[str]
    metas: List[dict]
    # 每篇文档的去重词项集合，用于"是否真的命中至少一个查询词"的判定。
    # 不依赖 BM25 分数正负——原因见 BM25Store.search 的注释。
    matches: List[frozenset]
    version: int
    bm25: object = None  # rank_bm25.BM25Okapi


class BM25Store:
    """
    按 (collection, user_id) 惰性构建的进程内 BM25 索引

    失效策略：全局版本号。任何写入/删除调一次 invalidate()（O(1)），
    所有已缓存语料的 version 立刻过期，下次查询时重建。
    """

    # 语料规模告警线：超过后 get_scores 的全量扫描会开始拖慢事件循环
    LARGE_CORPUS_WARN = 20000

    def __init__(self, max_entries: int = 200):
        self._lock = threading.Lock()
        self._version = 0
        self._cache: "OrderedDict[Tuple[str, str], _Corpus]" = OrderedDict()
        self._max_entries = max_entries

    def invalidate(self) -> None:
        """
        索引失效（写入/删除后调用）

        只推进版本号，不做任何重建——把开销推迟到真正需要查询时。
        """
        with self._lock:
            self._version += 1

    def search(
        self,
        collection: str,
        user_id: str,
        query: str,
        top_k: int,
        loader: Callable[[], Tuple[List[str], List[str], List[dict]]],
    ) -> List[dict]:
        """
        BM25 检索

        Args:
            collection: 集合标识（"rag" / "notes"），进缓存键
            user_id: 用户 ID，进缓存键（安全关键，见模块 docstring）
            query: 查询文本
            top_k: 返回条数
            loader: 语料加载回调，返回 (ids, documents, metadatas)。
                    必须只加载该 user 在该 collection 下的数据。

        Returns:
            [{"id", "content", "metadata", "bm25_score"}, ...] 按分数降序，
            且每条都至少含一个查询词项；无命中或空语料时返回 []。
        """
        tokens = tokenize(query)
        if not tokens or top_k <= 0:
            return []

        from rank_bm25 import BM25Okapi

        with self._lock:
            key = (collection, user_id)
            corpus = self._cache.get(key)

            if corpus is None or corpus.version != self._version:
                ids, docs, metas = loader()
                if not ids:
                    # 空语料不入缓存（下次仍走 loader），避免缓存一个"假的空索引"
                    self._cache.pop(key, None)
                    return []
                if len(ids) > self.LARGE_CORPUS_WARN:
                    logger.warning(
                        f"BM25 语料规模较大: collection={collection}, docs={len(ids)}，"
                        f"考虑改为线程池构建或持久化索引"
                    )
                tokenized = [tokenize(d) for d in docs]
                corpus = _Corpus(
                    ids=ids,
                    docs=docs,
                    metas=metas,
                    matches=[frozenset(t) for t in tokenized],
                    version=self._version,
                    bm25=BM25Okapi(tokenized),
                )
                self._cache[key] = corpus
                self._cache.move_to_end(key)
                while len(self._cache) > self._max_entries:
                    self._cache.popitem(last=False)
                logger.debug(
                    f"BM25 索引构建: collection={collection}, "
                    f"user={user_id[:8]}, docs={len(ids)}"
                )

            scores = corpus.bm25.get_scores(tokens)
            corpus_ids, corpus_docs, corpus_metas = corpus.ids, corpus.docs, corpus.metas
            corpus_matches = corpus.matches

        # 命中文档 = 与查询有至少一个共同词项。**不能**用 score > 0 代替：
        # BM25 的 idf = log((N-df+0.5)/(df+0.5))，当某词出现在超过半数文档里
        # （小语料极易发生：notes_collection 只有 1 篇时全部词项都满足 df > N/2）
        # 该词项 idf 为负；rank_bm25 会把负 idf 替换成 0.25×average_idf，而小语料下
        # average_idf 自己就是负数，于是"命中"的文档反而得负分、被 > 0 过滤掉，
        # 不命中的文档得 0 分却排在前面。实测 N=1 时唯一那篇命中文档得分 -0.55。
        # 排序仍按分数（负分之间相对大小依然正确），过滤只看词项交集。
        qset = frozenset(tokens)
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)

        hits: List[dict] = []
        for i in ranked:
            if not (qset & corpus_matches[i]):
                continue
            hits.append({
                "id": corpus_ids[i],
                "content": corpus_docs[i],
                "metadata": corpus_metas[i],
                "bm25_score": float(scores[i]),
            })
            if len(hits) >= top_k:
                break
        return hits


# ========== RRF 融合 ==========

def rrf_fuse(
    vec_hits: List[dict],
    bm25_hits: List[dict],
    *,
    k: int = 60,
    w_vec: float = 1.0,
    w_bm25: float = 1.0,
    top_n: int = 5,
) -> List[dict]:
    """
    Reciprocal Rank Fusion：按排名倒数加权合并两路召回

    score(d) = Σ_channel w / (k + rank(d))

    为什么用 RRF 而不是分数归一化加权：
        向量分是 1-cosine_distance ∈ [-1,1]，BM25 分无上界，两者尺度不可比；
        min-max 归一化在分数接近时（笔记库只有 1 条记录时）会退化甚至除零。
        RRF 只看排名不看绝对分数，无需标定，天然抗尺度差异。

    Args:
        vec_hits: 向量通道结果（需含 "id"）
        bm25_hits: BM25 通道结果（需含 "id"）
        k: 平滑常数，越大越弱化头部排名的优势（60 是常用默认值）
        w_vec / w_bm25: 两通道权重，<= 0 表示整体关闭该通道（其文档完全不参与）
        top_n: 融合后返回条数

    Returns:
        融合结果，按 RRF 分降序；每条的 "score" 即 RRF 分，
        并在 "rrf_score"/"vector_score"/"bm25_score" 上保留分项以便排查。
    """
    acc: Dict[str, dict] = {}

    for weight, hits in ((w_vec, vec_hits), (w_bm25, bm25_hits)):
        if weight <= 0:
            # 权重 0 = 该通道整体关闭。必须**跳过**而不是"加 0 分"：
            # 加 0 分仍会把该通道的文档塞进结果（分数为 0），
            # 在另一个通道召回不足 top_n 时它们就会冒出来。
            continue
        for rank, hit in enumerate(hits):
            hid = hit.get("id")
            if not hid:
                # 没有 id 的条目无法参与归并（正常流程不会出现：Chroma 恒返回 ids）
                continue
            slot = acc.get(hid)
            if slot is None:
                slot = {"hit": dict(hit), "rrf": 0.0}
                acc[hid] = slot
            slot["rrf"] += weight / (k + rank + 1)

    fused = sorted(acc.values(), key=lambda s: s["rrf"], reverse=True)[:top_n]

    out: List[dict] = []
    for slot in fused:
        hit = slot["hit"]
        hit["rrf_score"] = slot["rrf"]
        # 对外 score 即融合分：它是"综合两路召回后的相关性"，
        # 也是重排序不可用时的兜底排序依据。
        # 另存 vector_score 供排查（原实现里 score 就是向量相似度）。
        if "score" in hit:
            hit["vector_score"] = hit["score"]
        hit["score"] = slot["rrf"]
        out.append(hit)
    return out
