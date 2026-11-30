# 第 9 章 RAG 检索管线

> **本章导读**
> - 搞清「检索增强生成」到底解决了什么问题：幻觉、上下文窗口、私有知识——用本项目自己的场景讲透
> - 精读四个核心文件：`vector_store.py`（向量库封装）、`text_spliter.py`（文本切分）、`rag_service.py`（完整管线）、`task_queue.py`（并发协调）
> - 打通上传侧链路：知识库文档从浏览器到 ChromaDB 的每一步（校验 → 解析 → 切分 → 嵌入 → 入库 → SSE 进度）
> - 看懂「双集合」设计：为什么知识库切块存、笔记库整篇存
> - 学会运维视角：换 Embedding 模型为什么要重建向量库、无损重嵌脚本怎么工作
> - **实战调试案例**：重排序「静默失效」+ CPU 上 406 秒延迟的完整排查过程——本章最值钱的一节
> - 记住一个原则：**静默降级是反模式**，本章有血泪教训

---

## 9.0 先看全图：RAG 全链路

RAG 不是单个函数，而是一条横跨「上传」和「查询」两条链路的管线。先建立全局观，后面每一节都是图上的一个节点。

```mermaid
flowchart TB
    subgraph UP["上传侧（离线，用户主动触发）"]
        U1["POST /knowledge/upload<br/>UploadFile"] --> U2["大小校验 50MB<br/>read_upload_limited 分块读取"]
        U2 --> U3["扩展名白名单<br/>.pdf / .md / .txt"]
        U3 --> U4["MD5 去重<br/>查 knowledge_documents"]
        U4 --> U5["解析文本<br/>PDF: PyMuPDF / 其他: utf-8 decode"]
        U5 --> U6["TextSplitter 切分<br/>MD: 结构感知 / 其他: 递归字符"]
        U6 --> U7["Embedding<br/>DashScope 20 条/批"]
        U7 --> U8[("ChromaDB<br/>rag_collection")]
        U8 --> U9["MySQL<br/>knowledge_documents 元数据"]
        U6 -.->|"SSE 进度事件"| U10["前端进度条"]
    end

    subgraph QY["查询侧（在线，每次提问触发）"]
        Q1["用户消息"] --> Q2{"路由分数<br/>compute_route_score<br/>RAG_ROUTE_THRESHOLD=0.5"}
        Q2 -->|"distance > 阈值"| Q3["跳过 RAG<br/>直接对话"]
        Q2 -->|"distance <= 阈值"| Q4["HyDE（可选）<br/>LLM 生成假设性回答"]
        Q4 --> Q5["双源检索<br/>asyncio.gather 并行"]
        Q5 --> Q6[("rag_collection<br/>知识库 top_k*2")]
        Q5 --> Q7[("notes_collection<br/>笔记库 top_k*2")]
        Q6 --> Q8["合并 + 标记来源"]
        Q7 --> Q8
        Q8 --> Q9["CrossEncoder 重排序<br/>top_k"]
        Q9 --> Q10{"enable_summarize?"}
        Q10 -->|"false（默认）"| Q11["截断拼接<br/>每篇 800 字符"]
        Q10 -->|"true"| Q12["LLM 并发总结<br/>Top3"]
        Q11 --> Q13["context + sources"]
        Q12 --> Q13
        Q13 --> Q14["注入 system_prompt<br/>reference 块"]
        Q14 --> Q15["Agent 生成回答<br/>done 事件携带来源"]
    end

    U8 -.->|"向量库"| Q6
```

**两条链路的数据落点**：

| 数据 | 存储位置 | 说明 |
| :--- | :--- | :--- |
| 文档元数据（文件名/大小/MD5/切片数） | MySQL `knowledge_documents` 表 | `app/models/knowledge.py` |
| 文档切片 + 向量 | ChromaDB `rag_collection` | 一条切片 = 一条向量记录 |
| 笔记向量 | ChromaDB `notes_collection` | **整篇笔记一条记录，不切块** |
| 上传的原始文件 | 磁盘 `data/uploads/{user_id}/` | `knowledge_router.py:45` |
| HyDE 生成结果 | Redis（TTL 3600s） | `rag_service.py:28` |

**本章涉及的源码清单**：

| 文件 | 角色 | 行数 |
| :--- | :--- | :--- |
| `app/rag/vector_store.py` | ChromaDB 封装的唯一出口，双集合、缓存、路由分 | 424 |
| `app/rag/text_spliter.py` | 文档 → 切片的策略中心 | 329 |
| `app/rag/rag_service.py` | 查询侧六阶段管线 | 395 |
| `app/rag/task_queue.py` | 生产者-消费者队列（当前未接线，见 9.6） | 81 |
| `app/routers/knowledge_router.py` | 上传/列表/详情/删除 + SSE 进度 | 448 |
| `app/models/knowledge.py` + `app/schemas/knowledge.py` | 元数据表与出入参模型 | 70 + 47 |
| `main.py` 阶段 2~4 | 延迟初始化与模型装载 | `main.py:165-219` |
| `config/chroma.yaml` | 集合名、切片参数、重排模型名 | 27 |
| `scripts/manual/migrate_embeddings_2560.py` | 向量库无损重嵌 | 106 |

---

## 9.1 为什么需要 RAG：从三个问题说起

### 问题一：大模型会「一本正经地胡说」

LLM 的知识全部压缩在参数里，本质是一个「概率续写器」。当你问「我上周笔记里写的幂等方案是什么」，模型没有任何办法知道——它没见过你的笔记，只会在「幂等方案」这个词的统计分布上编一个看起来合理的答案。这就是**幻觉（hallucination）**。

RAG 的思路是：不让模型「凭记忆答」，而是先替它把相关资料找出来，放进提示词，让它「开卷考试」。答案有了出处，幻觉空间被大幅压缩，而且可以附上引用来源供用户核对——本项目的 `sources` 字段（`app/rag/rag_service.py:147-155`）就是干这个的。

### 问题二：上下文窗口装不下所有资料

本项目的 token 预算配置里 `model_context_size: 32768`（`config/agent.yaml:108`）——三万多个 token 看起来很大，但一个用户可能有几十篇笔记加几十份文档，全部塞进去必然溢出；即使塞得下，**中间内容会被模型忽略**（长上下文中的「迷失在中间」现象），既贵又低效。

所以正确的做法是：**先检索出最相关的几段，再放进上下文**。RAG 的本质是一次「预算受限下的相关性筛选」。本项目最终只往提示词里放 top 3 篇、每篇截断 800 字符（`app/rag/rag_service.py:355`），就是这个思路的极端体现。

### 问题三：私有知识不在模型参数里

模型训练数据截止于某个时间点，且不包含你的任何私有数据。要让它回答关于「你的」文档的问题，只有三条路：

1. **微调（fine-tuning）**：成本高、更新慢（笔记每天都在变）、且无法引用出处——不适合个人知识管理工具；
2. **长上下文硬塞（full-context）**：贵、慢、有截断风险——上面刚否掉；
3. **RAG**：外部知识库随用随取，改动文档不需要动模型，答案可溯源——本项目选择的路。

### RAG 的标准两阶段

- **索引阶段（Indexing，离线）**：文档 → 解析 → 切分成 chunk → 每块算一个向量 → 存进向量库；
- **检索阶段（Retrieval，在线）**：用户问题 → 算向量 → 在库里找最近的 K 块 → （可选重排）→ 拼进提示词 → LLM 生成。

对应到本项目：索引阶段的实现在 `app/routers/knowledge_router.py` + `app/rag/text_spliter.py` + `app/rag/vector_store.py`；检索阶段的实现在 `app/rag/rag_service.py`。

### 本项目里 RAG 的两种触发方式

| 触发路径 | 入口 | 特点 |
| :--- | :--- | :--- |
| 聊天链路自动注入 | `app/routers/chat.py:260` 的 `_run_rag()` | 先算路由分，无关则跳过；`use_hyde=False`；结果拼进 system_prompt |
| 显式 RAG 接口 | `POST /api/v1/chat/rag`（`app/routers/chat.py:696`） | 参数可控（`top_k` 1~10、`use_hyde` 默认 true），直接返回 answer+sources |

路由阈值 `RAG_ROUTE_THRESHOLD` 的完整决策逻辑属于 Agent 章节，**详见第 7 章**；本章只关心「RAG 被调用之后发生了什么」。

---

## 9.2 补一节基础：向量检索到底在算什么

这一节是理解 `vector_store.py` 的前置知识，只讲「够用版」。

**Embedding（嵌入）**：一个模型把任意长度的文本映射成一个固定长度的浮点数组。比如本项目历史上用过的 `text-embedding-v3` 输出 1024 维（本机实测当前配置的 `qwen3.7-text-embedding` 也是 1024 维，见 9.8.5；迁移脚本注释里写的 2560 维是另一种模型/另一种部署下的事实）。语义相近的文本，向量在空间中「方向」相近。

**余弦相似度（Cosine Similarity）**：两个向量的夹角余弦，`cos = A·B / (|A||B|)`，取值 [-1, 1]，越接近 1 越相似。它只看向量方向、不看长度，所以不受文本长短影响——这是文本检索里最常用的度量。`text_spliter.py:316-328` 里就有一份手写实现（用于语义合并）：

```python
# app/rag/text_spliter.py:322-328
dot = sum(a * b for a, b in zip(vec_a, vec_b))
norm_a = (sum(a * a for a in vec_a)) ** 0.5
norm_b = (sum(b * b for b in vec_b)) ** 0.5

if norm_a == 0 or norm_b == 0:
    return 0.0
return dot / (norm_a * norm_b)
```

在干什么：三个 for 循环分别算点积和两个模长，注意 `zip` 要求两个向量等长——长度不一致直接返回 0.0（`text_spliter.py:319`），这是个防御性设计。为什么这么写：语义合并只在补充路径上用，不值得引入 numpy 依赖，纯 Python 足够。换个写法：用 numpy 一行 `np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b))` 更快，但在文档切片量级（几十到几百片段）差异可以忽略。

**向量数据库与 ANN**：暴力遍历全库算相似度是 O(N·d)，文档多了扛不住。ChromaDB 底层用 **HNSW**（分层可导航小世界图）做近似最近邻（ANN）检索，牺牲一点召回精度换取数量级的速度提升。本项目建集合时通过 `metadata={"hnsw:space": "cosine"}` 指定用余弦距离（`app/rag/vector_store.py:112`）——注意 HNSW 要求建索引时就确定度量方式，**建库后不能改**。

**Bi-Encoder vs Cross-Encoder**（本章 9.5 还会展开）：

| | Bi-Encoder（Embedding 模型） | Cross-Encoder（Reranker） |
| :--- | :--- | :--- |
| 输入 | query 和 doc **分别**编码 | (query, doc) **拼接后**一起过模型 |
| 输出 | 两个向量，算相似度 | 一个相关性分数 |
| 速度 | 快（doc 向量可离线预计算，查询只编码 query） | 慢（每对都要完整前向一次） |
| 精度 | 粗 | 精 |
| 用途 | 召回（从海量里捞候选） | 精排（对少量候选排序） |

本项目检索管线两段都用上了：`search_documents` 是 Bi-Encoder 召回，`_rerank` 是 Cross-Encoder 精排。

---

## 9.3 向量库封装：`app/rag/vector_store.py`

### ① 一句话角色

**全项目访问 ChromaDB 的唯一出口**：负责双集合（知识库/笔记库）的建库、写入、检索、删除、路由分计算，并用单例 + 延迟初始化保证进程里只有一个 ChromaDB 客户端。

### ② 导出与调用方

| 方法 | 调用方 | 位置 |
| :--- | :--- | :--- |
| `__new__` / `__init__` | `main.py` 阶段 2（带 embed_model）、各请求路径（不带参数） | `main.py:171`、`main.py:208` 等 |
| `upsert_document` | 知识库上传 | `app/routers/knowledge_router.py:249` |
| `upsert_document(collection="notes")` | 笔记双写、回收站恢复 | `app/services/note_service.py:394`、`app/services/note_service.py:784` |
| `search_documents` | RagService 双源检索 | `app/rag/rag_service.py:114` |
| `search_notes` | RagService 双源检索、笔记语义搜索 | `app/rag/rag_service.py:115`、`app/services/note_service.py:629` |
| `delete_document_vectors` | 知识库删文档 | `app/routers/knowledge_router.py:440` |
| `delete_note_vectors` | 笔记彻底删除 | `app/services/note_service.py:442` |
| `compute_route_score` | 聊天链路路由判断 | `app/routers/chat.py:275` |
| `get_collection_count` | **当前无调用方**（预留的统计接口） | — |

### ③ 关键实现逐步讲

#### 3.1 双重检查锁定单例 + 延迟初始化

```python
# app/rag/vector_store.py:51-57
def __new__(cls, *args, **kwargs):
    """双重检查锁定单例"""
    if cls._instance is None:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
    return cls._instance
```

在干什么：第一次判空（无锁快速路径）→ 抢锁 → 第二次判空（防止两个线程同时通过了第一次判断后在锁内重复创建）。`__init__` 里用 `hasattr(self, '_initialized')` 防止重复初始化（`app/rag/vector_store.py:67-70`）——因为 `__new__` 每次都返回同一个对象，`__init__` 却每次实例化都会被调用。

为什么这么写：ChromaDB 的 SQLite 持久化文件不允许多客户端并发写（会锁冲突），类注释明说了动机——「避免多实例导致的并发写入冲突」（`app/rag/vector_store.py:30-31`）。换个写法：做成模块级全局变量也行，但单例类的好处是可以自然地持有 `embed_model` 且支持测试时替换。

**更重要的设计在「延迟初始化」**（`app/rag/vector_store.py:86-129`）：构造时只存配置和模型引用，真正连 ChromaDB 推迟到第一次用到时（`_ensure_initialized`，用 `if self._rag_collection is not None: return` 做幂等）。日志里叫「延迟嵌入模式」（`app/rag/vector_store.py:84`）。动机：启动阶段不必阻塞在 ChromaDB 上，NoteService 和 RagService 可以各自拿到同一个空壳实例。

**但要注意一个容易误读的点**：`main.py` 阶段 2（`main.py:165-178`）只是**构造** VectorStoreService，并不触发 `_ensure_initialized`。因此下面讲的维度校验实际发生在**首次真正访问 ChromaDB 的操作**（第一次上传、第一次笔记写入、第一次聊天触发检索）时，而不是进程启动瞬间。

#### 3.2 持久化客户端与双集合

```python
# app/rag/vector_store.py:102-116
self._chroma_client = chromadb.PersistentClient(
    path=persist_dir,
    settings=Settings(anonymized_telemetry=False)
)

rag_name = self.config.get("collections", {}).get("rag", "rag_collection")
notes_name = self.config.get("collections", {}).get("notes", "notes_collection")

self._rag_collection = self._chroma_client.get_or_create_collection(
    name=rag_name, metadata={"hnsw:space": "cosine"}
)
self._notes_collection = self._chroma_client.get_or_create_collection(
    name=notes_name, metadata={"hnsw:space": "cosine"}
)
```

在干什么：
- `PersistentClient` 是 ChromaDB 的本地持久化模式，数据落在 `data/chroma/`（`config/chroma.yaml:4` 配置），进程重启数据不丢。关掉匿名遥测只是减少无谓的网络请求。
- `get_or_create_collection` 兼有「取」与「建」：集合不存在就建，存在就直接用。
- 集合名从 `config/chroma.yaml:8-9` 读取，不硬编码。

为什么这么写：ChromaDB 有 PersistentClient / HttpClient / EphemeralClient 三种模式，个人项目单机部署选持久化本地模式零运维成本。换个写法：如果将来要多实例部署，得换 HttpClient 指向独立的 Chroma 服务——**这是单例模式在多进程场景下的已知边界**（uvicorn 多 worker 时每个进程一个客户端，SQLite 锁冲突会立刻暴露）。

#### 3.3 双集合的差异：切块 vs 整篇（重要）

两个集合结构完全一样（都按 `user_id` 过滤隔离），**差别在「一条记录代表什么」**：

| | `rag_collection`（知识库） | `notes_collection`（笔记库） |
| :--- | :--- | :--- |
| 一条记录 | 文档的**一个切片**（~1024 字符） | **一整篇笔记**（可达数万字符） |
| ids | `f"{doc.id}_{i}"`（`knowledge_router.py:233`） | `f"note_{note.id}"`（`note_service.py:792`） |
| metadata | `user_id / document_id / filename / chunk_index / section_title` | `user_id / note_id / title / category` |
| 写入时机 | 上传时一次性批量写 | 笔记创建/更新时**整体重嵌**（双写） |
| 删除 | 按 `document_id` 查出来批量删 | 按 `note_id` 删（一条） |

为什么笔记不切块？证据在 `app/services/note_service.py:784-794`：`documents=[note.content or note.title]`——**只传了一条**，无论笔记多长。设计动机可以从两个角度理解：

1. **更新语义**：笔记是频繁编辑的对象。整篇一条记录，更新时 `upsert` 同一个 id 即可（`ids=[f"note_{note.id}"]` 天然幂等）；如果切块，每次编辑都要先删光旧块再重算块数和新向量，还要处理「块数变化」的对账问题。
2. **完整性**：`search_notes_tool`（`app/ai_service/agent_tools.py:213`）返回的是笔记摘要+ID，用户语义搜索的粒度本来就是「找到哪篇笔记」，而不是「找到笔记里的哪一段」。

**代价也很真实**，代码注释直接承认了（`app/rag/rag_service.py:31-34`）：整篇笔记作为一条向量，检索粒度粗；而且喂给 CrossEncoder 时输入长达数万字符，正是 406 秒事故的直接原因（见实战案例）。这是有意识的取舍，属于项目已知局限。

#### 3.4 Embedding 维度一致性校验（防「换了模型炸库」）

```python
# app/rag/vector_store.py:142-163（节选）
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
```

逐步拆解：
1. 对两个集合分别检查，**空集合跳过**（首次写入时维度自然确定，注释写在 `app/rag/vector_store.py:136`）；
2. `col.peek(1)` 取出第一条记录的**实际存储向量**，取维度——兼容 numpy 数组（有 `.shape`）和普通 list 两种返回形态；
3. 用一条探针文本**真的调一次 Embedding API**，拿到当前模型实际输出维度；
4. 不一致直接抛 `RuntimeError`，错误信息里带**修复动作**（跑迁移脚本 / 恢复原模型环境变量）。

为什么这么写：动机在注释里（`app/rag/vector_store.py:123-124`）——「替代运行期晦涩的 InvalidArgumentError」。如果不做这个检查，用户会在某次检索时收到 ChromaDB 底层抛出的 `InvalidArgumentError: Dimensionality of (2560) does not match index dimensionality (1024)`，完全不知道该怎么办。这就是**把错误提前、把错误说人话**的工程实践。

代价与注意点（都来自代码本身）：
- 探针是一次**同步** `embed_documents` 调用，发生在异步调用栈里（`_ensure_initialized` 由 async 方法调用），会阻塞事件循环一小段时间，且每个非空集合各调一次（两个集合 = 两次 API 请求）；
- 只校验「模型输出维度 vs 集合维度」，**不校验模型身份**——两个模型恰好同维度（比如都 1024）时检查通过，但语义空间不兼容，检索质量会悄悄劣化。⚠️ 待确认：是否有必要把建库时的模型名写进 collection metadata 做更严格的校验（当前代码没写）。

#### 3.5 写入：批量嵌入 + upsert

```python
# app/rag/vector_store.py:184-195（节选）
target = self._rag_collection if collection == "rag" else self._notes_collection
embeddings = await self._generate_embeddings(documents)
target.upsert(
    ids=ids,
    documents=documents,
    metadatas=metadatas,
    embeddings=embeddings,
)
```

要点：
- `upsert` = insert or update，按 id 覆盖。这让「重新上传同一 id」天然幂等；
- **ChromaDB 同时存原文（documents）**，这一点极其重要——迁移脚本能无损重嵌，靠的就是库里存了原文（见 9.8）；
- metadata 必须都是**标量**（ChromaDB 限制），所以笔记的 `tags` 列表没有入库（注释在 `app/services/note_service.py:777`）；
- 嵌入向量由本服务算好后传入，而不是交给 Chroma 的 embedding_function——统一走 `_generate_embeddings` 才能享受缓存和分批。

#### 3.6 嵌入缓存与分批（`_generate_embeddings`）

```python
# app/rag/vector_store.py:364-374（节选）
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
```

在干什么：一次批量请求里，**命中的直接回填，未命中的收集起来批量调 API**，最后按 `indices_to_fill` 对号入座（`app/rag/vector_store.py:395-399`）。缓存用 `OrderedDict` 实现 LRU：命中时 `move_to_end`，超上限 `popitem(last=False)` 弹出最久未用的（`app/rag/vector_store.py:400-402`）。

设计参数与动机：
- key = 文本 MD5（内容寻址）→ 相同文本同一向量，**跨用户命中不构成数据泄漏**（类注释里专门论证过，`app/rag/vector_store.py:33-36`）；
- TTL 300 秒、上限 10000 条 ≈ 80MB 封顶（`app/rag/vector_store.py:81-82`）；
- `EMBEDDING_BATCH_SIZE = 20`（`app/rag/vector_store.py:46`）是 DashScope API 单次请求上限，超出会被拒；
- 分批循环里每批 `await self.embed_model.aembed_documents(...)`（`app/rag/vector_store.py:387`），用异步接口，不阻塞事件循环。

换个写法会怎样：不做缓存，同一个 query 在一轮对话里被检索两次就白调两次 API；不分批，一次传 100 个 chunk 上传直接失败。**注意缓存 key 只含文本不含模型名**——运行时如果热切换 embedding 模型，5 分钟内的旧向量会被继续使用；当前项目模型在启动时固定，风险仅在理论层面。

#### 3.7 检索：`where` 过滤 + 距离转分数

```python
# app/rag/vector_store.py:221-238（节选）
results = self._rag_collection.query(
    query_embeddings=query_embedding,
    n_results=top_k,
    where={"user_id": user_id},
    include=["documents", "metadatas", "distances"]
)

formatted = []
if results and results["documents"]:
    for i, doc in enumerate(results["documents"][0]):
        formatted.append({
            "content": doc,
            "metadata": results["metadatas"][0][i] if results["metadatas"] else {},
            "score": 1 - (results["distances"][0][i] if results["distances"] else 1),
        })
```

三个关键点：
1. **用户隔离靠 metadata 过滤**：`where={"user_id": user_id}` 是 ChromaDB 的元数据条件查询，所有用户的数据放同一个集合，靠过滤实现逻辑隔离。为什么不用「一个用户一个集合」？集合数量会随用户数爆炸，ChromaDB 的集合是有固定开销的（每个集合一个 HNSW 索引），不适合当租户容器。
2. **返回结构是「嵌套一维」**：ChromaDB 的 `query` 支持一次传多个 query 向量，所以返回 `documents[0]`、`metadatas[0]`、`distances[0]`（第 0 个查询的结果列表）。代码里所有 `[0]` 都是这个原因。
3. **`score = 1 - distance`**：集合用的是 cosine 距离，`distance = 1 - cos_sim`，所以 `score = cos_sim`，范围 [-1, 1]，越大越相关。这个转换让调用方的语义变成「分数越高越好」——因为 `search_notes` 的上层（`note_service.semantic_search`）直接按 score 降序排（`app/services/note_service.py:654-658`）。

`search_notes`（`app/rag/vector_store.py:240-275`）与 `search_documents` 几乎同构，只是查另一个集合、多返回一个 `note_id` 字段便于回表 MySQL 拿完整笔记。

#### 3.8 删除：先查后删

```python
# app/rag/vector_store.py:287-294（节选）
results = self._rag_collection.get(
    where={"document_id": str(document_id)},
    include=[]
)

if results and results["ids"]:
    self._rag_collection.delete(ids=results["ids"])
```

ChromaDB 的 `delete` 只接受 ids，不接受 where 条件（当前版本），所以必须先 `get` 出所有匹配 id 再删。`include=[]` 表示不要文档/元数据/向量，只要 id——**省带宽也省内存**，一篇长文档可能有几十个切片，返回全部原文纯属浪费。`delete_note_vectors` 同理（`app/rag/vector_store.py:305-311`）。

#### 3.9 路由分：一个「不隔离」的查询

```python
# app/rag/vector_store.py:331-342（节选）
query_embedding = await self._generate_embeddings([query])
results = self._rag_collection.query(
    query_embeddings=query_embedding,
    n_results=1,
    include=["distances"]
)
if results and results["distances"] and results["distances"][0]:
    return results["distances"][0][0]
return float('inf')  # 无结果时不进入 RAG
```

在干什么：只取全库最近的一条的**距离**（不是分数），距离越小说明问题越「像知识库里的内容」。调用方在 `app/routers/chat.py:273-278` 拿它和 `RAG_ROUTE_THRESHOLD`（默认 0.5）比较，超过就整段跳过 RAG。

两个如实记录的现象：
- 这个查询**没有 `where={"user_id": ...}`**——路由判断用的是全库最近邻，而不是当前用户知识库的最近邻。这可能是有意为之（判断「这个问题看起来像不像在问文档」，与归属无关），也可能是疏漏，代码没有注释说明。**⚠️ 待确认**。副作用：别的用户传了相关文档时，本用户更容易被判为「需要 RAG」，多跑一次检索+重排（CPU 上 6~12 秒，见案例三）。
- 函数内 `threshold = float(os.getenv("RAG_ROUTE_THRESHOLD", "0.5"))`（`app/rag/vector_store.py:329`）**读取后未被使用**——阈值实际由调用方读取并比较。属于遗留的死代码。

#### 3.10 BM25 混合召回：一个必须如实说明的现状

`vector_store.py` 的模块 docstring 写着「混合检索（BM25 + 向量）」「动态权重调整」（`app/rag/vector_store.py:8-9`），类 docstring 写着「提供混合检索能力（BM25 + 向量 EnsembleRetriever）」（`app/rag/vector_store.py:40`）；`requirements.txt:32` 也装了 `rank-bm25>=0.2.2`。

**但通读全部实现后可以确认：当前代码中没有任何 BM25 的实现或调用**——没有 `import rank_bm25`，没有 `BM25Okapi`，没有 `EnsembleRetriever`，`search_documents` / `search_notes` 里只有纯向量检索。对全仓库（排除 `.venv`）的检索证实：BM25 只出现在 docstring、requirements、README 和文档章节里，不在可执行代码中。

应该怎么理解这件事：

1. **BM25 是「宣称有、实现无」的功能**，属于 docstring / 文档漂移。第 1 章和第 14 章的表述继承了 README 的说法，与第 9 章（本章）的代码事实冲突时，**以代码为准**。
2. 这不是玄学——BM25 的定位本来就应该在「向量检索之外补一条字面召回通道」：
   - **BM25（Best Matching 25）原理**：经典的词袋检索打分函数，核心是 TF-IDF 的改进——词频饱和（一个词出现 20 次不会比出现 5 次重要 4 倍）+ 文档长度归一化。它完全是**字面匹配**：query 分词后看文档里有没有这些词。对专有名词、编号（「RFC 7231」）、代码符号（`async_session_factory`）这样的精确匹配需求，BM25 比向量强；对「怎么防重复提交」→「幂等设计」这种语义改写，向量强。
   - **如果要补上，标准做法**（也是 README 描述的 EnsembleRetriever 方案）：用 jieba 分词 + `rank_bm25.BM25Okapi` 在**候选集合**上打分，与向量分数归一化后加权融合（比如 0.5/0.5 或按查询特征动态调权——docstring 里「动态权重调整」指的就是这个）。
3. **风险提示**：如果要实现，中文 BM25 需要分词器（rank-bm25 不会自动分词，空格分词的英文假设对中文直接失效），且要解决「BM25 需要全量语料建索引 → 与 ChromaDB 的数据一致性怎么维护」的问题。这是留给读者的扩展题（见自测题 5）。

#### 3.11 实例级状态的边界（类注释里的隐藏规则）

```python
# app/rag/vector_store.py:33-36（docstring 摘录）
⚠️ 单例状态规范（生产风险分析·风险1）：本类是进程级全局单例，
所有用户的请求共享同一实例。**禁止在实例上存储请求级状态**——
Embedding 缓存为内容寻址（key=文本 MD5，相同文本 → 相同嵌入），
跨用户命中不构成数据泄漏；新增字段前必须确认其语义与 user_id 无关。
```

在干什么：这不是代码逻辑，而是**给未来维护者立的规矩**。单例 + 多用户 = 天然的串数据风险现场；这个类里唯一允许的实例态就是内容寻址的缓存。知识点名：**有状态单例的租户安全审计**——以后往这个类里加字段前，先问「这个字段跟用户有关吗」。

### ④ 设计动机与替代方案

| 决策 | 选了 | 替代方案 | 为什么 |
| :--- | :--- | :--- | :--- |
| 向量库 | ChromaDB（本地持久化） | FAISS（纯索引无元数据/持久化）、Milvus/Qdrant（要独立服务）、pgvector（要在 MySQL 项目里再引入 PG） | 零运维、自带元数据过滤和持久化，单机个人项目的最优解 |
| 隔离方式 | 单集合 + metadata 过滤 | 每用户一个集合 | 集合数不随用户增长；代价是每类查询必须记得带 `where`（路由分就没带，见 3.9） |
| 客户端 | 单例 + 延迟初始化 | 每次 new / 模块级全局 | 防 SQLite 写锁冲突；启动不被 Chroma 阻塞 |
| 并发写 | 见 9.6 `task_queue.py`（设计） | 直接并发 upsert | 当前实际是「调用方串行 await」的弱保证，见 9.6 的诚实说明 |
| 维度防错 | 首访时探针校验 | 不校验（等底层报错）/ 建库时记录模型名 | 错误前置 + 人话提示，性价比最高 |

### ⑤ 知识点

ChromaDB API（`PersistentClient` / `get_or_create_collection` / `upsert` / `query` / `get` / `delete` / `peek` / `count`）、HNSW 与余弦距离、Embedding 维度、metadata 过滤与租户隔离、双重检查锁定单例、延迟初始化、LRU + TTL 缓存、内容寻址缓存、批量 API 限流（20 条/批）、`run_in_executor`（本章 9.5 出现）、降级与错误前置。

---

## 9.4 文本切分：`app/rag/text_spliter.py`

### ① 一句话角色

把一篇文档切成若干「可检索单元」（chunk）：Markdown 走**结构感知**分割（按标题切章节，章节内再细切），其他类型走**递归字符分割**，可选按 embedding 相似度做语义合并。

### ② 导出与调用方

| 方法 | 说明 | 调用方 |
| :--- | :--- | :--- |
| `split_text(text, doc_type)` | 返回纯文本切片（向后兼容） | 当前无调用方 |
| `split_with_sections(text, doc_type)` | 返回 (切片, 元数据) 二元组 | 当前无调用方 |
| `async_split_text` | 线程池包装版 | 当前无调用方 |
| `async_split_with_sections` | 线程池包装版 + 元数据 | **上传链路唯一在用**（`app/routers/knowledge_router.py:187`） |
| `merge_similar_chunks` | 语义合并（需 embed_model） | **当前无调用方**（详见 9.4.5） |
| 内部 `_split_by_type` / `_split_markdown` / `_split_generic` | 策略路由与实现 | 同上 |

注意：上传链路里 `TextSplitter()` **没有传 embed_model**（`knowledge_router.py:184`），所以即使调用 `merge_similar_chunks` 也会因为 `self.embed_model is None` 直接返回原列表（`app/rag/text_spliter.py:135-137`）。

### ③ 关键实现逐步讲

#### 3.1 切分参数来自配置

```python
# app/rag/text_spliter.py:44-50
config = get_chroma_config()
splitter_config = config.get("text_splitter", {})

self.chunk_size = splitter_config.get("chunk_size", 1000)
self.chunk_overlap = splitter_config.get("chunk_overlap", 200)
self.merge_threshold = splitter_config.get("merge_similarity_threshold", 0.85)
self.embed_model = embed_model
```

对应 `config/chroma.yaml:12-16` 的实际值：**chunk_size=1024，chunk_overlap=150，merge 阈值 0.85**。（代码默认 1000/200 只是配置读不到时的兜底。）

- `chunk_size` 是**字符数**（`length_function=len`，`app/rag/text_spliter.py:305`），不是 token 数。1024 字符对中文大约是几百 token 的量级——大到能容纳一个完整论述段，小到不会让单个切片的向量语义稀释。
- `chunk_overlap=150`：相邻切片**重叠** 150 字符。

#### 3.2 为什么需要 overlap（不重叠行不行）

假设答案横跨切片边界：「…MySQL 的隔离级别有四种」被切在上一片，「其中 REPEATABLE READ 是默认值」在下一片。检索时用户问「MySQL 默认隔离级别」，命中下一片，但上一片的上下文丢了。

overlap 让边界附近的内容在**两个**切片里都出现：无论用户命中哪一片，都能看到相对完整的局部上下文。代价是存储和嵌入成本增加（约 +15%，150/1024），以及检索结果可能出现内容近似重复的两片。**这是召回率与成本之间的经典折中**，150/1024 ≈ 15% 是常见经验区间（10%~20%）。

#### 3.3 Markdown 结构感知分割（两步走）

**第一步：按标题切章节。** `_HEADING_RE = re.compile(r'^(#{1,4})\s+(.+)$', re.MULTILINE)`（`app/rag/text_spliter.py:191`）扫描所有 `#` 到 `####` 的标题行，把文档划成区段：

```python
# app/rag/text_spliter.py:250-261（节选）
for i, (pos, level, title) in enumerate(heading_positions):
    end = (
        heading_positions[i + 1][0]
        if i + 1 < len(heading_positions)
        else len(text)
    )
    sections.append({
        "start": pos,
        "end": end,
        "title": f"{'#' * level} {title}",
        "level": level,
    })
```

每个区段记录 `start/end/title/level`；标题行之前若有正文，作为「无标题前言」插入（`app/rag/text_spliter.py:264-272`）。若整篇没有标题，退化为通用分割（`app/rag/text_spliter.py:206-208`）。

为什么按标题切：**章节是文档作者亲手标注的语义边界**，比任何算法猜的边界都准。副产品是每个切片携带 `section_title`（如 `"## 安装指南"`），这个元数据一路传到 ChromaDB（`knowledge_router.py:241-244`），检索结果可以标出「这段话来自哪一节」——对引用展示很有价值。

**第二步：章节内再细切。** 章节可能长达上万字符，还要按 `_split_generic` 细分（`app/rag/text_spliter.py:217`）。即「先按语义大边界切，再按长度限制切」。

#### 3.4 递归字符分割：中文分隔符清单是本文件的精华

```python
# app/rag/text_spliter.py:288-306（节选）
from langchain_text_splitters import RecursiveCharacterTextSplitter

splitter = RecursiveCharacterTextSplitter(
    chunk_size=self.chunk_size,
    chunk_overlap=self.chunk_overlap,
    separators=[
        "\n\n\n",           # 多空行分隔的章节
        "\n\n",             # 段落
        "\n",               # 单换行
        "。",               # 中文句号
        ". ",               # 英文句号 + 空格
        "！", "!",          # 感叹号
        "？", "?",          # 问号
        "；", ";",          # 分号
        "，", ",",          # 逗号
        " ",                # 空格（最终兜底）
    ],
    length_function=len,
)
```

**算法（递归字符分割）逐步讲**：给定分隔符优先级列表，从最高优先级开始尝试切：用 `\n\n\n` 切出来的每段如果 ≤ chunk_size，就保留；超过 chunk_size 的段，用下一级分隔符继续切。递归直到某段的长度达标，或分隔符用尽。最后把相邻的小段**合并**回 chunk_size 附近（`_merge_splits`），并保留 overlap。

**为什么不能直接用 LangChain 的默认分隔符**：`RecursiveCharacterTextSplitter` 的默认列表是 `["\n\n", "\n", " ", ""]`——这套假设是**英文**的：英文词间有空格，所以「空格」是有意义的兜底边界。中文没有词间空格，如果一段几百字的中文没有任何换行，默认配置会一路跌到字符级硬切，句子会被拦腰截断（「…这就是幂等设」「计的核心…」）。本项目显式加入 `。！？；，` 四个中文标点层级，把「句/分句」变成了合法的切分边界，**让切点尽量落在语义停顿处**——这是中文 RAG 最常被忽略的细节之一。

**排序的讲究**：`"\n\n\n"` 到 `"\n"` 保证先按结构切；然后是句末标点（。！？）；分号、逗号越靠后意味着越不情愿在那里断开——因为逗号两侧语义联系更紧。`" "` 放在最后，只在前面全都找不到时兜底（比如一整段无标点的英文/代码）。

**一个从源码验证出来的边界情况**：`RecursiveCharacterTextSplitter.__init__` 的逻辑是 `self._separators = separators or ["\n\n", "\n", " ", ""]`——传入自定义列表后，默认列表里的 `""`（终极字符级兜底）**不会**被追加。所以如果某段文本不含列表里任何一个分隔符且长度超限，它会**原样作为一个超长 chunk 输出**（不会报错、不会硬切）。本项目的中文语料几乎总含标点，实际影响有限；但这提醒我们：**用自定义 separators 时要自己确认兜底链条完整**。

#### 3.5 异步包装：`run_in_executor`

```python
# app/rag/text_spliter.py:109-117
async def async_split_with_sections(self, text, doc_type="txt"):
    """异步分割文本，返回内容及章节元数据"""
    import asyncio
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(
        None, self.split_with_sections, text, doc_type
    )
```

在干什么：切分本身是纯 CPU 的同步计算，直接调用会**阻塞事件循环**（50MB 的文本切起来不少时间）。`run_in_executor(None, ...)` 把它丢进 asyncio 默认线程池执行，事件循环得以继续处理其他请求。`None` 表示用默认 executor。

换个写法：Python 3.9+ 可以用 `asyncio.to_thread(...)`，是 update 过的等价写法；`get_event_loop()` 在较新版本中也建议改为 `get_running_loop()`（在协程内语义更明确）。功能上都等价。

#### 3.6 语义合并（`merge_similar_chunks`）：思路讲清，现状说透

```python
# app/rag/text_spliter.py:145-157（节选）
for i in range(1, len(chunks)):
    sim = self._cosine_similarity(merged_embs[-1], embeddings[i])

    if sim >= self.merge_threshold:
        merged_texts[-1] = merged_texts[-1] + "\n\n" + chunks[i]
        # 合并后的 embedding 取移动平均
        merged_embs[-1] = [
            (a + b) / 2
            for a, b in zip(merged_embs[-1], embeddings[i])
        ]
    else:
        merged_texts.append(chunks[i])
        merged_embs.append(embeddings[i])
```

思路：相邻切片如果语义高度相似（余弦 ≥ 0.85），说明它们大概率在讲同一件事，合并成一个切片可以减少碎片、提升单条向量的信息密度。合并后不是重新编码，而是取两个向量的**移动平均**近似（省一次 API 调用）。

**真实现状**：这个方法当前**没有任何调用方**，上传链路构造 `TextSplitter()` 时也没传 `embed_model`（传了才有意义）。即「语义合并」目前是一条设计完成但未接线的能力——写文档时要如实说明，别把"代码里有"说成"链路上有"。还要注意它的两个算法特性：只比较**相邻**片段（不能发现隔段相似）；合并会让片段长度失控（合并链条越长，`merged_texts[-1]` 越大），没有长度上限保护。

### ④ 设计动机与替代方案

| 决策 | 选了 | 替代方案 | 为什么 |
| :--- | :--- | :--- | :--- |
| 切分策略 | Markdown 结构感知 + 递归字符（双层） | 固定长度硬切 / 纯递归 | 结构信息是免费的语义信号，固定长度必然切断句子 |
| 切分器 | 封装 LangChain `RecursiveCharacterTextSplitter` + 自定义分隔符 | 完全自研 / 直接用默认分隔符 | 复用成熟递归合并逻辑（overlap/合并很繁琐），只定制中文关键部分——**不是「自研替代」，是「封装 + 定制」** |
| 长度度量 | `len`（字符） | token 计数 | 无 tokenizer 依赖、够用；精确控制 token 得接模型分词器（成本高、收益小） |
| 按类型路由 | md vs 其他 | 全类型统一 | PDF/TXT 没有可靠的标题结构，假装按结构切反而更差 |

### ⑤ 知识点

递归字符分割算法、分隔符优先级与语义边界、chunk_size/chunk_overlap 的取舍、中文无空格对默认切分器的破坏、Markdown 标题解析（正则 + 行扫描）、`run_in_executor` 线程池、余弦相似度、移动平均近似、配置驱动设计。

---

## 9.5 RAG 服务：`app/rag/rag_service.py`

### ① 一句话角色

查询侧的**总指挥**：把「路由之后、提示词之前」的六个阶段串成一条管线——HyDE → 双源检索 → 重排序 → 截断/总结 → 返回 context + sources。

### ② 导出与调用方

| 调用方 | 位置 | 参数差异 |
| :--- | :--- | :--- |
| 聊天链路（自动注入） | `app/routers/chat.py:296-301` | `use_hyde=False`、`top_k=3`、不传 callback |
| RAG 显式接口 | `app/routers/chat.py:736-741` | `use_hyde` 由请求决定（默认 true） |
| 实例创建 | `main.py:201-219`（启动时建好复用） | `enable_summarize` 来自配置、`rerank_model` 来自阶段 3 |

`RagService` 是**无状态**的（只有依赖引用和两个开关），所以可以被 `init_manager` 建一次、全请求复用（`app/routers/chat.py:282-294` 也有「拿不到再现场建」的兜底）。

### ③ 关键实现逐步讲

#### 3.1 模块级的三块常量（每一个都有血泪）

```python
# app/rag/rag_service.py:20-35（节选）
# 重排序专用线程池：CrossEncoder 无原生异步，需 run_in_executor。
_rerank_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="rerank"
)

_HYDE_CACHE_TTL = 3600

# 重排序单文档截断长度（字符）
_RERANK_MAX_DOC_CHARS = 512
```

- `_rerank_pool`：**2 个 worker 的专用线程池**。为什么不用默认线程池？注释（`app/rag/rag_service.py:21-22`）——避免与 LLM 等任务抢线程；重排是 CPU 密集的，2 个并发足够，多了只会互相拖慢（CPU 核数有限）。线程名前缀 `rerank` 方便排查线程问题。
- `_HYDE_CACHE_TTL = 3600`：HyDE 结果缓存一小时。
- `_RERANK_MAX_DOC_CHARS = 512`：截断长度的完整论证在 `app/rag/rag_service.py:30-35` 的注释里（406s 事故的结论，见实战案例）。

**注意**：`_rerank_pool` 在进程生命周期内**从未被 shutdown**（全仓库无调用点），进程退出时靠 OS 回收。对长驻服务无实际影响，属于可以改进的小点。

#### 3.2 `query()`：六阶段主流程

```python
# app/rag/rag_service.py:101-136（节选）
# 阶段 1: 推送思考状态
await self._notify(thinking_callback, "thinking", "正在分析您的问题...")

# 阶段 2: HyDE - 生成假设性回答
hyde_text = query_text
if use_hyde and self.chat_model:
    await self._notify(thinking_callback, "hyde", "生成假设性回答...")
    hyde_text = await self._generate_hyde(query_text, user_id)

# 阶段 3: 双源检索
await self._notify(thinking_callback, "retrieval", "检索相关文档...")
rag_results, note_results = await asyncio.gather(
    self.vector_store.search_documents(hyde_text, user_id, top_k=top_k * 2),
    self.vector_store.search_notes(hyde_text, user_id, top_k=top_k * 2),
)
...
# 阶段 4: 重排序
if self.rerank_model:
    all_results = await self._rerank(query_text, all_results, top_k)
else:
    all_results = all_results[:top_k]
```

逐阶段说明：

**阶段 1 思考通知**：`_notify` 只是把 `{"event": ..., "message": ...}` 交给回调（`app/rag/rag_service.py:381-394`）。**当前所有调用方都没有传 `thinking_callback`**（全仓库检索确认），所以这些事件实际不会推送——这是一条预留的接口。将来接 SSE 时把回调接上即可，管线无需改动。

**阶段 2 HyDE**：`use_hyde` 且 chat_model 可用才走；`hyde_text` 默认等于原 query，**失败/关闭时天然回退**。

**阶段 3 双源检索**：
- 知识库 + 笔记库**并行**（`asyncio.gather`），总耗时取两者较慢的那个；
- 每个源各取 `top_k * 2` = 6 条候选，给重排留出淘汰空间——**粗排多召回、精排再收敛**是标准架构（第 14 章 Q2 有展开）；
- 合并后给每条打上 `source` 标记（`"knowledge"` / `"notes"`，`app/rag/rag_service.py:119-125`），这个标记一路传到前端的引用卡片；
- **空结果提前返回**（`app/rag/rag_service.py:127-129`）：`context=""`、`sources=[]`、`route_score=inf`——调用方拿到空 context 直接跳过注入，省掉重排的 6~12 秒。

**阶段 4 重排序**：注意传入的是**原始 `query_text` 而不是 `hyde_text`**（`app/rag/rag_service.py:134`）。HyDE 生成的假设答案只用于**召回**（提升语义匹配面），精排阶段用真实问题直接和文档比对——假设答案里的编造内容不会污染精排。没有重排模型时退化为「按向量分数取前 top_k」。（这是对代码行为的合理解读，注释未明说动机。）

**阶段 5 总结/截断**：二选一，默认走截断（见 3.6）。

**阶段 6 组装返回**：

```python
# app/rag/rag_service.py:147-161（节选）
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
```

- `sources` 里的 content **截到 200 字符**——只给前端展示引用卡片摘要，不必回传全文；
- `route_score` 在这里恒为 0.0（成功路径）或 `inf`（无结果）——真正的路由分是在 `chat.py` 调 `compute_route_score` 时算的，这里的字段只是接口占位的遗留。**别被字段名误导**。

#### 3.3 `_generate_hyde`：为什么「编一个假答案」能提升召回

HyDE = Hypothetical Document Embeddings。原理一句话：**用户的问题和文档里的答案，语言分布不一样**。「如何防止订单重复提交？」是疑问句、短、口语；文档里写的是「使用幂等键 + 唯一索引保证订单创建幂等」——陈述句、术语密集。两者的向量天然有系统性偏差。

HyDE 让 LLM 先编一个「假答案」（允许不准确），**用假答案的向量去检索**——假答案即便内容错，用词、句式分布也更接近真文档，命中率更高。

```python
# app/rag/rag_service.py:185-201（节选）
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
```

**Redis 缓存键的设计**（`_hyde_cache_key`，`app/rag/rag_service.py:207-211`）：

```python
model_name = getattr(self.chat_model, "model_name", "unknown")
query_hash = hashlib.md5(query.encode("utf-8")).hexdigest()[:16]
return f"hyde:v1:{model_name}:{user_id}:{query_hash}"
```

四段式的讲究：
- `hyde:v1` — 命名空间 + 版本号，将来改 prompt 模板时 bump 到 v2，旧缓存自然失效，不用手动清；
- `model_name` — 换模型后不会命中旧模型生成的缓存（不同模型生成的假设答案分布不同）；
- `user_id` — 防跨用户命中（同一问题不同用户的 HyDE 结果理论上可以共享，但保守设计避免任何信息串用）；
- `query_hash` — 16 位 MD5 前缀，够短且碰撞概率可忽略；**不把 query 原文当 key** 避免 Redis 里的注入/长度问题。

**失败降级**（`app/rag/rag_service.py:203-205`）：`except Exception` → `logger.warning` → `return query`。HyDE 挂了就用原问题检索，**检索质量略降但不中断**。缓存读写各自还有一层静默降级（`_get_hyde_cache` / `_set_hyde_cache` 里 Redis 异常返回 None / pass，`app/rag/rag_service.py:213-228`）——Redis 整体挂掉时 HyDE 功能仍在，只是每次都要调 LLM。这是**分层降级**的好例子：LLM 层、缓存层各自兜底，互不牵连。

**为什么聊天链路关掉 HyDE**：多一次 LLM 调用 = 首字延迟 +1~3 秒；而 `_run_rag` 与主 Agent 是并行跑的，HyDE 会把 RAG 耗时拉长到可能拖慢整体首字。知识库专门的 `/chat/rag` 接口（`app/routers/chat.py:696`）才默认开启。

#### 3.4 `_rerank`：CrossEncoder 的正确打开方式

```python
# app/rag/rag_service.py:251-287（节选）
pairs = [
    (
        (query or "")[:_RERANK_MAX_DOC_CHARS],
        (doc.get("content") or "")[:_RERANK_MAX_DOC_CHARS],
    )
    for doc in documents
]

loop = asyncio.get_event_loop()
t0 = time.perf_counter()
raw_scores = await loop.run_in_executor(
    _rerank_pool,
    lambda: self.rerank_model.predict(pairs)
)
logger.debug(...)
if hasattr(raw_scores, "__len__"):
    scores = [float(s) for s in raw_scores]
else:
    scores = [float(raw_scores)] * len(documents)

for i, doc in enumerate(documents):
    doc["rerank_score"] = scores[i]

documents.sort(key=lambda x: x.get("rerank_score", 0), reverse=True)
return documents[:top_k]
```

逐步拆解：
1. **构造 (query, doc) 对**：CrossEncoder 的输入是拼接后的文本对，两侧都截断到 512 字符（截断理由见案例三）；
2. **丢进专用线程池**：CrossEncoder 是同步 CPU 推理，没有原生异步接口。`run_in_executor(_rerank_pool, ...)` 把它挪出事件循环——**否则一次重排会卡死整个服务的所有请求**（不是慢，是全站无响应）；
3. **`predict()` 不是 `compute_score()`**：这是本模块最重要的一行注释（`app/rag/rag_service.py:261-263`），也是案例一的主题；
4. **返回值归一化**：`predict` 返回 `np.ndarray`；某些版本在单对输入时返回裸标量。`hasattr(raw_scores, "__len__")` 判断「可长度枚举」→ 逐个转 float；否则把标量复制 N 份（虽然语义上不对，但至少不崩）。**先统一成 list 再逐下标赋值**，规避了案例二的「整数组赋给每篇文档」事故；
5. **排序**：写 `rerank_score` 到每条结果上（保留原始 score 供前端展示），按它降序，取 top_k；
6. **失败兜底**：`except Exception` → warning → `documents[:top_k]`（退回向量排序）。

**CrossEncoder 与 Bi-Encoder 的核心差异**（呼应 9.2）：Bi-Encoder 把 doc 单独编码成向量，`query` 和 `doc` 之间没有交互，只能比较「整体方向」；CrossEncoder 把两者拼起来过一次 Transformer，注意力机制能在 query 和 doc 的**词级别**交互——「幂等」在 query 里和 doc 里的具体对应关系被直接建模。所以精度高得多，代价是无法预计算：N 篇文档 = N 次完整前向。这就是「为什么必须先向量召回再重排」的根本原因（不能全量重排）；也解释了为什么模型名是 `BAAI/bge-reranker-v2-m3`（`config/chroma.yaml:26`）——BGE 系列的 reranker，中文效果好。

#### 3.5 `_summarize_documents` / `_summarize_single`

```python
# app/rag/rag_service.py:313-325（节选）
tasks = [
    self._summarize_single(query, doc["content"])
    for doc in documents
]
summaries = await asyncio.gather(*tasks, return_exceptions=True)

valid_summaries = [
    s for s in summaries if isinstance(s, str) and s.strip()
]
return "\n\n".join(valid_summaries)
```

- **并发**：Top 3 文档的总结同时发起（`asyncio.gather`），总耗时 ≈ 最慢的一篇而不是三篇之和；
- `return_exceptions=True`：某篇失败也不炸掉整批，失败结果在列表里被过滤掉（过滤条件 `isinstance(s, str) and s.strip()`——异常对象不是 str，空串被 strip 掉）；
- `_summarize_single` 的 prompt 把文档截到 2000 字符（`app/rag/rag_service.py:342`），失败时返回 `document[:500]` 兜底（`app/rag/rag_service.py:353`）；
- 无 chat_model 时退化为「`\n\n---\n\n` 直接拼接原文」（`app/rag/rag_service.py:309-311`）。

#### 3.6 `_truncate_documents`：为什么默认走截断而不是 LLM 总结

```python
# app/rag/rag_service.py:372-379
parts = []
for doc in documents:
    content = doc.get("content", "")
    if len(content) > max_chars:
        content = content[:max_chars]
    parts.append(content)

return "\n\n---\n\n".join(parts)
```

默认 `max_chars=800`。**为什么是它而不是 LLM 总结**——三个理由：
1. **延迟**：LLM 总结每篇要一次额外调用（几百 ms~数秒 × 3 篇并发），而截断是纯内存操作（微秒级）。聊天场景首字延迟第一优先；
2. **信息保真**：总结是「有损压缩」，且用的是快模型/小 prompt，可能把对用户关键的细节丢掉；而 context 最终是喂给**更强的主 Agent**的，让它自己看原文，理解质量反而更高。注释原话：「让 Agent 在生成回答时自行理解原始内容」（`app/rag/rag_service.py:359-360`）；
3. **成本**：每轮对话多 3 次 LLM 调用是纯浪费。

**配置现状**：`enable_summarize` 来自 `get_rag_config()`（`main.py:214`），即 `config/agent.yaml:98` 的 `enable_summarize: true`——**但 `.env` 里 `RAG_ENABLE_SUMMARIZE=false` 会覆盖它**（`app/utils/config.py:118-120` 的环境变量覆盖逻辑）。所以实际运行默认是「截断模式」。另外 `config/agent.yaml:100` 的 `truncate_max_chars: 800` **没有任何代码读取**（全仓库检索确认）——`_truncate_documents` 的默认参数恰好也是 800，属于「配置与硬编码巧合一致」，改 YAML 不生效 ⚠️。

**截断 800 字符对知识库切片合理吗**？知识库切片本身约 1024 字符，截 800 损失不大；但笔记库是整篇存储（可达数万字符），截 800 意味着**长笔记只把开头 800 字符喂给 Agent**。这是已知局限，与案例三同源——笔记库的「整篇存储」决策在检索、重排、截断三个环节都留下了代价。

#### 3.7 六阶段与 SSE 事件的对应

`_notify` 的事件类型是固定的六种：`thinking / hyde / retrieval / reorder / summarize`（`app/rag/rag_service.py:386-388` 列出的注释）。当前无调用方传 callback，事件只在代码层面存在；接上后前端可以展示「正在生成假设性回答…」这类过程态。**这是「接口先行」的设计**：管线不必为可视化改造。

### ④ 设计动机与替代方案

| 决策 | 选了 | 替代方案 | 为什么 |
| :--- | :--- | :--- | :--- |
| 召回数量 | top_k*2（6+6） | 各自 top_k | 给精排留淘汰空间；倍数是延迟与召回的折中 |
| HyDE 缓存 | Redis + 四段 key | 内存字典 | 多 worker 共享、可 TTL；key 里带模型名防切换污染 |
| 重排线程 | 专用 2-worker 池 | 默认池 / `to_thread` | 隔离 CPU 密集任务，防饿死 LLM 调用 |
| 上下文组装 | 默认截断，可配 LLM 总结 | 总是总结 | 延迟优先；主 Agent 自己读原文质量更好 |
| 失败策略 | 逐层降级（HyDE→原query、重排→原序、Redis→跳过缓存） | 直接抛错 | RAG 是增强功能，挂掉不能让对话不可用 |

### ⑤ 知识点

HyDE 原理与适用场景、Redis 缓存键设计（命名空间/版本/模型名/用户）、CrossEncoder vs Bi-Encoder、`run_in_executor` 与专用线程池、`asyncio.gather` 并发、`return_exceptions`、截断 vs 摘要的取舍、分层降级、环境变量覆盖 YAML 的配置优先级。

---

## 9.6 任务队列：`app/rag/task_queue.py`

### ① 一句话角色

一个**线程安全的生产者-消费者队列**：为「多线程并行切片 → 单线程串行写 ChromaDB」这种管线准备的协调骨架。

### ② 导出与调用方

`class TaskQueue`（`app/rag/task_queue.py:14`）。**当前没有任何调用方**——对全仓库（排除 `.venv`）检索 `TaskQueue`，命中只有定义本身。这是一个**未接线的设计件**，如实记录。

### ③ 关键实现逐步讲

```python
# app/rag/task_queue.py:24-45（节选）
def __init__(self, maxsize: int = 0):
    self._queue = queue.Queue(maxsize=maxsize)
    self._lock = threading.Lock()
    self._done = False

def put(self, item: Any, timeout: Optional[float] = None) -> None:
    if self._done:
        raise RuntimeError("队列已关闭，无法添加任务")
    self._queue.put(item, timeout=timeout)

def get(self, timeout: Optional[float] = None) -> Optional[Any]:
    try:
        return self._queue.get(timeout=timeout)
    except queue.Empty:
        return None
```

- 内部直接用 `queue.Queue`——它自身就是线程安全的，`self._lock` 实际只保护 `_done` 这个标志位；
- `maxsize=0` 表示无界队列（生产者永不阻塞）；给正整数则是**背压**：队列满时 `put` 阻塞，防止生产速度远超消费速度导致内存堆积；
- `_done` 标志 + `close()`（`app/rag/task_queue.py:66-68`）实现**优雅关闭**：关闭后 `put` 抛 `RuntimeError`（拒绝新任务），而消费者把队列里的存量处理完自然退出；
- `task_done()`（`app/rag/task_queue.py:62-64`）转发 `queue.Queue.task_done`，配合 `join()` 可以等待全部完成（本类没封装 join）；
- `get` 把 `queue.Empty` 异常转成返回 `None`（`app/rag/task_queue.py:57-60`）——调用方通过「返回 None」判断空闲/超时，而非处理异常。

### ④ 为什么会有这个文件（解决什么并发问题）

类注释说得很明确（`app/rag/task_queue.py:5-7`）：协调**多线程切片**与**单线程写入**。设计意图可以还原为：

1. **切片是 CPU 密集、可并行的**：大文档切分成百上千片，多线程切更快；
2. **ChromaDB 写入必须串行**：本地 SQLite 后端对并发写不友好（锁冲突），且 Embedding 有 API 限流（20 条/批）——写入侧天然适合单消费者；
3. **队列解耦两者**：生产者只管切完就丢，消费者按自己节奏（分批 + 限速）写库；`maxsize` 做背压防止大文件把内存撑爆。

**但要区分设计和现状**：9.3 里已经看到，`VectorStoreService` 的单例 + 延迟初始化解的是「客户端唯一」；当前上传链路的实际写入是**调用方 await 的单次批量 upsert**（`knowledge_router.py:249`），并没有走「多线程切片 → 队列 → 单消费者」这条路（切片也是 `run_in_executor` 一次性完成的）。所以：

- 当文档量级是「单个用户几十 MB」时，一次性批量 upsert 足够（内部分批 20 条，Sync API 调用）；
- 如果将来做「一个文档几百 MB」或「多文件并发上传」，`TaskQueue` 这个骨架就可以接上——这是**提前写好但工程上暂不需要**的组件，读代码时不要被「有类就以为在用」误导。

### ⑤ 知识点

生产者-消费者模式、`queue.Queue` 线程安全语义、有界队列与背压、优雅关闭（拒新任务 + 排空存量）、异常转返回值的接口风格。

---

## 9.7 上传侧：`app/routers/knowledge_router.py`

### ① 一句话角色

知识库的 HTTP 门面：**上传（SSE 实时进度）、列表、详情、删除**四个端点，并把「校验 → 解析 → 切分 → 嵌入 → 入库」串成一条带进度反馈的流水线。

### ② 导出与调用方

| 端点 | 方法 | 说明 |
| :--- | :--- | :--- |
| `/knowledge/upload` | POST | SSE 流式进度，限流 20 次/端点（`knowledge_router.py:289`） |
| `/knowledge/documents` | GET | 当前用户文档列表（按创建时间倒序） |
| `/knowledge/documents/{doc_id}` | GET | 文档详情 |
| `/knowledge/documents/{doc_id}` | DELETE | 删除（MySQL + ChromaDB 向量 + 本地文件三方清理） |

前端调用在 `front/src/api/endpoints.ts:107-111`；进度条消费逻辑在 `front/src/pages/KnowledgeBase.tsx:87-118`。

### ③ 关键实现逐步讲

#### 3.1 入口：先校验，再决定是否流式

```python
# app/routers/knowledge_router.py:302-313（节选）
max_size = int(os.getenv("MAX_UPLOAD_SIZE_MB", "50"))
content = await read_upload_limited(file, max_size)
file_size = len(content)
ext = validate_upload_file(file.filename, file_size, max_size)
md5 = calculate_md5_bytes(content)
```

顺序和限额：
1. **`read_upload_limited`**（`app/utils/file_handler.py:243-281`）：按 1MB 分块读，超限**立即中断**——注释写明动机「防内存 DoS」（`file_handler.py:246-248`）。先看 `UploadFile.size`（Starlette 已 spool 到临时文件的实际大小）做预检，再流式累计。如果直接 `await file.read()` 一次性读入，一个 10GB 的请求就能打爆进程内存；
2. **`validate_upload_file`**（`file_handler.py:193-240`）：扩展名三连——不在禁止列表（`FORBIDDEN_EXTENSIONS`，`file_handler.py:34-40`：exe/sh/zip/dll 等）、必须在 `{.pdf, .md, .txt}` 白名单里、大小不超限。返回标准化扩展名（注意：返回值 `ext` 在后续代码里**没有被使用**，属于可清理的小冗余——`knowledge_router.py:309`）；
3. **MD5 去重**（`knowledge_router.py:314-338`）：按 `(md5_hash, user_id)` 查 `knowledge_documents`，命中就直接回一条 `completed` + `已跳过上传` 的 SSE 流。注意去重是**按用户**的（同一文件不同用户互不影响），且用整文件 MD5 而不是文件名。

大小上限 50MB 来自 `MAX_UPLOAD_SIZE_MB=50`（`.env:62`）。**一个必须如实指出的现状**：README 和第 1 章写的「用户配额 500MB」在**知识库上传路径中没有实现**——全仓库检索 `USER_STORAGE_QUOTA_MB` 只在 `app/services/chat_attachment_service.py:123` 出现，那是**聊天附件**的配额校验。知识库上传目前只校验单文件 50MB，没有累计容量检查。⚠️ 待确认：是产品层面有意简化，还是待补的功能。

#### 3.2 解析：PDF 用 PyMuPDF，其他直接解码

```python
# app/routers/knowledge_router.py:133-146（节选）
if file_type in ("text/plain", "text/markdown") or safe_name.endswith((".txt", ".md")):
    text_content = content.decode("utf-8", errors="replace")
elif safe_name.endswith(".pdf"):
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=content, filetype="pdf")
        text_parts = []
        for page in doc:
            page_text = page.get_text()
            if page_text:
                text_parts.append(page_text)
        doc.close()
        text_content = "\n\n".join(text_parts)
```

- **PyMuPDF（`import fitz`）** 做 PDF 文本层抽取：`fitz.open(stream=content, ...)` 直接从内存字节打开，不落盘；逐页 `get_text()`，空页跳过，页间用 `\n\n` 拼接（保留段落边界给切分器）；
- 整个过程**三层降级**：`ImportError`（没装库）→ 纯文本解码；解析异常 → 纯文本解码；外层还有一层总兜底（`knowledge_router.py:156-158`）；
- `decode("utf-8", errors="replace")`：非法字节替换成 � 而不是抛异常——「宁可内容有损也不让上传失败」的取舍。

**注意一个已知局限**：扫描版 PDF（图片型）没有文本层，`get_text()` 返回空，最终切片数为 0——文档能上传成功但检索不到任何内容。走 OCR 才能解决，当前没有。⚠️

#### 3.3 切分与向量化入库：先写向量，成功才提交 DB

```python
# app/routers/knowledge_router.py:221-266（节选）
new_db.add(doc)
# 只 flush 生成 doc.id（未提交），向量写入成功后才 commit：
# 避免出现"DB 已提交但向量失败、文档永远不可检索"的数据不一致（审查 P0-8）
await new_db.flush()
await new_db.refresh(doc)

if chunks:
    try:
        vector_store = VectorStoreService()
        chunk_ids = [f"{doc.id}_{i}" for i in range(chunk_count)]
        metadatas = [ {...} for i in range(chunk_count) ]
        await vector_store.upsert_document(
            documents=chunks, metadatas=metadatas, ids=chunk_ids, collection="rag",
        )
    except Exception as ve:
        try:
            Path(file_path).unlink(missing_ok=True)
        except Exception as fe:
            logger.warning(f"清理入库失败的文件失败: {fe}")
        logger.error(f"向量写入失败，文档已回滚: doc_id={doc.id}, error={ve}")
        raise RuntimeError("向量化入库失败，文档未保存，请稍后重试") from ve

await new_db.commit()
```

这段是整个上传链路的**一致性核心**，逐步看：
1. **独立 session**：SSE 是「函数先返回、生成器后执行」，请求级 `Depends(get_db)` 的 session 在函数返回时就关闭了（同样的坑见第 13 章阶段 8），所以生成器里必须自己 `async_session_factory()` 开新 session（`knowledge_router.py:209-211`）；
2. **先 flush 拿 id**：`doc.id` 是自增主键，向量 id 依赖它（`f"{doc.id}_{i}"`），所以必须先在事务里 flush 拿到 id——但**此时不 commit**；
3. **向量写入成功后 commit**：两条存储（MySQL + ChromaDB）没有分布式事务，只能靠**提交顺序**保证「不会出现半成品」：先写向量、后提交 DB。如果向量失败，回滚 DB（session 关闭自动回滚未提交事务）+ 删掉已落盘的文件——用户看到错误，系统里没有任何残留；
4. **反过来会怎样**：如果先 commit 再写向量，向量挂掉后 DB 里躺着一条文档记录但检索不到内容——「幽灵文档」，用户以为上传成功，问什么都说不知道。注释里写明这是一次代码审查（P0-8）的结论。

#### 3.4 SSE 进度：四阶段与百分比约定

```python
# app/routers/knowledge_router.py:96-102（节选）
yield _make_sse_event({
    "event_type": "processing",
    "filename": safe_name,
    "progress": 0,
    "stage": "saving",
    "message": "正在保存文件...",
})
```

阶段划分与进度区间（`knowledge_router.py:74-78` 的注释）：
| 阶段 | progress | 实事件 | 说明 |
| :--- | :--- | :--- | :--- |
| 保存文件 | 0 → 20 | `saving` / `saved` | 写 `data/uploads/{user_id}/{8位uuid}_{安全名}` |
| 解析文档 | 30 → 50 | `parsing` / `parsed` | PDF/文本提取 |
| 文本切片 | 60 → 75 | `splitting` / `splitted` | 带 `chunk_count` 提示 |
| 向量化入库 | 85 → 100 | `vectorizing` / `vectorized` | 含 DB 提交 |
| 完成 | 100 | `completed` | 携带 `document_id` |

然后是统一的 `{"event_type": "finish"}` 结束标记（`knowledge_router.py:355`），异常时发 `{"event_type": "error", "message": "文档处理失败，请稍后重试"}`（`knowledge_router.py:357-363`——**内部异常细节只进日志，不直出客户端**，审查 M15）。

几个工程细节：
- **`await asyncio.sleep(0.1)` / `sleep(0.3)`**（`knowledge_router.py:111`、`:160`）：注释说是「让前端能看到进度变化」——真实上传时这些阶段几乎瞬间完成（除非 PDF 很大），加小延时让进度条不要一闪而过；
- **SSE 报文格式**：`f"data: {json.dumps(data, ensure_ascii=False)}\n\n"`（`knowledge_router.py:60`）——`data:` 前缀 + **空行**结尾，`ensure_ascii=False` 保证中文不被转成 `\uXXXX`；
- **响应头**：`Cache-Control: no-cache` + `X-Accel-Buffering: no`（`knowledge_router.py:337`、`:368`）——后者禁用 Nginx 缓冲，否则真流式会被代理攒成一次性输出；
- **前端为什么不用 `EventSource`**：`EventSource` 只支持 GET 且不能带请求体，而这里是 POST + 文件。前端用 `fetch` + `response.body.getReader()` 手动逐行解析（`front/src/pages/KnowledgeBase.tsx:62-118`），按 `data:` 前缀拆分、`JSON.parse`，再按 `event_type` 分发。

#### 3.5 列表 / 详情 / 删除

- **列表**（`knowledge_router.py:372-388`）：按 `user_id` 过滤 + `created_at` 倒序，`KnowledgeDocumentListResponse(documents, total)` 包一层；
- **详情/删除**（`knowledge_router.py:391-447`）：先按 `(id, user_id)` 双条件查（**防越权**——只按 id 查会让 A 用户删 B 用户的文档），查不到抛 `BusinessError(DOCUMENT_NOT_FOUND, 404)`；
- **删除的三方清理**：本地文件 `unlink(missing_ok=True)` → ChromaDB 向量 `delete_document_vectors` → MySQL 记录 `db.delete`。**每一步都包在独立 try/except 里只告警不中断**（`knowledge_router.py:430-445`）——设计取舍是「尽力而为的清理」：ChromaDB 删失败也继续删记录，避免用户被卡住无法删除；代价是可能残留孤儿向量（检索不到内容但占用空间）。⚠️ 目前没有补偿任务清理孤儿。

### ④ 数据模型对应关系

`KnowledgeDocument`（`app/models/knowledge.py:27-63`）→ MySQL `knowledge_documents` 表：

| 字段 | 类型 | 写入时机 | 用途 |
| :--- | :--- | :--- | :--- |
| `id` | int 自增 | flush 时 | 向量 id 前缀 `{id}_{i}`、删除定位 |
| `user_id` | String(36) FK→users.uuid | 上传时 | 隔离 + 级联删除（`ondelete="CASCADE"`） |
| `filename` | String(500) | 安全文件名 | 展示 |
| `file_path` | String(1000) | 本地路径 | 删除时清理磁盘文件 |
| `file_size` | int | 字节数 | 列表展示 / 统计 |
| `file_type` | String(100) | MIME | 解析策略 |
| `md5_hash` | String(32) 索引 | 上传时 | 去重查询走索引 |
| `chunk_count` | int | 切片后回填 | 展示「切了多少片」 |
| `created_at` / `updated_at` | DateTime | server_default | 排序 / 展示 |

Schema 层（`app/schemas/knowledge.py`）**不返回 `file_path`**——服务器磁盘路径属于内部信息，没必要暴露给前端（`KnowledgeDocumentResponse` 只有 id/文件名/大小/类型/md5/切片数/时间，`schemas/knowledge.py:13-25`）。`ChunkDetail` / `ChunkListResponse`（`schemas/knowledge.py:34-46`）定义了切片查看的模型，**当前没有对应路由**（预留）。

### ⑤ 知识点

SSE 协议（`data:` 行 + 空行、`text/event-stream`、禁用代理缓冲）、`StreamingResponse` 与请求上下文生命周期、流式读文件防内存 DoS、MD5 去重、PyMuPDF（fitz）文本抽取、白名单 + 黑名单双重校验、跨存储一致性（先写向量后提交 DB）、多租户越权防护（`(id, user_id)` 双条件）、`xAccel-Buffering`、fetch + ReadableStream 手动解析 SSE。

---

## 9.8 运维视角：维度漂移与无损重嵌

### 9.8.1 启动时到底发生了什么（`main.py:165-219`）

`BackgroundInitManager` 把重型资源的初始化放到后台三阶段顺序执行（`main.py:39-50`），每阶段完成 set 一个 `asyncio.Event`，请求路径用 `wait_for(event.wait(), timeout=…)` 等待：

| 阶段 | 方法 | 做什么 | 事件 |
| :--- | :--- | :--- | :--- |
| 1 | `_init_models`（`main.py:125-163`） | Chat（含 thinking 实例）/ Embedding / Vision / 分类器 / Plan 模型 | `stage1_complete` |
| 2 | `_init_services`（`main.py:165-178`） | `VectorStoreService(embed_model=...)` + `NoteService` | `stage2_complete` |
| 3 | `_init_reranker`（`main.py:180-199`） | `CrossEncoder(model_name)`，**30 秒超时保护**，线程池加载避免阻塞事件循环 | `stage3_complete` |
| 4 | `_init_rag_service`（`main.py:201-219`） | 组装 `RagService`（复用前三阶段产物） | — |

设计要点：
- **每个阶段失败只降级不阻断**（各自 try/except + warning）：重排模型加载超时/失败 → `self.reorder_service = None` → RagService 的 `rerank_model=None` → 检索退回向量排序（`app/rag/rag_service.py:133-136`）；
- **RagService 启动时建好、请求间复用**（`main.py:202` 注释「复用，避免每次请求重建」）——重排模型是几百 MB 级别的对象，绝不能每请求加载；
- 聊天链路的等待有超时（`chat.py:266` 等 5 秒），等不到就直接跳过 RAG 不拖慢对话。

### 9.8.2 为什么换 Embedding 模型必须重建向量库

向量不是「意思」，而是**某个模型在这个维度空间里的坐标**。模型一换：

1. **维度可能变**：`text-embedding-v3` 是 1024 维，而迁移脚本注释记载当时的 `qwen3.7-text-embedding` 是 2560 维（`scripts/manual/migrate_embeddings_2560.py:3-9`；本机实测该模型当前返回 1024 维，见 9.8.5）——**换模型/换版本都可能换维度**，而不同维度根本无法参与同一索引，检索会直接抛 `InvalidArgumentError`；
2. **即使维度相同，空间也不兼容**：两个模型的「语义坐标系」不同（哪一维表示情感、哪一维表示主题并不一致）。用模型 B 的 query 向量去和模型 A 建库的 doc 向量算余弦，结果近似随机。这就是 9.3.4 里说的「同维度不同模型校验不出来的坑」；
3. **HNSW 索引更是绑定**：`{"hnsw:space": "cosine"}` 在集合创建时定死，已有的图结构也是按旧向量构建的。

所以结论是**没有「原地换模型」这回事**，只有「用新模型重新嵌入所有原文」。

### 9.8.3 无损重嵌：`scripts/manual/migrate_embeddings_2560.py`

**为什么能无损**：ChromaDB 建库时把**原文（`#document`）**也持久化了（9.3.5 提过），所以不需要回到 MySQL / 原始文件去取文本——直接把库里的原文捞出来重新编码即可。脚本头部的「迁移原理」（`migrate_embeddings_2560.py:11-15`）写得很清楚。

流程逐步（`migrate_embeddings_2560.py:63-99`）：

```python
# 1) 读出全量原文与元数据
data = old.get(include=["documents", "metadatas"])
ids = data.get("ids") or []
docs = data.get("documents") or []
metas = data.get("metadatas") or []
...
# 2) 删除旧集合并重建（维度由首次 upsert 定为 2560）
client.delete_collection(name)
new = client.create_collection(name, metadata={"hnsw:space": "cosine"})

# 3) 分批重嵌入并回填（保留原 id 与 metadata）
for start in range(0, total, BATCH_SIZE):
    ...
    embeddings = embed_model.embed_documents(batch_docs)
    new.add(ids=ids[start:end], embeddings=embeddings,
            documents=batch_docs, metadatas=metas[start:end])
    time.sleep(0.2)  # 轻量限速，避免 API 限流
```

要点：
1. **两个集合都迁移**（rag + notes，`migrate_embeddings_2560.py:50-51`）；
2. **id 和 metadata 原样保留**——迁移后 `document_id` / `note_id` 关联关系不变，MySQL 侧零改动；
3. **批量 20 条**与 `vector_store.EMBEDDING_BATCH_SIZE` 保持一致（`migrate_embeddings_2560.py:40`）；
4. **`time.sleep(0.2)` 限速**防 API 限流——一次性几千条嵌入请求会被 DashScope 掐；
5. **新集合的维度由首次 `add` 自然确定**——不需要也不能显式指定维度，ChromaDB 从向量本身推断；
6. **使用说明**（`migrate_embeddings_2560.py:17-20`）：推荐先**停掉后端**再跑（避免 SQLite 文件锁冲突），跑完校验输出的 count/dimension，再重启。

**风险的诚实说明**：`delete_collection` 之后如果重嵌入中途失败，该集合的向量就没了（原文只在被删的集合里）。脚本没有回滚/断点续传机制，适合「本地小库 + 先把 .env 改好再跑」的运维场景；对生产级数据需要改成「新集合写满 → 校验 → 原子切换别名」的模式。⚠️

### 9.8.4 维度校验的提示信息（把运维动作写进报错里）

回到 9.3.4 的错误信息——它的设计值得单独记住：

```text
向量库维度不匹配：集合 rag 为 1024 维，当前 embedding 模型 qwen3.7-text-embedding 输出 2560 维。
请运行 python scripts/manual/migrate_embeddings_2560.py 迁移向量库，
或将 DASHSCOPE_EMBED_MODEL 恢复为建库时的模型。
```

一条好错误信息的三个要素：**说清现状**（1024 vs 2560）、**给出两条修复路径**（迁移 or 回退配置）、**可直接复制执行**（完整命令）。对比底层原本会抛的 `InvalidArgumentError: Dimensionality of (2560) does not match index dimensionality (1024)`——后者只有「是什么」，没有「怎么办」。**错误信息的质量是运维成本的一部分**。

### 9.8.5 本机实际状态（写作时实测）

**先说结论：本机当前没有维度漂移，校验是通过的。**

- 库侧：`rag_collection` 72 条、`notes_collection` 1 条，维度均为 **1024**（ChromaDB 客户端 `peek` 实测）；
- 模型侧：`.env:16` 配置 `DASHSCOPE_EMBED_MODEL=qwen3.7-text-embedding`，`MODEL_PROVIDER=dashscope`；
- 后端启动日志（2026-10-10 14:39:53）：
  ```
  ChromaDB 初始化完成: rag=rag_collection(72条), notes=notes_collection(1条)
  Embedding 维度一致性检查通过: rag=1024 维
  Embedding 维度一致性检查通过: notes=1024 维
  ```
  校验通过意味着**当前模型的实际输出就是 1024 维**——`_check_embedding_dimension` 是先探针调用模型拿到真实输出维度（`vector_store.py:151`）再比对，不通过会直接抛 `RuntimeError` 让服务起不来。

⚠️ **一处需要修正的说法**：`scripts/manual/migrate_embeddings_2560.py:3-9` 的脚本注释写着「qwen3.7-text-embedding 输出 2560 维」，但本机实测该模型返回的是 1024 维。所以：

- **不要把「本机处于漂移状态」当成事实**（本文早期版本曾据此推断，已更正）——真实的判据只有一个：看启动日志里那两行"维度一致性检查通过"是 1024 还是 2560，或者看服务是否直接起不来并抛出维度不匹配的 `RuntimeError`。
- 迁移脚本本身仍然有效：**它的适用场景是"某天你把模型换成真正输出 2560 维的那个"**，那时 ChromaDB 会拒绝写入不同维度的向量，按脚本流程重嵌即可。
- 这也是一堂运维课：**注释和文档会过期，运行时的探针不会**——所以这段代码把判定做成了启动期实测，而不是读配置里的一个常量。

### ⑤ 知识点

后台三阶段初始化与事件就绪通知、超时保护、模型热对象复用、Embedding 维度与语义空间绑定、ChromaDB 原文持久化、无损重建流程（读→删→重建→分批重嵌）、API 限速、把修复动作写进错误信息。

---

## 9.9 谁在调用 RAG：接口关系总表

把前面各节的调用关系收拢成一张表，方便顺着代码走。

| 调用点 | 入口 | 调用什么 | 关键参数 |
| :--- | :--- | :--- | :--- |
| 聊天主链路（自动） | `app/routers/chat.py:260` `_run_rag()` | `compute_route_score` → `RagService.query` | `use_hyde=False`、`top_k=3`、阈值 `RAG_ROUTE_THRESHOLD=0.5` |
| RAG 显式接口 | `POST /api/v1/chat/rag`（`chat.py:696`） | `RagService.query` | `use_hyde` 默认 true、`top_k` 1~10（`app/schemas/chat.py:39-43`） |
| 笔记语义搜索（Agent 工具） | `app/ai_service/agent_tools.py:213` `search_notes_tool` | `NoteService.semantic_search` → `VectorStoreService.search_notes` | 返回 200 字符摘要 + note_id |
| 笔记双写 | `app/services/note_service.py:784` | `upsert_document(collection="notes")` | 整篇一条，id=`note_{uuid}` |
| 知识库上传 | `app/routers/knowledge_router.py:249` | `upsert_document(collection="rag")` | 切块多条，id=`{doc_id}_{i}` |
| 删除 | `knowledge_router.py:440` / `note_service.py:442` | `delete_*_vectors` | — |

**路由决策**（`_run_rag` 的阈值判断、引用卡片对分类器的污染等）属于 Agent 章节，**详见第 7 章**；本章只保证「被调用之后」的部分讲透。

**RAG 结果最终去了哪**：`rag_context` 经 `chat.py` 的 system_prompt 组装，以 `<reference>` 标签块注入（第 13 章有完整时序），`rag_sources` 在 SSE 的 `done` 事件里带回前端渲染引用卡片（`chat.py:656-663`）。

---

## 实战调试案例

这一节是本章的核心价值：三个真实 bug/事故的完整记录。它们共同的教训是——**「看起来在工作」是 RAG 调试中最危险的错觉**。

### 案例一：重排序「静默失效」——改了半年代码，它从未执行过

**现象**：RAG 检索结果的相关性一直不理想，但系统「没有报错」——日志正常、接口正常、回答质量平庸。直觉上会怀疑模型能力、prompt 质量，唯独不会怀疑重排序。

**排查**：在 `_rerank` 里加日志断点后发现——**重排序从未真正执行**，每次都走了 except 分支退回原始排序。

**根因**：代码调用的是 `self.rerank_model.compute_score(pairs)`。

```python
# 原实现（错误）：app/rag/rag_service.py:261-263 的注释记录了这次事故
# 打分接口是 predict()：compute_score 是 FlagEmbedding 的 API，
# sentence-transformers 的 CrossEncoder 没有该方法 → 原实现每次必然
# AttributeError 被 except 吞掉，重排序长期静默降级为原始排序。
```

- `compute_score()` 是 **FlagEmbedding**（BGE 的官方库）里 `FlagReranker` 的 API；
- 本项目实际加载的是 **sentence-transformers 的 `CrossEncoder`**（`main.py:183`、`main.py:192`），它的打分接口是 `predict()`；
- CrossEncoder 对象上没有 `compute_score` 属性 → 每次调用抛 `AttributeError` → 被 `_rerank` 的宽泛 `except Exception` 捕获 → `logger.warning("重排序失败，使用原始排序")` → 返回向量排序结果。

**为什么这个 bug 活了很久**：三个因素叠加——
1. **异常被吞**：`except Exception` 把致命错误降级成一条 warning，正常日志级别（默认 INFO）根本看不到；
2. **降级行为「合理」**：退回向量排序仍然能返回「看起来相关」的结果，功能没有硬性中断，没人会察觉；
3. **没有对照**：相关性是主观感受（「还行但不够好」），没有 A/B 或离线评测去量化「重排到底有没有带来增益」。

**这就是「静默降级」反模式**：把「功能失效」伪装成「功能正常但效果一般」。它比崩溃危险得多——崩溃会被立刻发现并修复，静默降级可能在生产环境潜伏数月。

**修复**：改用 `predict()`，并保留 except 兜底。同时增加了耗时日志（`app/rag/rag_service.py:272-275`），让「重排是否执行、花了多久」变成可观测事实。

**防御性教训**（可以推广到任何 RAG 系统）：
- 降级路径要有**可观测信号**：warning 级别 + 关键字段（这里可以加 `degraded=true` 到返回值），别藏在 debug 日志里；
- 第三方库的 API 名称**必须对着装的库验证**，不能凭记忆（FlagEmbedding 和 sentence-transformers 是两套生态，很多教程混着写）；
- 效果类功能（重排、HyDE）上线后要有**对照验证**：临时关掉它跑几组 query，对比结果差异，确认它有真实增益。

### 案例二：接口名改对了，排序还是错的——`isinstance(scores, list)` 的陷阱

**现象**：修复案例一改用 `predict()` 后，日志显示重排正常执行、耗时正常，但**结果排序和原始顺序完全一样**——「排了，等于没排」。

**根因**：原代码判断打分返回值形态的逻辑写错了：

```python
# 原实现（错误）的逻辑等价于：
if isinstance(scores, list):
    for i, doc in enumerate(documents):
        doc["rerank_score"] = scores[i]
else:
    for doc in documents:
        doc["rerank_score"] = scores   # ← 把整个数组赋给了每一篇文档
```

`CrossEncoder.predict()` 返回的是 **numpy ndarray**，不是 Python list：

- `isinstance(np.array([0.9, 0.1, 0.5]), list)` → **False**；
- 于是走 else 分支，**整条 ndarray 被赋给每一篇文档的 `rerank_score`**；
- 排序时 `key=lambda x: x.get("rerank_score", 0)` 拿到的是三个**数组对象**；numpy 数组之间的 `<` 比较返回数组而非布尔（或直接抛错被吞）——最终 `sort` 的**相对顺序保持原样**（Python 的 sort 是稳定的）。

即使后来「接口名」修对了，这个 bug 也会让重排**仍然等效于没做**——同一个功能的两个独立错误叠在一起，修一个看不出效果，极容易让人误判「重排本来就没用」而把它关掉。

**修复**（`app/rag/rag_service.py:276-279`）：

```python
if hasattr(raw_scores, "__len__"):
    scores = [float(s) for s in raw_scores]
else:
    scores = [float(raw_scores)] * len(documents)
```

- `hasattr(x, "__len__")` 对 ndarray / list / tuple 都为真，比 `isinstance(x, list)` 宽容得多；
- **先统一成 `List[float]`，再逐下标赋值**（`app/rag/rag_service.py:282-283`）——数据结构先归一化再使用，避免「整个容器被当成元素」这类经典错误；
- 裸标量分支（某些版本单对输入返回 `np.float32`）复制 N 份——注释承认这不完全正确，但「不崩」优先。

**教训**：**numpy 不是 list**。数据科学生态的对象（ndarray、tensor）在 `isinstance` 判断下经常出乎意料；「容器 vs 元素」的混淆是批处理代码的高频 bug。修完接口名后**必须验证功能语义**（排序真的变了吗？），而不只是看「有没有报错」。

### 案例三：406 秒——不截断输入的灾难性延迟

**现象**：案例一、二修好后重排终于「真的在工作」了，但系统慢到不可用：用户让 AI 总结一篇 **3.3 万字符**的整篇笔记，**单次检索实测 406 秒**（代码注释记录为「超过 5 分钟」，`app/rag/rag_service.py:33`）。日志还显示另一种形态：同一批 7 对文档，短 query 8 秒；而聊天链路里带引用卡片的整条用户消息（5000+ 字符）要 **107 秒**（`app/rag/rag_service.py:249`）。

**根因分析**（两处输入都没有截断）：

1. **文档侧**：笔记库是**整篇存储**（9.3.3），`search_notes` 返回的 `content` 是整篇 3.3 万字符。CrossEncoder 把它和 query 拼起来后，模型内部按 `max_length` 截断到 8192 token **做整段前向**——3.3 万字符远超 8192 token，相当于每对都在跑模型容量上限的满负荷推理。CPU 上 `bge-reranker-v2-m3` 约 **1.7 秒/对**，一篇文章 3.3 万字符虽然形式上是一对，但按 max_length 满额计算，加上多篇候选叠加，最终累计到 406 秒；
2. **query 侧**：聊天链路里用户消息不是纯问题——前端把**引用卡片正文**拼在消息末尾（第 7 章的主题），一条 5000+ 字符的消息让每一对 query 都超长，7 对 × 每对满负荷 = 107 秒。

**关键认知：CrossEncoder 的耗时取决于「按模型 max_length 处理的有效长度」，而不是「对的数量」。** 短输入 7 对 8 秒；超长输入 7 对 107~406 秒——同样的对数，50 倍差距。

**修复**（`app/rag/rag_service.py:30-35` 的注释 + `:251-257` 的实现）：

```python
# 重排序单文档截断长度（字符）
_RERANK_MAX_DOC_CHARS = 512
...
pairs = [
    (
        (query or "")[:_RERANK_MAX_DOC_CHARS],
        (doc.get("content") or "")[:_RERANK_MAX_DOC_CHARS],
    )
    for doc in documents
]
```

- **两侧各截 512 字符**，效果：7 对约 **6~12 秒**（1024 字符时约 12 秒，512 时约 6 秒——注释里记录了这两组实测）；
- **为什么 512 够用**：重排序只需要**相对相关性**（谁比谁更相关），而文档开头通常包含核心信息（标题、主题句）；query 侧的用户真实问题在消息开头（引用卡片拼在末尾），取开头正好拿到问题本身。这是一个**信息位置假设**（核心信息在前），对「开头即摘要」的文档成立，对「结论在末尾」的文档会损失精度——属于明确记录的取舍；
- 同时保留了 `enable_rerank` 配置开关（`config/agent.yaml:101-103`），延迟敏感场景可整体关闭退回避向量排序。

**顺带修正的第三个认知**：`run_in_executor` 只能防止**阻塞事件循环**（重排期间其他请求不被卡死），**不能减少单次推理时间**。要降延迟必须从输入长度和模型本身下手——这两层优化是正交的，缺一不可。

**量化收益总结**：单次重排序 406s → 6~12s（约 40 倍）；重排在修复后**首次真正生效**。

### 三个案例的共同教训

| 反模式 | 案例 | 正确做法 |
| :--- | :--- | :--- |
| 宽泛 `except` 吞掉致命异常，只打 debug/warning 日志 | 一 | 降级路径要有可观测信号；关键功能降级应上报/告警 |
| 只看「没报错」不验证「语义正确」 | 一、二 | 修复后必须验证行为（排序真的变了吗）；用对照实验量化效果 |
| 凭记忆使用第三方库 API | 一 | 对着已安装的库验证方法名与返回类型 |
| `isinstance(x, list)` 判断容器类型 | 二 | 用 `hasattr(x, "__len__")`；先归一化为统一结构再使用 |
| 对无长度上限的外部输入不做截断 | 三 | 所有进入模型/AI 的输入都要有显式长度上限（`_RERANK_MAX_DOC_CHARS` 就是一个好样板） |
| 用线程池解决「慢」的问题 | 三 | 线程池解决「阻塞」，输入/模型优化解决「慢」——分清两个问题 |

---

## 本章知识点速查表

| 知识点 | 落点 | 一句话解释 | 延伸学习 |
| :--- | :--- | :--- | :--- |
| RAG 要解决的问题 | 9.1 | 幻觉（开卷考试）、上下文窗口（预算受限筛选）、私有知识（外挂知识库） | Lewis et al. 2020 RAG 论文 |
| Embedding 与余弦相似度 | 9.2 / `text_spliter.py:316` | 文本→定长向量；cos 看向量夹角，取值 [-1,1] | 余弦距离 vs 欧氏距离 |
| HNSW / ANN | 9.2 / `vector_store.py:112` | 近似最近邻图索引；`hnsw:space` 建库时定死不支持改 | ChromaDB 索引文档 |
| Bi-Encoder vs Cross-Encoder | 9.2 / 9.5.4 | 双塔可预计算（召回）；交叉编码精度高但每对一次前向（精排） | Sentence-Transformers 文档 |
| HyDE | 9.5.3 | 用 LLM 编的假设答案检索，弥补问句/答案分布差 | HyDE 论文（Gao et al.） |
| 混合检索 BM25 | 9.3.10 | 词袋字面打分（TF 饱和 + 长度归一）；**本项目仅存 docstring 与依赖，未实现** | rank-bm25、jieba 分词 |
| 缓存键设计 | 9.5.3 | 命名空间 + 版本 + 模型名 + 用户 + 内容哈希 | Redis key 命名规范 |
| ChromaDB API | 9.3 | PersistentClient / get_or_create_collection / upsert / query(where) / get / delete / peek / count | ChromaDB 官方文档 |
| LRU + TTL 缓存 | 9.3.6 | OrderedDict + move_to_end + popitem(last=False)；TTL 兜过期 | functools.lru_cache |
| 延迟初始化 | 9.3.1 | 构造只存引用，首次使用才连库；配单例防写锁冲突 | 双重检查锁定 |
| 递归字符分割 | 9.4.4 | 按分隔符优先级递归降级 + 相邻小段合并 + overlap | LangChain TextSplitter 源码 |
| 中文切分坑 | 9.4.4 | 默认分隔符假设英文空格；需补 。！？；，；自定义列表不含 `""` 时无字符级兜底 | jieba / 中文 RAG 实践 |
| `run_in_executor` | 9.4.5 / 9.5.1 | 同步 CPU 任务移出事件循环；专用线程池隔离；**只解阻塞不解慢** | asyncio 官方文档 |
| SSE | 9.7.4 | `data: {json}\n\n`；`text/event-stream`；`X-Accel-Buffering: no` 禁代理缓冲 | MDN Server-sent events |
| 跨存储一致性 | 9.7.3 | 无分布式事务时用提交顺序保证不产生半成品（先向量后 commit DB） | Saga / 最终一致 |
| PyMuPDF | 9.7.2 | `fitz.open(stream=...)` 内存解析 PDF 文本层；扫描件无文本层 | PyMuPDF 文档 |
| 维度漂移 | 9.8.2 | 换 Embedding 模型 = 换坐标系，必须整库重嵌 | 向量库迁移实践 |
| 静默降级反模式 | 实战案例 | 把「功能失效」伪装成「效果一般」，比崩溃危险 | 可观测性 / 降级设计 |
| 生产者-消费者队列 | 9.6 | queue.Queue + 有界背压 + close 优雅关闭；本项目未接线 | 并发编程模式 |

---

## 自测题

<details>
<summary>1. 用一句话讲清 RAG 解决什么问题，并说明本项目「上下文窗口」约束的两个具体数字来自哪里。</summary>
RAG 让模型「开卷考试」：先把与问题相关的私有文档检索出来放进提示词，再让模型基于材料回答——同时缓解幻觉（有据可依）、上下文窗口（只放最相关的）、私有知识（不用微调）。本项目的两个数字：`model_context_size: 32768`（`config/agent.yaml:108`，模型上下文窗口预算）；`_RERANK_MAX_DOC_CHARS = 512`（`app/rag/rag_service.py:35`，重排输入截断）以及默认截断模式下每篇 800 字符（`rag_service.py:355`）——后者决定最终注入提示词的 RAG 上下文大小。
</details>

<details>
<summary>2. 为什么知识库切块存、笔记库整篇存？各自付出的代价是什么？</summary>
笔记库整篇存的核心动机是**更新语义简单**：一条笔记一个 id（`note_{uuid}`），编辑后 upsert 同 id 即完成更新，不需要「先删旧块、再算新块数」的对账；且语义搜索目标是「找到哪篇笔记」。知识库是上传一次、以「定位到具体段落」为目标，所以切块（1024 字符）提高检索粒度。代价：整篇存储导致长笔记的向量语义被稀释（一篇 3 万字混合了 9 个主题，向量只能表示「笼统平均」），且重排/截断环节都要额外处理超长输入（实测 406 秒事故的根源）；切块存储的代价是更新（本项目知识库文档不支持编辑，规避了这个问题）。
</details>

<details>
<summary>3. `search_documents` 的 `score` 是怎么算出来的？取值范围和「越大越好」的语义是谁保证的？</summary>
集合用 cosine 距离（`metadata={"hnsw:space": "cosine"}`），ChromaDB `query` 返回 `distances`，`distance = 1 - cos_sim`；代码返回 `score = 1 - distance = cos_sim`（`vector_store.py:235`），范围 [-1,1]，越大越相似。这个「1 减」的转换让所有上层（RagService、note_service.semantic_search 的降序排序）可以统一按「分数越高越好」处理。注意路由分用的是**距离**（越小越相关，`compute_route_score` 直接返回 distance，`vector_store.py:340`）——两个方向的语义别搞混。
</details>

<details>
<summary>4. 什么是 HyDE？它的 Redis 缓存键为什么设计成 `hyde:v1:{model}:{user_id}:{hash}` 这样的四段式？聊天链路为什么关闭它？</summary>
HyDE 让 LLM 先生成一个「假设性回答」（允许不准确），用它的向量去检索——因为假答案的用词/句式分布比疑问句更接近真实文档，能提升召回。缓存键四段各有防错目的：`v1` 版本号（prompt 模板变更时 bump 失效）、`model` 模型名（换模型后不命中旧缓存）、`user_id`（防跨用户命中，保守隔离）、`query` 的 MD5 前缀（定长、避免原文做 key）。聊天链路 `use_hyde=False`（`chat.py:300`）是因为多一次 LLM 调用（1~3 秒）抬高首字延迟且收益不稳定；`/chat/rag` 显式接口默认开启。
</details>

<details>
<summary>5. 代码 docstring 宣称有 BM25 混合检索，这个说法对不对？如果让你把这个功能补上，你会怎么设计？</summary>
不对。通读 `vector_store.py` 全部 424 行，没有 `rank_bm25` / `BM25Okapi` / `EnsembleRetriever` 的任何代码——BM25 只存在于 docstring、requirements.txt、README 和文档章节里，属于**文档漂移**。补上它的设计要点：① 中文必须分词（jieba），rank-bm25 只会按空格·整词处理；② BM25 需要全量语料建索引，得解决与 ChromaDB 的数据一致性（写入/删除时同步维护语料，或每次查询时用候选集建临时索引）；③ 融合方式：两路召回后分数归一化再加权（向量/BM25 权重可固定或按查询特征动态调，后者即 docstring 里说的「动态权重调整」）；④ 评估：BM25 对专有名词、编号、代码符号的字面匹配是向量盲区，可以准备一组「精确词查询」做 A/B 验证增益。
</details>

<details>
<summary>6. `knowledge_router.py` 的上传为什么要「先写向量、后 commit DB」？反过来会造成什么后果？</summary>
MySQL 和 ChromaDB 之间没有分布式事务，两个存储的写入顺序决定了故障时的不一致形态。当前实现：flush 拿自增 id（不 commit）→ 写向量 → 成功才 commit；向量失败就回滚 DB（session 自动回滚）并删除已落盘文件（`knowledge_router.py:222-266`，注释标注审查 P0-8）。反过来（先 commit 再写向量）的后果：向量写入失败时 DB 里留下「幽灵文档」——列表里看得见、检索永远找不到，用户重传还被 MD5 去重拦住（去重查的是 DB），彻底无解。附带设计：flush 才能拿到 id 用于向量 id `{doc_id}_{i}`，所以顺序上 flush 无法省略。
</details>

<details>
<summary>7. 案例三中「7 对文档 8 秒」为什么能变成「7 对文档 107 秒」？线程池优化解决了其中哪一个问题？</summary>
CrossEncoder 的耗时由输入长度主导：模型会把过长的输入按 max_length（8192 token）截断后仍然**做整段前向**，所以一对超长输入 ≈ 一次满负荷推理（CPU 上约 1.7 秒/对的量级 × 满额）。7 对短输入 8 秒；query 侧换成 5000+ 字符的整条用户消息（含引用卡片）后每对都满负荷，7 对 107 秒；文档侧整篇 3.3 万字符时单次检索 406 秒。线程池（`_rerank_pool` + `run_in_executor`）解决的是**阻塞事件循环**——保证重排期间其他请求不被卡死；它完全不减少单次推理耗时。降延迟必须靠输入截断（512 字符，两侧）和模型/硬件层面的优化。
</details>

<details>
<summary>8. 「静默降级」为什么被本章称为反模式？结合案例一给出至少三条防御措施。</summary>
静默降级 = 功能失效时被宽泛 except 吞掉、悄悄退回低质量路径，对外表现为「能用但效果一般」。它比崩溃危险：崩溃触发告警被立即修复；静默降级没有可观测信号，可能潜伏数月，还会污染所有基于该系统效果的上层判断（比如「RAG 没什么用」的结论其实是重排从未执行）。案例一的防御措施：① 降级路径必须留下**显著可观测信号**（warning + 结构化字段如 degraded 标记，而非 debug 日志）；② 修复后**验证行为语义**（日志确认重排真的执行了、耗时多少），而不是「没报错就算好」；③ 对效果类功能做**对照实验/离线评测**，量化它带来的增益，缺了它也能立刻发现；④ 第三方库 API 对着实际安装的版本验证（`compute_score` 是 FlagEmbedding 的，`CrossEncoder` 只有 `predict`）。
</details>

---

*本章完。上传后文档在 Agent 侧的检索触发与路由阈值见第 7 章；RAG 结果如何注入提示词、经 SSE 带回前端见第 13 章；向量库所处的基础设施全貌见第 1 章。*

---

➡️ 上一章：**[第 8 章 工具系统与 MCP](08-工具系统与MCP.md)** ｜ 下一章：**[第 10 章 前端工程](10-前端工程.md)**
