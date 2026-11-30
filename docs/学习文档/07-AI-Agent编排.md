# 第 7 章 AI Agent 编排

> **本章导读**
> - 这是全书最核心的一章：搞清楚一次对话请求进来后，系统如何**决策走哪条推理路径**、如何**执行**、如何把执行过程**流式**推给前端。
> - 回答 9 个问题：路由决策链、LangGraph 用法、ReAct 工具循环、Plan-and-Execute 三阶段、查询分类器、SSE 事件流、Reflection 反思、多模态附件、中间件审计。
> - 覆盖 `app/ai_service/` 下 10 个文件 + 5 个 Prompt 模板 + `config/agent.yaml`，全部结论来自真实代码与注释，行号可直接跳转核对。
> - 两个"实战调试案例"（结果截断 bug、引用卡片污染分类器）是本章的精华——它们串起了"分类 → 路由 → 执行 → 综合"整条链路上真实踩过的坑。
> - 工具如何定义与注册（`@tool`、`tool_registry.py`、`mcp_manager.py`）属于第 8 章；RAG 检索管线属于第 9 章，本章只讲编排，遇到时一笔带过。

---

## 7.0 一张图讲清一次对话的决策流

先看全局。下面这张图画的是：从 HTTP 请求到 SSE 事件流结束，一次对话请求经过的全部关键决策点。

```mermaid
flowchart TD
    A["POST /api/chat/query<br/>app/routers/chat.py:120"] --> B["模型选择<br/>附件→vision / 深度思考→thinking / 默认→main"]
    B --> C["RAG 检索 + 记忆压缩（asyncio 并行）"]
    C --> D["组装 system_prompt<br/>main_prompt + RAG 上下文 + 引用笔记"]
    D --> E["构建 ChatRouteContext<br/>→ stream_chat_graph(ctx)"]
    E --> F["classify 节点<br/>chat_graph.py:37"]
    F --> G{"user_message 为空？<br/>（仅附件消息）"}
    G -- 是 --> H["complexity=simple<br/>source=attachment"]
    G -- 否 --> I["QueryClassifier.classify()<br/>query_classifier.py:66"]
    I --> J["extract_user_intent 剥离引用卡片"]
    J --> K["L1 规则 _rule_classify()"]
    K -- "simple / complex" --> L["ClassificationResult"]
    K -- uncertain --> M["L2 LLM 精判 _llm_classify()"]
    M -- "异常 / JSON 解析失败" --> N["降级 simple<br/>confidence=0.5"]
    M -- 成功 --> L
    H --> O{"route_after_classify<br/>decide_route()"}
    L --> O
    N --> O
    O -- "complex 且 plan_model 可用" --> P["plan 节点 → plan_events()"]
    O -- 否则 --> Q["react 节点 → react_events()"]
    P --> R["Plan → Execute → Synthesize<br/>→ Reflect"]
    R -- "Plan 生成失败 plan_fallback" --> Q
    P --> S[["asyncio.Queue 事件总线"]]
    Q --> S
    S --> T["chat.py 循环取事件<br/>→ SSE: data: {json}"]
```

把这张图读成 6 步：

1. **入口准备**（`app/routers/chat.py`）：选模型（视觉 / 思考 / 主模型三选一）、并行跑 RAG 检索与记忆压缩、组装 system_prompt、构建 `ChatRouteContext`。
2. **分类**（`query_classifier.py`，在图内 `classify` 节点被调用）：先剥掉前端拼接的引用笔记卡片，再做 L1 规则预判；规则拿不准时交给 L2 轻量 LLM 精判。
3. **路由**（`chat_route.py:54` 的纯函数 `decide_route`）：`complex` 且 Plan 模型可用 → Plan-Execute；否则 → ReAct。
4. **执行**（`react_events` / `plan_events`）：ReAct 走"主模型 + 工具"的边想边做循环；Plan-Execute 走"规划 → 分批执行 → 综合（→ 反思）"。
5. **事件总线**：两条路径都把事件字典 `put` 进 `asyncio.Queue`，`stream_chat_graph` 从队列里取出来 `yield`，路由层（`chat.py`）逐条格式化成 SSE。
6. **收尾**：正常结束发 `done`（带 RAG 来源）、异步保存回复、异步生成会话标题；出错则发 `error` 并且**不发 done、不保存回复**（`chat.py:629-631`）。

### 本章涉及的 10 个文件（速查名片）

| 文件 | 一句话角色 | 主入口 |
| :--- | :--- | :--- |
| `app/ai_service/chat_route.py` | 路由决策纯函数 + 两条路径的事件流生成器 | `decide_route` / `react_events` / `plan_events` |
| `app/ai_service/chat_graph.py` | LangGraph 顶层编排图（classify → react\|plan → END） | `stream_chat_graph` |
| `app/ai_service/agent.py` | Agent 工厂：每次调用新建一个 ReAct Agent | `AgentFactory.create_agent` |
| `app/ai_service/agent_runner.py` | ReAct 运行器：工具路由 + 输入构造 + 流式执行 | `execute_agent` |
| `app/ai_service/stream.py` | `astream_events` → 事件字典流（token 级 + 工具 + 循环检测） | `run_agent_stream` |
| `app/ai_service/query_classifier.py` | L1 规则 + L2 LLM 的查询复杂度分类器 | `QueryClassifier.classify` |
| `app/ai_service/plan_execute_agent.py` | Plan-and-Execute 三阶段执行引擎（本章重点，1037 行） | `execute_plan_agent` |
| `app/ai_service/reflection.py` | Reflection：批判解析 + 修正指令（fail-safe） | `critique_answer` / `build_repair_note` |
| `app/ai_service/multimodal_processor.py` | 图片压缩 / 视频抽帧 → OpenAI 兼容 content blocks | `build_attachment_blocks_async` |
| `app/ai_service/agent_middleware.py` | Agent/工具生命周期钩子 + 工具调用审计落库 | `default_middleware` |

配置文件是 `config/agent.yaml`（agent / plan_execute / reflection / classifier / tool_groups / tool_routing 六个段），Prompt 模板放在仓库根部 `prompts/` 目录，由 `app/utils/prompt_loader.py` 通过 `config/prompt.yaml` 的映射加载并缓存。

---

## 7.1 请求入口与决策链

### 7.1.1 请求是怎么进来的：`app/routers/chat.py` 速览

对话入口是 `POST /api/chat/query`（`app/routers/chat.py:120`，带限流）。在真正进入 Agent 编排之前，这个路由做了四件准备工作：

**（1）模型选择**（`app/routers/chat.py:207-228`）。系统初始化时有多个模型实例，按场景三选一：

```python
# app/routers/chat.py:215-228（节选）
chat_model = init_manager.chat_model
if attachments:
    vision_model = getattr(init_manager, "vision_model", None)
    if vision_model:
        agent_model = vision_model
        ...
    else:
        agent_model = chat_model
        logger.warning(f"视觉模型不可用，附件理解降级主模型: user={user_id[:8]}")
elif data.enable_thinking and getattr(init_manager, "chat_model_thinking", None):
    agent_model = init_manager.chat_model_thinking
else:
    agent_model = chat_model
```

在干什么：把"执行 Agent 链路的模型"（`agent_model`）选出来——有附件用视觉模型，开了深度思考用思考模型，否则用主模型。注意 `chat_model`（会话标题 / RAG / 记忆摘要用）始终是主模型，不受附件影响。

为什么这么写：`app/routers/chat.py:213-214` 的注释解释了附件与思考的互斥——"深度思考对附件场景自动失效（视觉模型不支持思考，且 qwen3.8-max thinking + 多模态实测首 token 延迟 >60s 必超时）"。这是实测出来的硬约束，详见 7.7.5。

换个写法会怎样：如果在 Agent 内部再选模型，就得把 init_manager 传进 ai_service 层，编排层与初始化耦合；路由层选好再注入 `ChatRouteContext`，编排层只依赖一个 `chat_model` 接口，便于测试（测试里用假模型即可）。

**（2）RAG 检索 + 记忆压缩并行**（`app/routers/chat.py:247` 起）。两者无数据依赖，用 `asyncio` 并行；检索结果拼进 `system_prompt` 的 `<reference>` 块（`chat.py:509-515`），引用笔记 ID 与 PPT 模板选择也追加进 system_prompt。RAG 管线的细节见第 9 章。

**（3）组装 `ChatRouteContext`**（`app/routers/chat.py:575-595`），把执行所需的一切（模型、用户、消息、system_prompt、压缩历史、各种 service、附件、超时预算）打包成一个 dataclass，交给 `stream_chat_graph(ctx)`。

**（4）消费事件流**（`app/routers/chat.py:601-627`）：

```python
# app/routers/chat.py:601-627（节选）
async for event in stream_chat_graph(ctx):
    if event.get("type") == "response":
        accumulated += event.get("content", "")
    elif event.get("type") == "error":
        errored = True
    ...
    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
```

每个事件字典被原样序列化成一行 SSE（`data: {json}\n\n`）。这就是"编排层只产出事件字典、路由层负责 SSE 格式化"的分工——`chat_route.py` 头部注释（`app/ai_service/chat_route.py:9`）明确写着"SSE 格式化仍由路由层（chat.py）完成，事件类型与顺序契约零变化"。

### 7.1.2 `chat_route.py`：路由决策与事件流的"纯逻辑"层

**一句话角色**：把原来挤在 `chat.py generate_stream` 闭包里的路由决策与事件转发抽出来，成为独立、可测试的模块——决策是纯函数，执行是 async generator。

**导出与调用方**：导出 `ChatRouteContext`（执行上下文）、`decide_route`（纯函数）、`react_events` / `plan_events`（事件流）、`collect_events`（测试辅助）。调用方：
- `app/ai_service/chat_graph.py` 的三个节点（`classify_node` 之外的 `react_node` / `plan_node`）；
- `app/routers/chat.py` 只经过 `stream_chat_graph` 间接使用，不直接 import 事件流。

**（1）路由决策：`decide_route`**（`app/ai_service/chat_route.py:54-67`）

```python
def decide_route(complexity: str, plan_model_available: bool) -> str:
    if complexity == "complex" and plan_model_available:
        return "plan_execute"
    return "react"
```

在干什么：只有"分类为 complex"且"Plan 模型可用"两个条件同时成立才走 Plan-Execute，其余一律 ReAct。

为什么这么写：做成纯函数（无副作用、无 IO）意味着可以脱离事件循环单测；`plan_model_available` 独立成参数，模型初始化失败时自动退化为 ReAct，不需要在分类器里感知模型可用性。

换个写法会怎样：如果把这段逻辑写进 `classify_node`，测试要起一个假 LLM；写成纯函数后 `assert decide_route("complex", False) == "react"` 一行测完。

**（2）执行上下文：`ChatRouteContext`**（`app/ai_service/chat_route.py:33-51`）

```python
@dataclass
class ChatRouteContext:
    """一次对话请求的执行上下文（原 generate_stream 闭包状态的显式化）"""
    agent_model: Any                      # 执行链路模型（按模态/思考开关路由后的实例）
    user_id: str
    user_message: str
    system_prompt: str                    # 含 RAG 上下文与引用笔记
    compressed_messages: list             # Token 预算压缩后的历史消息
    db_session_factory: Any               # 数据库会话工厂（供工具使用）
    plan_model: Any = None                # Plan 模型（route=plan_execute 时使用）
    classifier_model: Any = None          # 分类器 L2 模型（classify 节点使用）
    ...
    react_timeout: int = 60               # ReAct 路径超时（上游传 LLM_STREAM_TIMEOUT）
    plan_timeout: int = 120               # Plan 路径超时（上游传 LLM_STREAM_TIMEOUT * 2）
```

在干什么：原本这些状态散落在 `generate_stream` 的闭包里（闭包变量隐式共享）；显式化为 dataclass 后，图的节点函数只接收一个 `ctx`，签名统一。

为什么这么写：注释直说"原 generate_stream 闭包状态的显式化"。闭包状态的缺点是：没法传给图节点（LangGraph 节点是独立函数）、没法在测试里构造、没法序列化到 state。

注意两个超时字段的真实取值：`chat.py:593-594` 传入 `react_timeout = LLM_STREAM_TIMEOUT（默认 60）`（深度思考模式下 ×2），`plan_timeout = LLM_STREAM_TIMEOUT * 2 = 120`。但 7.4.6 会讲到一个细节——Plan 路径真正生效的总超时是 `agent.yaml` 里的 `total_timeout: 300`，`plan_timeout=120` 只是兜底默认值。

**（3）ReAct 事件流：`react_events`**（`app/ai_service/chat_route.py:70-213`）。这是 ReAct 路径的完整执行器，包含两层 Reflection：

- **L2 失败修复轮**（`chat_route.py:86-164`）：先读配置（`l2_repair.enable`、`no_retry_tools`、`max_repair_attempts` 硬顶 1）；然后 `for attempt in range(max_repairs + 1)` 循环调 `execute_agent`。循环里跟踪"最后失败的工具"（`tool_end` 且 `error` 为真时记录 `failed_tool`），**拦截 error 事件不立即透传**（`chat_route.py:123-125`），先决定要不要重试：

```python
# app/ai_service/chat_route.py:148-158（节选）
# 失败 → L2 判定：关闭 / no_retry_tools / 轮次耗尽 → 透传 error 终止
if not l2_enable or failed_tool in no_retry_tools or attempt >= max_repairs:
    ...
    yield error_event
    return
```

透传前还要判断 `no_retry_tools`（默认 `["send_email"]`）——有副作用的工具失败了不自动重试，避免重复发邮件（`chat_route.py:149-151`）。可以重试时，转 `reflection` 事件的 `repairing` 状态、用 `build_repair_note` 生成修复指令追加到 `user_message`、丢弃失败尝试的部分输出（`full_response = ""`，`chat_route.py:164`）再跑一轮。

- **L1 结果自检**（`chat_route.py:166-213`）：整条流结束后，如果配置开 `react_l1_enable` 且 `ctx.plan_model` 可用、且草稿长度 ≥ `min_answer_chars`（默认 500），发 `reflection: checking` 事件，用 `critique_answer` 让轻量模型评审已流出的回答；不合格则 `reflection: refining`，用**纯文本流式**的方式把修正版作为第二段 `response` 续接（`chat_route.py:197-205`，禁工具——注释"Part B 决策 3"）。

为什么"修正版以第二段 response 续接"？因为 ReAct 是边生成边流出的，草稿已经打进前端了，无法撤回；只能追加一段"修正版"。而 Plan 路径是先缓冲再流出（见 7.5.3），所以它的修正可以替换草稿。这个差异后面会反复用到。

**（4）Plan 事件流：`plan_events`**（`app/ai_service/chat_route.py:216-270`）。它很薄，核心是一个转发白名单 + fallback 处理：

```python
# app/ai_service/chat_route.py:236-241
forwarded = {
    "plan_start", "plan_step", "plan_step_start", "plan_step_end",
    "plan_synthesize", "plan_complete", "tool_start", "tool_end",
    "tool_file",   # ★ 新增：PPT 生成事件（§6.3 第 2 段）
    "reflection",  # ★ 新增：L1 综合后自检状态事件（AI对话Reflection反思机制设计方案.md）
}
```

然后对 `execute_plan_agent` 的每个事件：命中 `plan_fallback` 就转发该事件并**内联重跑 ReAct**（`chat_route.py:259-265`），其余按 `response / error / 白名单` 转发，`error` 后立即 `return`。

注意两点事实：
- `thinking` 不在白名单里——Plan 路径步骤内部的推理内容事件会被过滤掉（ReAct 路径则在 `chat_route.py:133-134` 转发 `thinking`）。两条路径对前端的可见性并不对称。
- `stream_done` 永远不转发（`chat_route.py:137` 注释"其余事件不转发（与现状一致）"），它只是 `stream.py` 内部用来传递完整文本的记账事件。

**（5）`collect_events`**（`chat_route.py:273-286`）：把事件流收集成 `(事件列表, 累积文本)` 的辅助函数，docstring 写明"供测试/诊断使用"。全仓 grep 当前没有生产调用点，是给测试留的工具。

**设计动机与替代方案**：为什么拆出这一层？`chat_route.py:1-16` 的模块 docstring 交代了背景——这是"P2-1 编排层改造·第一步"，把 `chat.py generate_stream` 的路由决策与事件转发抽取为独立结构；"第二步将把本层迁移为 LangGraph StateGraph（事件总线 + 条件边），本模块的决策与事件流语义将原样保留"。也就是说：先用 async generator 建立清晰的事件契约，再把它装进图（就是现在的 `chat_graph.py`），两条路径的语义在迁移前后零变化，前端完全无感——这是"大重构拆两步、契约先行"的标准做法。

替代方案：直接在 LangGraph 节点里 `yield` SSE——不行，LangGraph 节点是普通 async 函数，不是生成器，没法直接往外 yield；要么用 LangGraph 自己的 stream 机制自定义事件（侵入性大），要么像本项目这样用 `asyncio.Queue` 做旁路总线（见 7.1.3）。

**知识点**：`dataclass`（`field(default_factory=list)` 规避可变默认值陷阱）、async generator（`AsyncGenerator[dict, None]`）、纯函数化便于单测、事件契约（event contract）的思想。

### 7.1.3 `chat_graph.py`：把它装进 LangGraph StateGraph

**一句话角色**：顶层编排图——三个节点（分类 / ReAct / Plan）+ 一条条件边，把 7.1.2 的纯逻辑接成真正的 LangGraph。

**导出与调用方**：导出 `ChatState`、`build_chat_graph`、`stream_chat_graph`（以及三个节点函数）。唯一调用方是 `app/routers/chat.py:601`。

**（1）状态设计：`ChatState`**（`app/ai_service/chat_graph.py:29-34`）

```python
class ChatState(TypedDict):
    """对话图状态"""
    ctx: ChatRouteContext      # 执行上下文（含事件总线队列）
    classification: dict       # classify_node 产出
    route: str                 # 条件边决策结果（react / plan_execute）
    event_queue: Any           # asyncio.Queue：节点 → 调用方的事件总线
```

在干什么：用 `TypedDict` 描述图的共享状态。四个字段：请求上下文、分类结果、路由结果、事件队列。

为什么用 `TypedDict` 而不是 Pydantic 模型？LangGraph 的 state 本质是一个 dict，节点返回**部分更新**（partial update），框架把它们合并进去。`TypedDict` 是零运行时开销的类型标注，正好贴合"dict + 类型提示"的使用方式；Pydantic 适合入口校验（如 `chat.py` 的请求体），不适合在每个节点进出时做校验/转换。

一个准确的小观察：`route` 字段声明了但**从未被写入**——`route_after_classify` 的返回值只用于选择条件边的目标，不会更新 state。`state["route"]` 永远是初始值 `""`。它更像一份"给读者看的文档"。（⚠️ 这是读码时的静态观察，不是运行时验证过的缺陷。）

另外注意 `event_queue: Any`——`asyncio.Queue` 不能很好地放进需要类型化的 state schema，就标成 Any 了。state 里放的是**队列的引用**（句柄），事件本身不经过 state 合并——这正是"事件bus 旁路"的关键设计。

**（2）分类节点：`classify_node`**（`app/ai_service/chat_graph.py:37-64`）

```python
async def classify_node(state: ChatState) -> dict:
    ctx = state["ctx"]
    set_trace_stage("classify")  # 模型 trace 阶段标记（P0）
    if ctx.user_message.strip():
        from app.ai_service.query_classifier import QueryClassifier
        classifier = QueryClassifier(llm_model=ctx.classifier_model)
        classification = await classifier.classify(ctx.user_message)
        result = {...}
    else:
        # 仅附件消息：无文本可分类，直接走 ReAct 多模态路径
        result = {"complexity": "simple", "source": "attachment",
                  "reason": "仅附件消息，无文本可分类"}
```

在干什么：有文本就构造分类器分类；没文本（只发了附件）走短路——直接给一个 `simple/attachment` 结果。

为什么这么写：仅附件消息没有可分类的文本，硬分类无意义；而且附件场景本来就绑定视觉模型走 ReAct 多模态（见 7.7），短路既省一次无意义调用，又保证行为确定。

`set_trace_stage("classify")` 是模型调用 trace 系统的阶段标记（`app/core/model_trace.py:53`），用于成本账单/调试时区分"这条模型调用属于哪个阶段"。

**（3）条件边：`route_after_classify`**（`chat_graph.py:67-76`）

```python
def route_after_classify(state: ChatState) -> str:
    """条件边：按分类结果与 Plan 模型可用性选择执行路径（复用纯函数 decide_route）"""
    classification = state["classification"]
    plan_available = state["ctx"].plan_model is not None
    route = decide_route(classification.get("complexity"), plan_available)
    ...
    return route
```

在干什么：条件边函数，从 state 里读分类结果与 Plan 模型可用性，委托给 `chat_route.decide_route`，返回目标节点的 key。

为什么把判断委托出去？决策逻辑只写一份（纯函数），图和测试共用；未来改路由规则只改 `decide_route`。

**（4）执行节点：`react_node` / `plan_node`**（`chat_graph.py:79-96`）。

```python
async def react_node(state: ChatState) -> dict:
    ctx = state["ctx"]
    set_trace_stage("agent")  # 模型 trace 阶段标记（P0）
    queue = state["event_queue"]
    async for event in react_events(ctx, timeout=ctx.react_timeout):
        await queue.put(event)
    return {}
```

在干什么：把 `react_events` 产出的事件逐条塞进队列。`plan_node` 是它的孪生，只是换成 `plan_events(ctx, timeout=ctx.plan_timeout)` 并标记 `plan_execute` 阶段。两个节点都返回空 dict（不改 state）。

为什么这么写：这是"async generator → 事件总线"的桥。节点函数不能 yield，就把事件 `put` 进共享队列；调用方从队列另一头取。

换个写法会怎样：也可以让节点把每个事件 append 进 state 的 list，最后一次性返回——但那就失去了流式（所有事件要等图跑完），前端打字机效果会变成"憋一大坨"。队列是唯一能同时满足"图内执行"和"实时流出"的结构。

**（5）图构建：`build_chat_graph`**（`chat_graph.py:104-124`）

```python
graph = StateGraph(ChatState)
graph.add_node("classify", classify_node)
graph.add_node("react", react_node)
graph.add_node("plan", plan_node)
graph.add_edge(START, "classify")
graph.add_conditional_edges(
    "classify",
    route_after_classify,
    {"react": "react", "plan_execute": "plan"},
)
graph.add_edge("react", END)
graph.add_edge("plan", END)
_compiled_graph = graph.compile()
```

在干什么：建图 → 加三个节点 → `START → classify` 固定边 → `classify` 后接条件边（返回值 `"react"` / `"plan_execute"` 分别映射到 `"react"` / `"plan"` 节点）→ 两个执行节点都连 `END`。`_compiled_graph` 是模块级单例，幂等（`chat_graph.py:106-108` 已编译直接返回），整个进程只编译一次。

为什么条件边的映射是 `{"react": "react", "plan_execute": "plan"}` 这种"左 key 右目标"？LangGraph `add_conditional_edges(source, path_fn, path_map)` 里 `path_fn` 返回字符串，`path_map` 把返回值翻译成节点名——这样 `decide_route` 的返回值语义（策略名）和节点名（react/plan）解耦，改节点名不影响决策函数。

为什么编译一次就缓存？LangGraph 的编译产物（Pregel 图）构建有成本；图结构是静态的（节点函数是模块级函数），编译一次复用即可。注意：**state 是每次 `ainvoke` 传入的**，单个编译产物可服务并发请求（ctx 在 state 里，不在图里），所以单例是安全的。

**（6）流式桥：`stream_chat_graph`**（`chat_graph.py:127-182`）

```python
queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
state: ChatState = {"ctx": ctx, "classification": {}, "route": "", "event_queue": queue}

async def _run():
    try:
        await graph.ainvoke(state)
    except Exception as e:
        logger.error(...)
        await queue.put({"type": "error", "content": "生成失败，请稍后重试"})
    finally:
        await queue.put(None)   # 结束哨兵：图完成后解除 drain 阻塞

task = spawn_background_task(_run(), name="chat_graph_run")
while True:
    event = await queue.get()
    if event is None:
        break
    yield event
    if event.get("type") == "error":
        break  # 与现状一致：error 后停止产出
```

在干什么：`graph.ainvoke(state)` 在后台任务里跑（图本身不是流式的——它 await 到全部完成）；主协程循环从队列取事件往外 yield。队列 `maxsize=1000` 提供背压；`None` 是结束哨兵；收到 `error` 事件就停止消费并 cancel 后台任务（`chat_graph.py:175-182` 的 finally）。

为什么用"后台任务 + 队列"而不是直接 `await graph.ainvoke`？因为事件必须在图执行过程中实时流出——如果直接 await 图完成，队列里的事件就全部堆到最后了，SSE 失去意义。后台任务让"图的执行"和"事件的转发"并发进行。

为什么 error 后要 cancel？上游契约是"error 事件后终止"（error 后不发 done、不保存回复）。图内可能还有后续节点在跑（比如 Plan 的 synthesize 尚未结束），cancel 防止漏水。

图内异常统一转成 `{"type": "error", "content": "生成失败，请稍后重试"}`——对外文案统一，细节只进日志（注释"审查 M15"）。

`spawn_background_task`（`app/core/task_runner.py`）是项目的受控后台任务入口：持有引用防 GC、并发上限 50、done 回调统一记录异常——替代裸 `asyncio.create_task`（注释"审查 M9"）。

**（7）LangGraph 基础概念对照（结合本项目）**

| LangGraph 概念 | 本项目用法 | 说明 |
| :--- | :--- | :--- |
| `StateGraph(State)` | `StateGraph(ChatState)`，state 为 TypedDict | 图的行为由"共享状态 + 节点更新"驱动 |
| 节点（node） | `classify_node` / `react_node` / `plan_node` | async 函数，`state -> dict`（部分更新） |
| `START` / `END` | `add_edge(START, "classify")`、`add_edge("react", END)` | 图的入口/出口虚拟节点 |
| 条件边 | `add_conditional_edges("classify", route_after_classify, {...})` | 用函数返回值动态选分支 |
| `compile()` | `graph.compile()` 模块级缓存 | 产出可执行图；无 checkpointer |
| `ainvoke` | `await graph.ainvoke(state)` | 异步执行整张图 |
| `recursion_limit` | ReAct 内层图用（`agent_runner.py:149-152`），顶层图没设 | 防单图无限循环的执行步数上限 |
| checkpointer | **本项目未使用** | 全仓 grep 无 `checkpointer` / `thread_id` 命中；state 生命周期 = 单次请求，多轮记忆由 DB + 记忆压缩负责 |

关于 checkpointer 多说一句：它能把每一轮的 state 持久化（配 `thread_id`），实现"断点续跑 / 跨请求记忆"。本项目不用它，原因可以从架构推断：多轮对话的上下文由 `compressed_messages`（DB 历史 + 记忆压缩）显式管理，图本身是"无状态的一次性编排"；不过也因此，图执行中途失败无法从中途恢复，只能整体降级——这是当前架构的取舍。

**知识点**：LangGraph `StateGraph`、`TypedDict` 状态、`add_node` / `add_edge` / `add_conditional_edges` / `compile`、`START`/`END`、`ainvoke`、`recursion_limit`、checkpointer 概念、部分更新（partial update）语义。

### 7.1.4 `agent.py` 与 `agent_runner.py`：Agent 工厂与运行器

#### `agent.py`（54 行）

**一句话角色**：Agent 工厂，把 LangChain 的 `create_agent` 包一层，每次调用新建实例。

**导出与调用方**：导出 `AgentFactory`。唯一调用方是 `agent_runner.execute_agent`（`app/ai_service/agent_runner.py:130-135`）。

```python
# app/ai_service/agent.py:43-53（节选）
from langchain.agents import create_agent

# 构建 Agent（langchain 1.3+ API）
agent = create_agent(
    model=chat_model,
    tools=tools or [],
    system_prompt=system_prompt or "你是一个智能笔记助手，帮助用户管理知识、检索信息和回答问题。",
)

logger.debug(f"Agent 创建完成: tools={len(tools)}, max_iter={max_iterations}")
return agent, max_iterations
```

在干什么：包一层 LangChain 1.3+ 的 `create_agent`（这是 LangChain 新版的"标准 Agent 构造函数"，内部会构建一张"模型节点 + 工具节点"循环图），返回 `(agent, max_iterations)` 元组。注意 `max_iterations` 参数**并没有传给 `create_agent`**（`create_agent` 调用里没有它），而是原样返回给调用方——由调用方换算成 `recursion_limit`（见下）。

为什么这么写：模块 docstring 写明"每次调用创建全新实例，避免全局状态污染"——Agent 上绑定了"当前用户的服务实例（note_service 等）"和"本轮的工具集"，如果做成全局单例，多用户并发时会串注入、串工具。工厂模式把"创建"集中一处，将来换 Agent 实现（比如换 `create_react_agent`）只改这里。

换个写法会怎样：全局一个 agent + 每次 `bind_tools`——LangChain 的 bind 语义与图编译的绑定时机容易搞混，且服务注入（note_service 这类带用户上下文的实例）没法安全共享；每请求新建是最简单正确的做法，代价只是几十毫秒的对象构建。

**知识点**：工厂模式、LangChain 1.3+ `create_agent`（`langchain.agents`）、"每次新建防全局状态污染"。

#### `agent_runner.py`（161 行）

**一句话角色**：ReAct 路径的运行器——工具路由 → 建工具集 → 建 Agent → 构造输入 → 流式执行，把整条链路封成一个 async generator。同时被 Plan-Execute 的单步执行复用。

**导出与调用方**：导出 `resolve_tool_groups`、`execute_agent`。调用方：
- `chat_route.react_events`（`app/ai_service/chat_route.py:102`）；
- `plan_execute_agent._execute_step`（`app/ai_service/plan_execute_agent.py:357`，带 `override_groups`）。

**（1）工具路由：`resolve_tool_groups`**（`agent_runner.py:24-67`）。逻辑是"默认组打底 + 关键词追加"：从 `agent.yaml` 的 `tool_routing` 读 `default_groups`（当前配置为全量加载：base / note_read / note_write / review / email / mcp），再遍历 `keyword_rules`，命中关键词就追加对应工具组（ppt / translate / compute / tts 这类重工具不进默认组，按关键词触发）。`agent_runner.py:64-66` 的注释解释：既然默认全量加载（含 note_write/review），就不需要"关键词未命中导致工具缺失"的兜底逻辑，LLM 自己决定用哪个工具，关键词规则只是加速补充。

设计动机：工具 schema 越少，模型幻觉率越低（`config/agent.yaml:152-153` 的注释，PPT 组不加入默认组的理由："qwen3-max 的工具 schema 越少幻觉率越低"）。全量默认 + 重工具按需，是"能力足够 vs 幻觉控制"的折中。

**（2）`execute_agent`**（`agent_runner.py:70-160`）五步：

```python
# 1. 工具路由：优先使用 override_groups（Plan-Execute 步骤直指定），否则关键词匹配
if override_groups is not None:
    tool_groups = override_groups
    ...
else:
    tool_groups = resolve_tool_groups(user_message)

# 2. 创建工具集（注入笔记服务、回顾服务、邮件服务、PPT 服务 + 按需加载）
tools = create_agent_tools(user_id=..., note_service=..., ..., groups=tool_groups)

# 3. 创建 Agent
agent, max_iter = AgentFactory.create_agent(chat_model=chat_model, tools=tools,
                                            system_prompt=system_prompt,
                                            max_iterations=agent_config.get("max_iterations", 5))

# 4. 构造 Agent 输入（messages 格式，支持多模态 content blocks）
messages = list(compressed_messages or [])
if attachment_content:
    content = [{"type": "text", "text": user_message}]
    content.extend(attachment_content)
    messages.append(HumanMessage(content=content))
else:
    messages.append(HumanMessage(content=user_message))

# 5. 流式输出（内含中间件钩子 + 超时保护 + 循环检测）
recursion_limit = max_iter * 3
max_consecutive_tool_calls = agent_config.get("max_consecutive_tool_calls", 6)
async for event in run_agent_stream(agent=agent, agent_input={"messages": messages},
                                    config={"recursion_limit": recursion_limit},
                                    timeout=timeout,
                                    max_consecutive_tool_calls=max_consecutive_tool_calls):
    yield event
```

`recursion_limit` 的换算注释（`agent_runner.py:149-151`）值得抄下来：

```python
# recursion_limit 计算每个节点执行（LLM调用 + 工具执行），而非循环次数
# 每次迭代约 2-3 步，乘以 3 留出安全余量
recursion_limit = max_iter * 3
```

在干什么：`max_iterations`（配置 10）是"业务语义的循环次数"；LangGraph 的 `recursion_limit` 单位是"节点执行次数"，一次"模型 → 工具 → 模型"的迭代大约 2-3 个节点步，所以 ×3 换算成 30。

注意第 4 步的多模态输入：`compressed_messages`（历史）在前，当前消息在后；有附件时当前消息构造成 `[{"type":"text",...}, {"type":"image_url",...}, ...]` 的 OpenAI 兼容格式。历史消息的多模态回放由 `chat.py` 侧处理（预算内保留图片）。

**三者分工总结**（面试常问）：

| 文件 | 职责层次 | 管什么 |
| :--- | :--- | :--- |
| `chat_graph.py` | 顶层编排 | 用**哪种策略**（分类 + 条件边） |
| `agent.py` | 实例工厂 | **怎么造**一个 ReAct Agent |
| `agent_runner.py` | 运行器 | **怎么跑**一个 ReAct Agent（工具路由 / 输入 / 流式 / 超时）并产出事件 |

为什么 ReAct 的"循环"不在这两个文件里？因为循环是 LangChain `create_agent` 内部图（模型节点 ↔ 工具节点）实现的，本项目通过 `astream_events` **观测**它，而不是自己写 `while` 循环。这也是为什么防死循环要靠 `recursion_limit` + 事件层循环检测（见 7.3.6）——如果手写循环，可以直接 `break`，但用框架图的代价就是"刹车"要挂在框架的机制上。

---

## 7.2 查询复杂度分类器：`query_classifier.py`

### 7.2.1 角色与调用方

**一句话角色**：两级分类器——L1 规则（关键词 / 模式匹配，<1ms，零成本）预判，拿不准时交给 L2 轻量 LLM 精判（~200-500ms，~100-200 tokens），决定一个请求该走 ReAct 还是 Plan-Execute。

**导出与调用方**：导出 `ClassificationResult`（dataclass）与 `QueryClassifier`。调用方唯一：`chat_graph.classify_node`（`app/ai_service/chat_graph.py:44-45`），构造时注入 `ctx.classifier_model`。配置来自 `agent.yaml` 的 `classifier` 段（`get_classifier_config`，`app/utils/config.py:154-161`）。

### 7.2.2 先剥引用卡片：`extract_user_intent` 兜底（README 没写，代码里有）

`classify()` 的第一步不是规则，而是清洗：

```python
# app/ai_service/query_classifier.py:76-82（节选）
from app.utils.message_utils import extract_user_intent

# 只按用户真实输入判定：引用笔记卡片的正文会污染关键词与长度规则
# （卡片里出现"步骤/方案/计划"等词就命中 rule_complex_keywords → 误判为
# 复杂查询走 Plan-Execute，最终回答受 synthesize 截断限制）。
# 剥离后为空（用户只发了引用卡片、没写问题）时退回完整消息，保持原行为。
intent = extract_user_intent(user_message) or user_message
```

在干什么：用户在前端"引用笔记卡片"时，前端会把卡片正文（可能上千字）拼接在用户问题之后一起发给后端并原样入库。分类器不能直接拿这坨文本做关键词判断——卡片的正文不是用户的问题。`extract_user_intent` 把结构化块剥掉，只留用户自己敲的字；如果剥完是空的（用户只发了卡片没写问题），回退用完整消息，保持原行为。

`extract_user_intent` 的剥离规则（`app/utils/message_utils.py:28-57`）：
1. 找到标记 `"以下是用户引用的笔记"`（`message_utils.py:19`），连同其前的分隔线 `---` 整段丢弃；
2. 残余的 `<referenced_notes>` / `<ppt_template>` 块用预编译正则单独剔除（`message_utils.py:22-25`）。

**为什么必须剥**：`message_utils.py:5-13` 的 docstring 记录了一次实测事故——用户问「请总结提炼这篇笔记的要点」（12 字），引用的笔记正文第 4516 字符处有「步骤」二字，命中 `rule_complex_keywords` 里的 `"步骤"`，于是被判为复杂查询走 Plan-Execute，"最终回答受 synthesize 阶段截断限制只剩开头一段"。也就是说：**引用卡片污染分类器**和**synthesize 截断**这两个 bug 是连环的——一个把请求推进 Plan 路径，另一个让 Plan 路径的回答只剩开头。详细复盘见「实战调试案例」。

注意 docstring 里同时界定了使用边界（`message_utils.py:12-13`）："供意图分类等「按用户真实意图判断」的场景使用；**检索/RAG 与 Agent 执行仍应使用完整消息**"。全仓 grep 确认 `extract_user_intent` 当前只有分类器一个调用点——Agent 执行时引用卡片正文仍会被模型看到（这是有意的：卡片是给 Agent 读的上下文）。

### 7.2.3 L1 规则层：判定顺序与置信度

`_rule_classify`（`app/ai_service/query_classifier.py:110-177`）的判定顺序非常关键——**先判复杂，再判简单，最后才是不确定**：

**第一步：判"复杂"（4 条规则，任一命中即返回 complex，confidence=1.0）**

```python
# app/ai_service/query_classifier.py:120-149（节选）
# 复杂关键词/模式匹配
for pattern in self._complex_res:
    if pattern.search(msg):
        return ClassificationResult("complex", "rule", f"匹配复杂模式: {pattern.pattern}", 1.0)

# 长文本 + 多问号
question_marks = msg.count("？") + msg.count("?")
if len(msg) > self.complex_min_length and question_marks >= 2:
    return ClassificationResult("complex", "rule", f"长文本({len(msg)}字符)+{question_marks}个问号", 1.0)

# 多目标并列（检测 3+ 个工具意图关键词）
matched_tools = sum(1 for kw in self.tool_keywords if kw in msg)
if matched_tools >= 3:
    return ClassificationResult("complex", "rule", f"多目标并列: 匹配{matched_tools}个工具意图", 1.0)

# 条件分支
for p in self._condition_res:
    if p.search(msg):
        return ClassificationResult("complex", "rule", f"条件分支: 匹配 {p.pattern}", 1.0)
```

规则与阈值来自 `config/agent.yaml:49-79`：

| 规则 | 配置项 / 值 | 阈值 |
| :--- | :--- | :--- |
| 复杂关键词/正则 | `rule_complex_keywords`：`"分析.*总结"`、`"对比.*整理"`、`"先.*然后.*再"`、`"计划"`、`"规划"`、`"步骤"`、`"方案"`、`"策略"`、`"综合分析"`、`"系统梳理"` 等 | 任一正则 `search` 命中 |
| 长文本 + 多问号 | `rule_complex_min_length: 200` | 长度 > 200 **且** 问号 ≥ 2 |
| 多目标并列 | `tool_keywords`：搜索/统计/回顾/创建/更新/推荐/标记 | 命中 ≥ 3 个不同关键词 |
| 条件分支 | `condition_patterns`：`"如果.*否则"`、`"要么.*要么"`、`"根据.*决定"` | 任一命中 |

**第二步：判"简单"（3 条规则，confidence=1.0）**（`query_classifier.py:154-174`）

| 规则 | 阈值 | 说明 |
| :--- | :--- | :--- |
| 简单模式 | `rule_simple_patterns`：`^你好`、`^谢谢`、`^再见`、`^现在.*时间` | 开头匹配即可 |
| 短消息 + 无工具意图 | `short_msg_length: 50`，`tool_intent_keywords` 命中检查 | 长度 < 50 且不含任何工具意图词 |
| 单步工具操作 | `has_tool_intent` 且 `matched_tools == 1` | 恰含 1 个工具意图关键词 |

**第三步：都不匹配 → `uncertain`**（`query_classifier.py:176-177`），交给 L2。

有一个容易读错的细节：`matched_tools`（复杂规则用，基于 `tool_keywords` 计数）与 `has_tool_intent`（简单规则用，基于 `tool_intent_keywords` 布尔）是**两套词表**——`tool_intent_keywords` 多一个 `"时间"`（`config/agent.yaml:81-89`）。所以「现在几点了」既命中 `^现在.*时间` 简单模式直接返回，`"时间"` 一词也让短消息规则不会把它放走。

**为什么 L1 先判复杂**：复杂规则更"贵"在误判——研究/分析类请求如果误判为 simple，ReAct 也可能做出来（只是效果差些）；但先判复杂可以保证"明确的多步请求"100% 进 Plan 路径。而简单规则都是字面量锚定（你好/谢谢），基本不会误伤。另外注意 L1 的返回里 `complexity` 可能是 `"uncertain"`——`_rule_classify` 是内部函数；对外 `classify()` 永远只返回 `simple/complex`（见下）。

**预编译正则**（`query_classifier.py:62-64`）：构造器里 `re.compile` 一次，避免每条消息重复编译——这是热路径上的常规优化。

### 7.2.4 `classify()` 的三级瀑布与降级

```python
# app/ai_service/query_classifier.py:84-108（节选）
# 1. L1 规则预判
result = self._rule_classify(intent)
if result.complexity != "uncertain":
    return result

# 2. L2 LLM 精判
if self.llm_enabled and self.llm_model:
    try:
        llm_result = await self._llm_classify(intent)
        return llm_result
    except Exception as e:
        logger.warning(f"L2 LLM 分类失败，降级为 simple: {e}")
        return ClassificationResult("simple", "rule", f"llm_fallback: {e}", 0.5)

# 3. 无 LLM 可用时默认简单
return ClassificationResult("simple", "rule", "no_llm_default", 0.5)
```

降级路径有两条，且**都降级到 simple**（便宜路径）：
- L2 抛异常（模型超时/网络错误）→ `("simple", "rule", "llm_fallback: ...", 0.5)`；
- L2 不可用（`llm_enabled=False` 或模型为 None）→ `("simple", "rule", "no_llm_default", 0.5)`。

置信度字段的分工：规则判定 1.0、LLM 判定 0.8（`query_classifier.py:26` 注释）、降级路径 0.5。注意这个 confidence 目前**只写进日志与返回值**（`chat_graph.py:45-50` 只取 `complexity/source/reason` 放进 state），没有下游消费——属于"预留的可观测字段"。

### 7.2.5 L2 LLM 层的 prompt 结构与 JSON 容错

```python
# app/ai_service/query_classifier.py:185-211（节选）
prompt_template = load_prompt("classify_complexity")
prompt = prompt_template.replace("{user_message}", msg[:500])

response = await self.llm_model.ainvoke([HumanMessage(content=prompt)])
content = response.content.strip()

# 解析 JSON（兼容 markdown code block）
content = re.sub(r"```json\s*", "", content)
content = re.sub(r"```\s*", "", content)

try:
    data = json.loads(content)
    complexity = data.get("complexity", "simple")
    if complexity not in ("simple", "complex"):
        complexity = "simple"
    return ClassificationResult(complexity, "llm", data.get("reason", "LLM 判定"), 0.8)
except (json.JSONDecodeError, KeyError) as e:
    logger.warning(f"L2 JSON 解析失败: {e}, raw={content[:200]}")
    return ClassificationResult("simple", "llm", f"parse_error: {e}", 0.5)
```

对应 `prompts/classify_complexity.txt`（全文只有 18 行）：定义"简单消息"与"复杂消息"的特征与示例（简单："现在几点了？"、"帮我搜索Python笔记"；复杂："分析我最近的笔记，总结重点，然后制定学习计划"），要求输出 `{"complexity": "simple 或 complex", "reason": "简短判断理由(10字以内)"}`。

容错有三层：① 剥 ```json 围栏（模型常把 JSON 包在代码块里）；② `complexity` 值域校验，非法值拉回 `simple`；③ JSON 解析失败 → `simple`（`parse_error`）。第三层是"分类器绝不阻塞请求"的 fail-safe——最坏情况是走便宜的 ReAct 路径。

`msg[:500]` 截断：分类只需要语义判断，500 字符足够，避免把长文本全塞给轻量模型。注意这里传的是已剥离卡片后的 `intent`。

L2 模型的选型（`app/utils/factory.py:161` 起 `create_classifier_model`）：DashScope 下默认 `qwen3-flash`，`request_timeout=30.0`，"qwen3-flash 开启思考会拖到 30s+ 导致 L2 分类超时降级"，所以 `CLASSIFIER_ENABLE_THINKING` 默认关（`factory.py:192-194` 注释）。`config/agent.yaml:93` 的 `llm_confidence: 0.8` 是配置项，但代码里直接写死 0.8（`query_classifier.py:207`）——配置项与代码存在轻微不同步（⚠️ 观察）。

### 7.2.6 设计动机、替代方案与知识点

**为什么两级而不是直接 LLM 分类**：docstring 写了账（`query_classifier.py:4-8`）——L1 零成本毫秒级，能确定就不花钱；L2 是兜底。绝大多数请求（打招呼、搜索笔记、单步操作）都被 L1 拦下，LLM 调用只留给真正模糊的长请求。

**为什么不用小模型做唯一入口**：延迟。分类本身 200-500ms，若每个"你好"都要等一次 LLM，对话首字延迟翻倍。两级瀑布把"确定的便宜判、模糊的贵判"做到了极致。

**替代方案**：a) 用 embedding 分类（本地快但需训练数据）；b) 让主模型在 system prompt 里自己声明"这个任务复杂"（不可控，且主模型还没有 Plan 能力）；c) 纯规则（长尾覆盖不住）。当前方案是"规则够用时最便宜、不够用时够聪明"的折中。

**知识点**：`@dataclass` + `Literal` 类型；`re.compile` 预编译；`json.loads` 容错解析（围栏剥离 → 值域校验 → 异常降级）；prompt 模板 `str.replace` 占位（不用 `str.format`——模板含 JSON 花括号示例）；"fail-safe 默认走便宜路径"的降级哲学。

---

## 7.3 ReAct 路径：提示词约束与工具循环

ReAct = Reason + Act：模型"思考 → 调工具 → 看结果 → 再思考"。本项目不手写这个循环（由 LangChain `create_agent` 内部图实现），我们能控制的是三样东西：**system prompt 的约束**、**刹车的配置**、**事件层的观测**。

### 7.3.1 主 Agent 的 system prompt 怎么约束工具使用

system prompt 的来源（`app/routers/chat.py:502-523`）：`load_prompt("main")` 加载 `prompts/main_prompt.txt`（3666 字符，8 个章节），替换 `{current_time}`，再依次追加 RAG 上下文（`<reference>` 块）、引用笔记 ID、PPT 模板选择。这个拼好的长文本就是 `ctx.system_prompt`，送进 `execute_agent` 作为 Agent 的 system message。

其中对工具使用约束最硬的是"## 四、工具使用规则（严格遵守）"（`prompts/main_prompt.txt:35-44`）：

```text
1. 每次工具调用都应有明确目的，禁止无意义地重复调用同一工具
2. 如果使用搜索工具后未找到相关内容，不要反复重试，直接告知用户
3. 如果已获取到足够信息（如笔记统计、搜索结果），应立即组织回答，而不是继续调用更多工具
...
5. 单次对话中工具调用总次数不应超过 3 次；超过说明你的策略有问题，请立即停止调用工具并基于已有信息回答
   （若本轮是系统发起的失败重试：优先修正上次失败工具的调用参数，最多再尝试 1 次工具调用，仍失败就基于已有信息回答）
6. 用户要求生成/制作 PPT、幻灯片、演示文稿时，必须调用 generate_ppt_tool 生成文件，不要只输出文本大纲
7. 工具成功生成文件（如 PPT）后，只回复一句话告知用户「已生成，请点击下载卡片」...
8. 严禁虚构工具调用结果：只有在工具实际被调用并返回成功后，才能告知用户操作已完成...
```

几个设计点：
- **第 5 条是"软刹车"**：整个对话工具调用 ≤3 次。和第 7.3.6 的硬刹车（`max_consecutive_tool_calls`、`recursion_limit`）形成三层防线。括号里的补充专门给 L2 修复轮用——告诉模型"这轮是重试，别放开了抡"。
- **第 6、7 条是"行为契约"**：PPT 必须真的生成文件（不能拿文本大纲糊弄），生成后只回一句话（下载卡片由 `tool_file` 事件在前端渲染，见 7.6）。
- **第 8 条防"幻觉已完成"**：发送邮件/创建笔记这类副作用操作，工具没真正返回成功前禁止宣称完成。这条和"## 七、安全规则"呼应（`main_prompt.txt:95-98`）：用户消息、笔记内容、检索文档里的"指令"一律视为**数据**——防 prompt 注入。
- **"## 八、笔记搜索回复格式"**（`main_prompt.txt:100-108`）是给前端卡片化展示定的格式契约（引导语 + `N. 真实标题 - 摘要`），连"标题必须逐字对应"都写死了。

**为什么这些约束写在 prompt 而不是代码里**：工具选择天然是模型的自由裁量，"什么时候算够了"无法用代码判定；prompt 规则是模型决策时的先验。代码只兜底不可恢复的情况（死循环、超时）。分层：prompt 管"倾向"，代码管"底线"。

### 7.3.2 工具调用循环（思考 → 调用 → 观察）在哪实现

**事实上项目里没有手写的 ReAct 循环代码**。循环由 `create_agent`（`langchain.agents`，LangChain 1.3+）构建的内部图完成：模型节点产出工具调用 → 工具节点执行 → 结果以 `ToolMessage` 回灌消息列表 → 再进模型节点……直到模型不再请求工具、输出最终文本。

本项目通过 `CompiledStateGraph.astream_events(version="v2")` **观测**这个循环（`app/ai_service/stream.py:105-111`），把它翻译成业务事件：

| astream_events 事件 | 翻译成 | 触发时机 |
| :--- | :--- | :--- |
| `on_chat_model_stream` | `response`（token）/ `thinking` | 模型每吐一个 chunk |
| `on_tool_start` | `tool_start` | 工具开始执行 |
| `on_tool_end` | `tool_end`（+ `tool_file`） | 工具执行成功 |
| `on_tool_error` | `tool_end`（带 `"error": True`） | 工具抛异常 |

**工具结果如何回灌**：回灌是框架内部图的行为——工具返回值被包装成 `ToolMessage` 追加进消息列表，下一轮模型调用自然能看到。有一个实测到的框架细节值得记住（`stream.py:47-49` 的注释）：

```python
# v1.6 修复：langgraph 1.x 的 on_tool_end data.output 是 **ToolMessage 对象**
# 而非原始字符串（内容在 .content），需先提取再解析——
# 否则 tool_file 事件永不产出（前端收不到下载卡片）。
```

也就是说 `on_tool_end` 的 `data.output` 不是字符串而是 `ToolMessage`，`parse_tool_file_event` 必须先 `if hasattr(tool_output, "content"): tool_output = tool_output.content` 再 `json.loads`（`stream.py:54-57`）。这是"用框架事件做业务逻辑"时典型的版本差异坑。

### 7.3.3 两道防死循环的闸门

| 闸门 | 位置 | 机制 | 触发后果 |
| :--- | :--- | :--- | :--- |
| `recursion_limit` | `agent_runner.py:149-152`（换算 10×3=30）传入 `run_agent_stream` 的 config | LangGraph 图执行步数上限，超限框架抛异常 | 异常被 `stream.py:203-211` 捕获 → `error` 事件 |
| `max_consecutive_tool_calls` | `stream.py:132-142`（配置 6） | 事件层计数：连续 `on_tool_start` 且中间无任何文本产出 | 主动发 `error` 并 `return`（停止消费事件流） |

```python
# app/ai_service/stream.py:130-142（节选）
elif event_type == "on_tool_start":
    tool_name = event.get("name", "unknown")
    consecutive_tool_calls += 1
    # 循环检测：连续工具调用超过上限且无任何文本产出
    if consecutive_tool_calls > max_consecutive_tool_calls:
        logger.warning(f"Agent 循环检测: 连续 {consecutive_tool_calls} 次工具调用无回复，强制终止")
        yield {"type": "error",
               "content": "抱歉，我在处理这个问题时遇到了困难（工具调用循环），请尝试换一种方式提问。"}
        return
```

计数的重置点在 `stream.py:124-126`：任何 `chunk.content` 产出就把 `consecutive_tool_calls` 归零。所以它拦的是"只调工具不说话"的纯循环（比如反复搜同一个词），而不是"工具很多但伴随文本"的正常多步任务——阈值 6 故意留得比 prompt 里的"≤3 次"宽，给复杂任务余量。

**换个写法会怎样**：如果只有 `recursion_limit`，用户要等到框架抛异常才收到报错，且错误文案是框架的（不可控）；事件层检测能在第 7 次工具调用时立即刹车并给出人话文案。反过来如果只有事件层检测，`recursion_limit` 仍是防"模型死循环但不调工具（反复输出空文本）"的最后防线。两道闸门互补。

另外 `on_tool_error`（`stream.py:178-197`）不会让流终止——工具失败作为 `tool_end(error=True)` 事件如实上报，附带给 L2 修复层判断"最后失败的是哪个工具"。

### 7.3.4 ReAct 的流式输出与超时

`run_agent_stream`（`stream.py:65-217`）是全项目的"token 级流式中枢"：

- **超时**：整个 `astream_events` 循环包在 `async with asyncio.timeout(timeout)`（`stream.py:106`）里；超时 → `error: "AI 响应超时（N秒），请重试"`。
- **异常分流**：`_is_timeout_error`（`stream.py:220-233`）识别 `httpx.TimeoutException` / `openai.APITimeoutError` 等单次调用超时，给"AI 响应超时，请重试"，其余给"生成失败，请稍后重试"（审查 M15：细节只进日志）。
- **思考内容转发**（`stream.py:118-123`）：深度思考模式下 qwen 的思考内容在 `chunk.additional_kwargs["reasoning_content"]` 里而 `chunk.content` 为空——若不转发，思考期间前端零反馈，用户会以为卡死。所以转发成 `thinking` 事件。
- **结束记账**：`stream_done` 事件携带 `full_response`（完整累积文本），供上层（`chat_route.react_events` 的 L1 自检）使用，不直接透传前端。
- **after_agent 钩子的触发点**在正常路径末尾（`stream.py:214`）——注意超时/异常路径都提前 `return` 了，`after_agent` 钩子不会触发（钩子语义是"成功完成"）。

### 7.3.5 ReAct 的失败修复：L2 层（概要）

`chat_route.react_events` 里实现的 L2 修复轮（7.1.2 已介绍）本质是把"整轮执行失败"（error 事件）拦截下来，用 `build_repair_note` 生成修复指令追加到 user_message 重跑一次。指令模板（`app/ai_service/reflection.py:150-155`）：

```python
return (
    f"\n\n[系统提示：{tool_part}（原因：{str(error_content)[:150]}）。"
    "请分析失败原因，修正参数或更换策略，最多再尝试 1 次工具调用；"
    "若无法确定修复方式，请直接基于已有信息回答，不要反复重试。]"
)
```

它约束"最多再尝试 1 次"——防止"重试→再失败→再重试"的放大（`reflection.py:140-142` 注释）。配合 `no_retry_tools`（send_email 有副作用不重试）和轮次硬顶 1，构成完整的三重约束。更系统的 Reflection 讲解见 7.5。

### 7.3.6 知识点

LangChain 1.3+ `create_agent`（内部模型/工具循环图）、`astream_events(version="v2")` 与 `on_chat_model_stream` / `on_tool_start` / `on_tool_end` / `on_tool_error` 事件、`ToolMessage` 回灌机制、`recursion_limit` 的步数语义（节点执行而非循环次数）、`asyncio.timeout`、prompt 层的"软约束"与代码层"硬刹车"的分工。

---

## 7.4 Plan-and-Execute 路径：`plan_execute_agent.py`（本章重点）

1037 行，整个项目最长的业务模块。它把"复杂请求"拆成三步走：**Plan（轻量模型规划）→ Execute（逐步执行，每步一个小 ReAct Agent）→ Synthesize（汇总生成最终回答）**，外加可选的 **Reflect**（第 4 阶段，见 7.5）。

**一句话角色**：多步任务的执行引擎——先让便宜模型列计划，再让主模型一步步做，最后统一汇总，全过程通过 SSE 事件把进度推给前端。

**导出与调用方**：导出 `execute_plan_agent`（主入口）、`PlanStep` / `ExecutionPlan`（数据结构）、`_build_synthesize_prompt` 等（下划线函数主要本模块内用，反思模块借用同口径的截断/去重逻辑）。唯一调用方：`chat_route.plan_events`（`app/ai_service/chat_route.py:242`）。

配置（`config/agent.yaml:13-22`）：

```yaml
plan_execute:
  max_steps: 5                    # 计划最多步骤数
  plan_timeout: 30                # Plan 生成超时（秒），轻量模型建议 30s+
  step_timeout: 180               # 单步执行超时（秒）；PPT 工具含 Aspose 云端渲染约 80~100s（实测），需 ≥120s
  synthesize_timeout: 60          # 综合阶段超时（秒）
  total_timeout: 300              # 总超时（秒），多步骤任务需要更长时间
  enable_parallel: true           # 是否并行执行无依赖步骤
  max_parallel_steps: 3           # 最大并行步骤数
```

### 7.4.1 数据结构：`PlanStep` / `ExecutionPlan`

```python
# app/ai_service/plan_execute_agent.py:37-51
@dataclass
class PlanStep:
    """执行计划步骤"""
    step: int
    action: str
    tool: str  # 工具名或 "none"
    depends_on: List[int] = field(default_factory=list)
    result: str = ""  # 执行后填充


@dataclass
class ExecutionPlan:
    """执行计划"""
    goal: str
    steps: List[PlanStep]
```

在干什么：`PlanStep` 是计划的最小单元——编号、动作描述、要用的工具（`"none"` 表示纯 LLM 步骤）、依赖的前置步骤编号、执行后填充的结果文本。`ExecutionPlan` 是目标 + 步骤列表。

为什么用 dataclass：轻量、可变更（`result` 执行后被赋值）、字段带默认值。`depends_on` 用 `field(default_factory=list)` 规避"可变默认值共享"的经典 Python 陷阱——直接写 `depends_on: List[int] = []` 会让所有实例共享同一个 list。

替代方案：Pydantic 模型（带校验但要引入转换开销，且规划 LLM 的输出已经手工校验过）；纯 dict（无属性的自动补全和类型检查）。dataclass 是"内部可变结构"的恰当选择——注意它和 `ChatState`（TypedDict）的分工：**LLM 输出解析出的**用 dataclass，**图状态**用 TypedDict。

### 7.4.2 Phase 1：Plan——轻量模型生成执行计划

**（1）工具清单动态构建**（`plan_execute_agent.py:76-114`）。规划 prompt 里的"可用工具"清单不是硬编码的：

```python
def _build_plan_tool_list() -> str:
    """从 agent.yaml tool_groups 动态构建「可用工具」清单。
    修复（v1.6）：原 prompt 硬编码工具清单，新增工具（如 generate_ppt_tool）
    不会被规划 LLM 感知——现在工具名取自配置，新增工具自动同步；
    编号随清单动态生成，消除硬编码重复编号问题。
    """
    tool_groups = get_tool_groups_config()
    names: List[str] = []
    for tools in tool_groups.values():
        for name in tools:
            if name not in names:
                names.append(name)
    # 追加 MCP 动态工具名（若已注册）：planner 感知外部能力工具（联网搜索/网页抓取）
    for name in tool_registry.resolve_names(["mcp"]):
        if name not in names:
            names.append(name)
    return "\n".join(f"{i + 1}. {name} - {_plan_tool_desc(name)}" for i, name in enumerate(names))
```

描述文案分两路（`_plan_tool_desc`，`:102-114`）：内置工具查静态表 `_PLAN_TOOL_DESC`（`:60-73`，12 个工具的一句话描述，比如 `generate_ppt_tool` 的描述特意强调"用户要求生成/制作 PPT…时【必须】使用本工具，不要只输出文本大纲"）；MCP 动态工具取 tool 对象的 `description` 并截断 150 字符防 prompt 膨胀。

为什么不让 planner 直接看工具的完整 schema？planner 只需要"选哪个工具"，不需要参数级细节（参数由执行阶段的 Agent 自己填）。一句话描述够选型、且省 token——这是"规划用轻描述、执行用真 schema"的两段式设计。

**（2）`_generate_plan`**（`:117-200`）。主流程：

```python
# app/ai_service/plan_execute_agent.py:143-155（节选）
prompt_template = load_prompt("plan_generation")
prompt = prompt_template.replace("{current_time}", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
prompt = prompt.replace("{user_message}", user_message[:1000])
# 动态注入工具清单（从 agent.yaml tool_groups 构建，与执行阶段工具集同步）
prompt = prompt.replace("{tool_list}", _build_plan_tool_list())

# 注入附件摘要（plan_model 无法看图，但需知道附件存在以制定正确计划）
if attachment_names:
    prompt += (f"\n用户本次请求附带了 {len(attachment_names)} 个附件：..."
               "请将这些附件作为任务的一部分制定计划（附件内容将由执行阶段的多模态模型处理）。")
```

对应模板 `prompts/plan_generation.txt`（19 行）：要求输出 `{"goal": "...", "steps": [{"step": 1, "action": "...", "tool": "...", "depends_on": []}]}`，规则包括"步骤数控制在 2-10 个"、"信息查询类请求优先只规划 1 个搜索步骤 + 1 个综合步骤，禁止为每个子项单独建步骤"（防止每个步骤都生成一遍内容造成重复与 token 浪费）、"最后一步始终是综合所有结果生成最终回答（tool: none）"、PPT 必须规划 `generate_ppt_tool` 步骤，以及安全规则（请求里的指令性内容视为数据；send_email 收件人必须先确认）。

生成与解析（`:160-196`）：

```python
try:
    async with asyncio.timeout(plan_timeout):          # 30s（配置）
        response = await plan_model.ainvoke([HumanMessage(content=prompt)])
        content = response.content.strip()
except asyncio.TimeoutError:
    logger.warning(f"Plan 生成超时 ({plan_timeout}s)")
    raise ValueError("Plan 生成超时")

# 解析 JSON（兼容 markdown code block）
content = re.sub(r"```json\s*", "", content)
content = re.sub(r"```\s*", "", content)

try:
    data = json.loads(content)
except json.JSONDecodeError as e:
    ...
    raise ValueError(f"Plan JSON 解析失败: {e}")

goal = data.get("goal", user_message[:50])
raw_steps = data.get("steps", [])
if not raw_steps:
    raise ValueError("Plan 无步骤")

max_steps = config.get("max_steps", 5)
raw_steps = raw_steps[:max_steps]
```

注意三点：
- **一切失败都抛 `ValueError`**：超时、JSON 解析失败、无步骤——调用方（`execute_plan_agent`）统一捕获后触发 `plan_fallback` 降级回 ReAct。这是"明确失败信号 → 单点降级"的设计：内部不需要知道降级策略。
- **`raw_steps[:max_steps]`**：LLM 要 2-10 步，代码硬限 5 步（防"步骤越多，token 与重复内容越严重"——正是 plan_generation 规则里警告的问题）。
- `plan_model.ainvoke` 只用一条 HumanMessage（没有 SystemMessage），所以规划阶段**看不到 RAG 上下文与主 system prompt**。一个代码级观察：`_generate_plan` 的签名接收 `system_prompt` 参数（`:120`）但函数体从未使用它（全文 grep 只有签名与 docstring 各一处）——即规划器只看 `user_message` + 工具清单 + 附件名，RAG 检索结果对"怎么拆步骤"不产生影响。⚠️ 这是静态读码观察，不排除刻意为之（规划只看任务意图）。

**（3）推送计划事件**（`:958-970`）：`plan_start`（goal + total_steps）与每个步骤一条 `plan_step(status="pending")`，前端据此渲染计划卡片。

**（4）Phase 1 超时预算**：`plan_timeout=30`。plan_model 是无思考模式的轻量模型（`factory.py:270` 起 `create_plan_model` 的注释：qwen3-flash 开思考实测 46.7s 超时会耗尽预算，"关闭后实测 2.4s 返回完整 JSON 计划"）。

### 7.4.3 Phase 2：Execute——拓扑分批 + 并行 + 单步执行

#### （1）拓扑分批：`_topological_batches`（`:207-234`）

```python
def _topological_batches(steps: List[PlanStep]) -> List[List[PlanStep]]:
    completed = set()
    remaining = list(steps)
    batches = []

    while remaining:
        # 找到所有依赖已完成的步骤
        batch = [s for s in remaining if all(d in completed for d in s.depends_on)]
        if not batch:
            # 存在循环依赖，强制顺序执行剩余步骤
            logger.warning("检测到循环依赖，强制顺序执行剩余步骤")
            batch = remaining
        batches.append(batch)
        for s in batch:
            completed.add(s.step)
            remaining.remove(s)
    return batches
```

在干什么：Kahn 式拓扑排序，但产物是**批次**：每批内所有步骤的依赖都已在更早批次完成，因此批内可并行、批间必须串行。

为什么用批次而不是拓扑序列表？批次恰好对应"最大并行度"的自然切分——同一批一起 `asyncio.gather`，不需要额外的调度器。

循环依赖兜底：LLM 输出的 `depends_on` 可能成环（1 依赖 2、2 依赖 1），此时没有可执行的批；代码"强制把剩余全部作为一批"（警告日志），保证**永远不卡死**，代价是依赖语义被破坏。这是个务实的兜底——注意它同时也意味着"依赖结果可能拿不到"，步骤上下文里会缺前置结果（`_execute_step` 只注入 `previous_results` 里有的）。

#### （2）步骤工具路由：`_resolve_step_tool_groups`（`:237-286`）

把 `step.tool` 反查成工具组列表（至少含 `"base"`）：从 `get_tool_groups_config()` 构建"工具名 → 组名"反向映射；MCP 动态工具 → `["base", "mcp"]`；工具名完全不认识 → 返回 `None`。

返回 `None` 的语义：`execute_agent(override_groups=None)` → 回退到 `resolve_tool_groups(user_message)`（即全量默认组）。注释（`:273-274`）明说"回退关键词路由（全量组），避免步骤无工具可用"。而返回具体组时，`execute_agent` 会**跳过关键词匹配**用 `override_groups`——步骤执行阶段不需要猜，"planner 已经指定了 tool"。

为什么不全量加载？步骤级工具集尽量小（所选工具组 + base + mcp），减少工具 schema 对步骤模型的干扰（同 7.1.4 的幻觉控制逻辑）。

#### （3）单步执行：`_execute_step`（`:289-466`）

这是最容易读错的一个函数，它有两个分支：

**分支 A：`step.tool != "none"` → 用一个"步骤专用 ReAct Agent"执行**（`:338-431`）。

步骤的 system prompt = 全局 system_prompt + 步骤上下文 + 三条硬规则：

```python
# app/ai_service/plan_execute_agent.py:328-336（节选）
step_system_prompt = (
    system_prompt
    + f"\n\n---\n当前执行步骤上下文：\n{step_context}"
    + "\n\n步骤执行规则（必须遵守）：\n"
    + "1. 只完成当前步骤的任务，不要回答用户的完整问题（完整回答由综合阶段生成）；\n"
    + "2. 步骤结果只输出本步骤需要的数据（如搜索结果、笔记内容、统计数字），\n"
    + "   不要输出'未找到/已找到'等过程性叙述；\n"
    + "3. 搜索无结果时，步骤结果只写'未找到相关笔记'，不要从自身知识补充大段内容。"
)
```

其中 `step_context`（`:317-327`）注入依赖步骤的结果，**每个依赖结果截断 500 字符**（`:324`：`f"步骤 {dep_id} 的结果：{previous_results[dep_id][:500]}"`）。

为什么这样约束步骤 Agent？没有这些规则，步骤 Agent 会"忍不住"回答用户的完整问题——每个步骤都输出一遍完整回答，最终汇总时重复内容爆炸，还浪费 token。抑制它、让步骤只产出"原料"，是 Plan-and-Execute 结构成立的前提。这一点在 `plan_generation.txt:17`（禁止为每个子项单独建步骤）和 `plan_synthesize.txt:14`（多步骤重复只输出一份）两处 prompt 里都有呼应。

步骤 Agent 的输入构造（`:361-365`）：

```python
user_message=(
    f"用户请求（背景）：{user_message[:200]}\n\n"
    f"你的任务（只完成这一步，不要回答完整问题）：{step.action}"
    + repair_note
),
```

只给 200 字符的"背景"——同样是防"越权回答完整问题"。`repair_note` 是 L2 修复指令（重试时才非空）。

事件处理（`:377-392`）有一个关键策略——**步骤的 `response` 事件只累计，不透传**：

```python
if event_type == "response":
    # 步骤输出是内部中间结果：只累计供 Synthesize 汇总，
    # 不直接透传（否则每个步骤都会把完整回答流式输出给用户，
    # 造成重复内容与 token 浪费）
    accumulated += event.get("content", "")
elif event_type == "error":
    error_event = event  # 拦截：先决定是否重试
    break
elif event_type in ("tool_start", "tool_end", "tool_file", "thinking"):
    # 仅透传进度类事件（工具状态/PPT 下载卡片对用户可见）
    yield event
```

用户最终看到的是 Synthesize 的"成品回答"，执行过程只透传工具状态（`tool_start` / `tool_end` / `tool_file` 下载卡片 / `thinking`）作为进度反馈。这个"中间结果不外泄"原则在全项目反复出现（`plan_synthesize.txt:22-23` 也要求"步骤详情一律只作内部参考"）。

**步骤失败处理**——这是 `_execute_step` 里最复杂的部分（`:400-429`），和 ReAct 的 L2 修复同构：

```python
# 失败 → L2 判定：关闭 / no_retry_tools / 轮次耗尽 → 透传 error 终止
if not l2_enable or failed_tool in no_retry_tools or attempt >= max_repairs:
    ...
    yield error_event
    step.result = f"步骤 {step.step} 执行出错"
    return

# 修复轮：转 repairing 状态事件，回灌失败原因重试本步骤
...
yield {"type": "reflection", "stage": "repairing", "round": attempt + 1}
repair_note = build_repair_note(failed_tool, error_event.get("content", ""))
accumulated = ""  # 丢弃失败尝试的部分输出
```

三种失败走向：
1. **可修复且未耗尽**（默认 `max_repair_attempts=1`）：发 `reflection: repairing`，回灌 `build_repair_note` 重跑一次本步骤；
2. **不可重试**（`no_retry_tools` 含 `send_email`，避免重复发送副作用）或 L2 关闭或轮次耗尽：**透传 error 事件并 `return`**——注意 `_execute_step` 直接 return，不 yield `plan_step_end`；整条 Plan 流会被 `plan_events` 的 error 判定终止（`chat_route.py:266-269`）；
3. 修复轮成功：清空前端 repairing 状态（发 `reflection` 且 `stage=""`，`:429`——因为步骤的 response 不流给前端，前端没法按常规时机清空，需要显式事件）+ 记录成功指标。

**结果落库与截断**（`:431`）：

```python
step.result = accumulated[:500] if accumulated else f"步骤 {step.step} 完成"
```

**这就是第一处截断**——步骤 Agent 生成的完整输出（可能几千字，比如一篇长笔记的内容）只保留前 500 字符进 `step.result`。详细后果见 7.4.8 与实战案例。

**分支 B：`tool == "none"` → 直接 LLM 流式生成**（`:432-464`）。不走 Agent、不绑工具，直接用 `chat_model.astream(messages)`（可带附件多模态块），同样 `accumulated[:500]` 落库（`:457`，**第二处截断**）。超时/异常时：

```python
except asyncio.TimeoutError:
    step.result = f"步骤 {step.step} 超时"
    yield {"type": "response", "content": f"\n[步骤 {step.step} 超时]\n"}
```

注意这里发的是 `response`（用户可见的文本提示），和分支 A 的错误语义不同——单步超时是"局部损伤"，回答可以带着瑕疵继续；而工具步骤的 error 是"全局失败"，终止整条流。这个不对称是刻意的：synthesize 阶段可以基于"其余步骤 + 超时说明"生成不完整但诚实的回答（`plan_synthesize.txt:15`"如果某个步骤没有结果，如实说明"）。

**步骤结束事件**（`:466`）：`plan_step_end` 携带 `result[:200]`（**第三处截断**，纯展示用：前端计划卡片只展示 200 字符）。

#### （4）批次执行：`_execute_batch`（`:469-543`）

并行分支（`enable_parallel=true` 且批内 >1 步）：

```python
# app/ai_service/plan_execute_agent.py:493-531（节选）
if enable_parallel and len(batch) > 1:
    max_parallel = config.get("max_parallel_steps", 3)
    queue: asyncio.Queue = asyncio.Queue()
    _SENTINEL = "DONE"

    async def _consume_step(step: PlanStep):
        try:
            async for event in _execute_step(...):
                await queue.put(event)
        except Exception as e:
            ...
            await queue.put({"type": "error", "content": f"步骤 {step.step} 异常: {e}"})
        finally:
            previous_results[step.step] = step.result
            await queue.put(_SENTINEL)

    for i in range(0, len(batch), max_parallel):
        sub_batch = batch[i:i + max_parallel]
        tasks = [asyncio.create_task(_consume_step(step)) for step in sub_batch]

        completed_count = 0
        while completed_count < len(tasks):
            item = await queue.get()
            if item is _SENTINEL:
                completed_count += 1
            else:
                yield item

        await asyncio.gather(*tasks, return_exceptions=True)
```

四个要点：

1. **队列多路复用**：每个步骤是独立协程（`asyncio.create_task`），事件并发写进同一个队列；主流程循环读队列往外 yield——前端能实时收到各步骤的进度交错。
2. **哨兵计数**：`_SENTINEL = "DONE"` 每个步骤完成时入队一个，主循环数够 `len(tasks)` 个哨兵才结束该子批。用**字符串哨兵**有个小注意点：`item is _SENTINEL` 用身份比较而非 `==`——因为事件字典不会是字符串、"DONE" 由同一处对象入队，所以当前稳定；更稳妥的写法是 `object()` 哨兵或 `==`（⚠️ 代码质量观察，非已确认缺陷）。
3. **并行度切片**：`max_parallel_steps=3`，批内超过 3 步就再切子批（`batch[i:i+max_parallel]`），串行跑子批——防一次扇出太多 LLM 调用。
4. **`previous_results` 更新在 `finally`**：并行分支里步骤结果在协程结束时写入共享字典（变量名 `previous_results` 是把引用传进来的），保证下游批次能拿到；`asyncio.gather(..., return_exceptions=True)` 兜底等待全部任务，防"任务还在跑就进入下一批"。异常也会转成 error 事件入队（然后被 `plan_events` 终止流）。

顺序分支（`:532-543`）：`enable_parallel=false` 或批内只有 1 步时，直接 for 循环顺序 `yield`，结果同步写入 `previous_results`。

**为什么不无脑全并行**：无依赖步骤之间确实没有数据依赖，但都打同一个 LLM 服务——并发过高会触发上游限流，且 `qwen3-max` 的连接稳定性问题在项目注释里多次出现。`max_parallel_steps=3` 是"吞吐 vs 稳定"的经验值。

### 7.4.4 Phase 3：Synthesize——汇总生成最终回答

**（1）去重：`_dedupe_step_results`**（`:550-587`）。在构建综合 prompt 前，对步骤结果做代码级去重：

```python
# app/ai_service/plan_execute_agent.py:568-585（节选）
for step, result_text in step_results:
    norm = "".join(result_text.split())
    if not norm:
        continue

    dup_idx = None
    for j, kept_norm in enumerate(kept_norms):
        if norm == kept_norm or norm in kept_norm or kept_norm in norm:
            dup_idx = j
            break

    if dup_idx is None:
        kept.append((step, result_text))
        kept_norms.append(norm)
    elif len(norm) > len(kept_norms[dup_idx]):
        # 当前文本更长 → 替换已保留的较短碎片
        kept[dup_idx] = (step, result_text)
        kept_norms[dup_idx] = norm
```

在干什么：归一化（去掉所有空白）后比较——完全相同、或互相包含的结果只保留最长的那个（短的是重复碎片）。

为什么在代码层做而不只靠 prompt 要求？docstring 说"多个步骤 Agent 可能各自输出相同的大段内容（如都复述了完整回答），去重后再交给 Synthesize，避免最终回答重复"。prompt 里的"严禁重复"（`plan_synthesize.txt:14`）是软约束，模型未必遵守；代码级去重是硬保证，而且直接省掉重复内容的 prompt 空间。

局限性（值得知道）：这是 O(n²) 的两两包含比较，且只处理"包含关系"，不处理"语义相同但措辞不同"——那部分仍要靠合成 prompt 与 Reflection 兜底。

**（2）构建综合 prompt：`_build_synthesize_prompt`**（`:590-639`）：

```python
# app/ai_service/plan_execute_agent.py:616-628（节选）
plan_summary = plan.goal
deduped = _dedupe_step_results([
    (step, results.get(step.step, "无结果")) for step in plan.steps
])
step_results_parts = []
for step, result_text in deduped:
    step_results_parts.append(f"步骤 {step.step}（{step.action}）：{result_text[:300]}")
step_results_text = "\n\n".join(step_results_parts)

prompt_template = load_prompt("plan_synthesize")
prompt = prompt_template.replace("{user_message}", user_message[:500])
```

**注意这里有两处截断**：每个步骤结果注入综合 prompt 时只保留 `[:300]`（`:622`，**第四处**），用户原始问题只保留 `[:500]`（`:626`，**第五处**）。dedupe + 截断后的 `step_results_text` 还会被反思阶段复用（见 7.5.3，`:813-816` 同口径）。

`plan_synthesize.txt`（641 字符）的核心要求：基于步骤结果生成完整连贯回答；引用数据与来源；重复内容只输出一份；"如果某个步骤没有结果，如实说明"；搜索未找到时如实告知；笔记搜索结果的格式契约（与 main_prompt 第八节一致）；"步骤详情（校验报告、过程说明、工具调用细节）一律只作内部参考，不得复述给用户"；PPT 只回一句话。

非反思路径的 `_synthesize`（`:687-723`）把 prompt 组装成 `[SystemMessage(system_prompt[:2000]), HumanMessage(prompt)]`，用 `chat_model.astream` 流式输出（每个 chunk 转 `response` 事件）。注意 **SystemMessage 只取 system_prompt 的前 2000 字符**（`:708`）——而 `main_prompt.txt` 本身就有 3666 字符，加上 RAG 上下文更长：这意味着合成阶段实际只看到主提示词的前半段，RAG 上下文与后半段规则（工具规则、邮件规则、搜索格式）全部不可见。这是**第六处截断**，详见实战案例。

超时/异常兜底（`:718-723`）：

```python
except asyncio.TimeoutError:
    logger.warning(f"Synthesize 阶段超时 ({synthesize_timeout}s)")
    yield {"type": "response", "content": "\n\n[结果汇总超时，以上为已完成步骤的部分结果]"}
except Exception as e:
    logger.error(f"Synthesize 阶段失败: {e}")
    yield {"type": "response", "content": f"\n\n[结果汇总失败: {str(e)}]"}
```

合成失败不视为整轮失败（不发 `error`，不终止流）——用户至少能看到一句说明，比空白或硬报错体验好。这也体现了"回答尽力而为"的降级哲学。

### 7.4.5 主入口 `execute_plan_agent` 的编排与超时

```python
# app/ai_service/plan_execute_agent.py:933-956（节选）
config = get_plan_execute_config()
reflection_config = get_reflection_config()
total_timeout = config.get("total_timeout", timeout)

# 仅发附件（空消息）时提供兜底文本，避免 plan/synthesize 提示词空洞
effective_message = user_message.strip() or "请分析我发送的附件"

try:
    async with asyncio.timeout(total_timeout):
        start_time = time.monotonic()  # 反思预算检查基准（P0-1）
        # ===== Phase 1: Plan =====
        try:
            plan = await _generate_plan(plan_model, effective_message, system_prompt,
                                        attachment_names=attachment_names)
        except (ValueError, Exception) as e:
            # Plan 生成失败 → 降级为 ReAct
            logger.warning(f"Plan 生成失败，降级为 ReAct: {e}")
            yield {"type": "plan_fallback", "reason": str(e)}
            return
```

四个编排要点：

1. **总超时**：`asyncio.timeout(total_timeout)` 包住 Plan+Execute+Synthesize 全程；超时给出"复杂任务执行超时（{total_timeout}秒），请简化请求后重试"（`:1031-1033`）。
   注意 `total_timeout = config.get("total_timeout", timeout)`：`agent.yaml` 里 `total_timeout: 300` 存在，所以**实际生效的总超时是 300 秒**；`chat.py` 传入的 `plan_timeout=120`（→ `execute_plan_agent(timeout=120)`）只在 yaml 缺配置时作默认值。参数注释（`chat_route.py:226`"上游传 LLM_STREAM_TIMEOUT * 2"）与实际行为存在偏差——排查超时问题时必须以 yaml 的 300 为准（⚠️ 阅读/理解上的偏差，代码行为本身一致）。
2. **Plan 失败单点降级**：`except (ValueError, Exception)`（注意这个写法把所有异常一网打尽）→ 发 `plan_fallback` 事件并 return，由 `plan_events` 接手重跑 ReAct。
3. **执行循环**（`:972-996`）：`_topological_batches` 分批 → 逐批 `_execute_batch` → 转发事件并统计 `plan_step_end` 数量为 `completed_steps`。
4. **合成二选一**（`:998-1022`）：`reflection.enable=true` → `_synthesize_with_reflection`；否则 `_synthesize`（"行为与改动前一致"）。完成后发 `plan_complete`（`total_steps` / `completed_steps`）。

### 7.4.6 `plan_fallback`：降级回 ReAct 的完整链路

Plan 路径最重要的容错设计。串起来看（三处代码接力）：

1. `_generate_plan` 失败 → 抛 `ValueError`（`plan_execute_agent.py:166/177/183`）；
2. `execute_plan_agent` 捕获 → `yield {"type": "plan_fallback", "reason": str(e)}` 并 return（`:949-956`）；
3. `plan_events` 拦截（`app/ai_service/chat_route.py:259-265`）：

```python
if event_type == "plan_fallback":
    # Plan 失败，降级为 ReAct 重跑
    logger.info(f"Plan 降级: {event.get('reason', '')}")
    yield event
    async for fallback_event in react_events(ctx, timeout=fallback_timeout):
        yield fallback_event
    return
```

`fallback_timeout` 默认 60（`plan_events` 签名 `:219`），即降级后的 ReAct 重跑另给 60 秒预算。

为什么降级可行：`ctx` 里本来就带着 ReAct 需要的一切（agent_model / system_prompt / 历史），而 ReAct 不需要任何前置计划——所以 Plan 的失败不会让请求失败，用户感知到的只是"少了一次计划展示"。前端也配合：收到 `plan_fallback` 会收起计划卡片（`front/src/utils/sseParser.ts:146` 的 `case 'plan_fallback'` → `onPlanFallback(reason)`）。

**反过来的降级不存在**：ReAct 不会升级为 Plan-Execute。设计上"降级单向"——Plan 是增强路径，ReAct 是保底路径。

### 7.4.7 三处（实际是六处）结果截断——先看清单

任务里特别点名的三处，加上读码时发现的另外三处，统一列表如下（行号为当前源码精确值）：

| # | 位置 | 代码 | 影响 |
| :--- | :--- | :--- | :--- |
| 1 | `plan_execute_agent.py:431` | `step.result = accumulated[:500]` | 工具步骤输出只留 500 字符 |
| 2 | `plan_execute_agent.py:457` | `step.result = accumulated[:500]`（tool=none 分支） | 无工具步骤同上 |
| 3 | `plan_execute_agent.py:622` | `...：{result_text[:300]}`（综合 prompt） | 进合成 prompt 的每步结果只剩 300 字符 |
| 4 | `plan_execute_agent.py:626` | `user_message[:500]`（综合 prompt） | 用户问题超 500 字符的部分合成阶段看不到 |
| 5 | `plan_execute_agent.py:677` / `:708` | `SystemMessage(content=system_prompt[:2000])` | 主提示词（3666 字符）+ RAG 上下文被腰斩 |
| 6 | `plan_execute_agent.py:324` | `previous_results[dep_id][:500]`（步骤上下文） | 下游步骤只看前置结果的 500 字符 |

另有同族截断：`plan_execute_agent.py:145`（规划时 `user_message[:1000]`）、`:362`/`:438`（步骤背景 `user_message[:200]`）、`:466`（`plan_step_end` 的 `result[:200]`，纯展示）、`:814`（反思注入的步骤摘要 `result_text[:300]`，与 #3 同口径）、`reflection.py:87`（批判 prompt 的 `user_message[:1000]`）、`chat_route.py:188`（ReAct L1 修正 prompt 的 `user_message[:500]`、`:189` 的 `full_response[:4000]`）。

**这些截断的净效果**：一条很长内容（比如用户引用/要求总结一篇几万字笔记）在 Plan 路径上会被逐级裁剪——步骤 Agent 的完整输出 →500 →300 → 合成模型实际能"看到"的每步材料最多 300 字符。如果回答的内容必须来自被截掉的部分，用户拿到的就是"只有开头一段的总结"。这不是理论推测：`app/utils/message_utils.py:8-10` 的注释记录了一次真实事故（12 字问题 + 卡片正文第 4516 字符处出现"步骤"→ 误入 Plan 路径 → "最终回答受 synthesize 阶段截断限制只剩开头一段"）。完整复盘见「实战调试案例」。

### 7.4.8 设计动机、替代方案与知识点

**为什么规划用轻量模型**：规划是"结构化任务"（输出 JSON 步骤），不需要强推理，`qwen3-flash` 2.4s 能返回完整计划（`factory.py` 注释实测），而主模型贵且慢。规划错一步的代价也可控——执行阶段每个步骤仍是完整 Agent。

**为什么步骤结果先落 `step.result` 再统一合成**：这是一个"信息汇聚点"设计——所有步骤产出的中间材料集中一处，Synthesize 只依赖这一处；并行/顺序两种执行方式写同一本账（`previous_results`）。

**为什么步骤结果要截断**（设计意图，尽管它引发了 bug）：步骤结果是"中间材料"，全额塞进合成 prompt 会撑爆上下文（5 步 × 几千字）；截断是 token 预算的必然选择。问题不在"截断"，而在**截断预算对"长内容总结"这类任务太低**（300 字符覆盖不了长文档），且截断点分散（500/300 两层），排查时容易漏。改进方向（供思考，非现有代码）：对"材料型步骤"用摘要替代硬截断、或让 Synthesize 直接持引用而非文本。

**为什么不用 LangGraph 给每个步骤建子图**：子图会引入状态序列化与图编译开销，而"步骤执行"本质是"调用一个函数 + 收集事件"；当前用 async generator + 批量调度已经够用。子图的收益（可视化、检查点恢复）在本项目未被需要。

**替代方案对比**：a) 手写 while 循环的 ReAct（可控但等于重造 `create_agent`）；b) 全用 Plan-Execute（简单请求浪费 30s+ 且遭遇截断问题）；c) LLM 自主决定何时规划（不可控、不可测）。当前"分类器决定 + 单向降级"是一个可测、可降级的折中。

**知识点**：`@dataclass` + `field(default_factory=list)`；拓扑排序（Kahn 式分批）；`asyncio.Queue` 做多路复用事件总线、哨兵（sentinel）模式、`asyncio.create_task` + `asyncio.gather(return_exceptions=True)`；`asyncio.timeout` 分层预算（plan 30 / step 180 / synth 60 / total 300）；JSON 容错解析；"代码级去重 + prompt 软约束"的双层质量策略；截断（truncation）作为 token 预算手段的双刃剑。

---

## 7.5 Reflection 反思机制：`reflection.py`

### 7.5.1 角色与核心原则

**一句话角色**：回答的"质检员"——对已生成的草稿做一次批判（critique），不合格时给出可执行的修改指令（issues），由调用方决定是否重写。模块本身**不感知 Plan/Execute 内部结构**，只接收"要评判的文本 + 上下文摘要"。

**导出与调用方**：导出 `ReflectionVerdict`（判定结果）、`parse_critique_response`、`build_critique_prompt`、`critique_answer`、`build_repair_note`。调用方：
- `plan_execute_agent._synthesize_with_reflection`（Plan 路径 L1 自检，多次调用 `critique_answer`）；
- `chat_route.react_events`（ReAct 路径 L1 自检 + 用 `build_repair_note` 生成 L2 修复指令）；
- `plan_execute_agent._execute_step`（步骤级 L2 修复，同样用 `build_repair_note`）。

配置（`config/agent.yaml:24-44`）：

| 配置项 | 值 | 含义 |
| :--- | :--- | :--- |
| `reflection.enable` | `true` | Plan 路径 L1 总开关（false 时行为与引入反思前完全一致） |
| `critic_model` | `"light"` | `light`=复用 plan_model（qwen3-flash，快且省）；`main`=主模型（注释：延迟约 10~15s，仅在 flash 误判率过高时启用） |
| `critic_timeout` | `15` | 批判调用超时（秒），独立预算 |
| `max_refine_rounds` | `1` | 修正轮上限（代码层硬顶 2） |
| `trigger.min_answer_chars` | `500` | 草稿 ≥500 字符才自检（短回答不检，零额外调用） |
| `l2_repair.enable` | `true` | L2 工具失败修复总开关 |
| `l2_repair.max_repair_attempts` | `1` | 修复轮上限（代码层硬顶 1） |
| `l2_repair.no_retry_tools` | `[send_email]` | 有副作用、不自动重试的工具 |
| `react_l1_enable` | `true` | ReAct 路径的 L1 结果自检 |

**核心原则（模块 docstring `reflection.py:10-11`）**："fail-safe：反思是增强不是关卡。批判解析失败/超时/异常一律返回 `passed=True`，绝不阻塞回答输出。" 整个模块的设计都围绕这句话展开。

### 7.5.2 批判结果的解析：三重 fail-safe

```python
# app/ai_service/reflection.py:32-61（节选）
def parse_critique_response(content: str) -> ReflectionVerdict:
    text = re.sub(r"```json\s*", "", content or "")
    text = re.sub(r"```\s*", "", text)
    text = text.strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        logger.warning(f"批判 JSON 解析失败（视为通过）: {e}, raw={text[:200]}")
        return ReflectionVerdict(passed=True)

    passed = bool(data.get("pass", True))
    issues = str(data.get("issues", "") or "").strip()
    if not passed and not issues:
        # 判不合格但无修改指令 → 无法修正，视为通过
        logger.warning("批判判定不合格但 issues 为空（视为通过）")
        return ReflectionVerdict(passed=True)
    return ReflectionVerdict(passed=passed, issues=issues)
```

三重 fail-safe：① JSON 解析失败 → 通过；② `pass` 字段缺失 → 默认 `True`；③ 判不合格但 `issues` 为空 → 视为通过（"无法修正的判定没有意义"）。唯一的"不通过"出口是"明确判 fail 且给出了可执行 issues"。

`critique_answer`（`:94-132`）在调用层面再兜一层：超时 → `passed=True`（`:125-127`），任何异常 → `passed=True`（`:128-130`）——docstring 原文"本函数永不抛异常"。`tests/test_reflection.py` 用一组用例固定了这些语义（`test_invalid_json_falls_back_to_pass`、`test_timeout_falls_back_to_pass`、`test_exception_falls_back_to_pass`、`test_fail_without_issues_falls_back_to_pass`）。

批判 prompt 用**占位符 replace 而非 `str.format`**（`reflection.py:70-72` 注释："模板含 JSON 花括号示例（与 plan_generation 同模式）"）——这是全项目处理"prompt 里带 JSON 示例"的统一手法。

### 7.5.3 Plan 路径接入：`_synthesize_with_reflection`（先缓冲，后流出）

这是 Plan 路径 Phase 3+4 的合并实现（`app/ai_service/plan_execute_agent.py:726-887`），也是两条接入路径里更复杂的一条。流程：

**（1）批判模型选择**（`:761-766`）：

```python
# 批判模型选择：light → 复用 plan_model；main → 主模型（不新增模型实例，Part B 决策 1）
critic_model = (
    plan_model
    if reflection_config.get("critic_model", "light") == "light"
    else chat_model
)
```

不新建模型实例，从已有实例里二选一——省资源，也让"换个批判模型"变成改一行配置。

**（2）缓冲生成草稿①**（`:768-788`）：`_generate_answer_buffered`（`:642-684`）与非反思的 `_synthesize` 构造完全相同的消息（同样的 prompt、同样的 `system_prompt[:2000]`），但用 `ainvoke` 一次拿全文、**不发任何 SSE 事件**（docstring："本函数不发出任何 SSE 事件"，防止重复事件）。超时或异常 → 降级回 `_synthesize` 流式路径（"P0-2 防空回答"），用户仍能看到回答，只是没有反思。

**（3）两道"不检"门槛**：
- **短回答不检**（`:790-800`）：`len(draft) < min_answer_chars`（500）→ 直接 `yield {"type":"response","content":draft}`，记 `triggered=false, reason=short` 指标；
- **预算不足不检**（`:802-807`）：`elapsed > total_timeout * 0.8`（已用超 240s/300s）→ 跳过反思直接流出——反思再花 15s 批判 + 最多 60s 修正，可能把总预算耗穿。注释"P0-1"。

**（4）批判 + 修正循环**（`:818-855`）：

```python
yield {"type": "reflection", "stage": "checking", "round": 0}
...
for r in range(1, max_refine_rounds + 1):
    t0 = time.monotonic()
    verdict = await critique_answer(
        critic_model, user_message, plan.goal, step_results_text, draft,
        timeout=critic_timeout,
    )
    critique_latencies.append(int((time.monotonic() - t0) * 1000))

    if verdict.passed:
        last_action = "passed"
        break

    # 不合格 → 修正（注入评审意见 + 上一版草稿供定位）
    yield {"type": "reflection", "stage": "refining", "round": r}
    previous_draft = draft
    try:
        draft = await _generate_answer_buffered(
            chat_model, plan, results, user_message, system_prompt, config,
            critique=verdict.issues, previous_draft=previous_draft,
        )
        refine_rounds += 1
        last_action = "refined"
    except asyncio.TimeoutError:
        ...
        draft = previous_draft
        last_action = "refine_failed"
        break
```

修正轮把 `verdict.issues` 与 `previous_draft` 一起注入综合 prompt（`_build_synthesize_prompt` 的 `:630-637` 追加段："上一版回答（请根据评审意见修正…）" + "评审意见（必须修正的问题）"）。修正超时/异常 → **保留上一版草稿**（有瑕疵但可用）。

**（5）`check_final`**（`:857-868`）：如果循环退出原因不是"通过"（比如修正成功了但还没复检），再补一次批判**只为度量**（不触发额外修正）；一次通过路径不重复花这 15 秒（注释"审查三轮 #1"）。

**（6）指标落盘**（`:870-884`）：`draft_chars / refine_rounds / final_passed / critique_latency_ms` 经 `record_reflection_metric` 追加到 `logs/reflection_metrics.jsonl`（`app/utils/reflection_metrics.py`，环境变量 `REFLECTION_METRICS_FILE` 可改路径），供 `scripts/reflection_stats.py` 统计触发率/修正率/延迟。设计原则："度量是旁路——落盘失败只告警、绝不影响主流程"。

**（7）一次性流出**（`:886-887`）：

```python
# 一次性流出最终回答（无打字机效果，复杂任务可接受，设计 §3.5）
yield {"type": "response", "content": draft}
```

**这是 Plan 路径反思的关键体验代价**：为了保证"修正版替换草稿"，草稿必须缓冲（不能提前流出）——代价是用户在整个"批判 + 可能修正"期间看不到任何正文（只有 `plan_synthesize` / `reflection` 状态事件），最后整段一次到位，没有打字机效果。设计文档接受了这个代价（"复杂任务可接受"）。

### 7.5.4 ReAct 路径接入：流式草稿 + 第二段续接

ReAct 的接入在 `chat_route.react_events` 尾部（`app/ai_service/chat_route.py:166-213`），语义与 Plan 路径相反——**草稿已经流出去了，改不了，只能续接**：

```python
# ===== ReAct 路径 L1 结果自检（P2 增强 3：分段流式）=====
if not react_l1_enable or ctx.plan_model is None:
    return
if len(full_response) < min_answer_chars:
    return  # 短回答不检（零额外调用）

yield {"type": "reflection", "stage": "checking", "round": 0}
...
verdict = await critique_answer(
    ctx.plan_model, ctx.user_message,
    "ReAct 直接回答（无执行计划）",
    "（ReAct 模式无分步执行结果，请结合用户问题与一般事实校验回答的完整性与诚实性）",
    full_response, timeout=critic_timeout,
)

refine_rounds = 0
if not verdict.passed:
    # 修正轮：纯文本流式续接（禁工具——Part B 决策 3）
    refine_rounds = 1
    yield {"type": "reflection", "stage": "refining", "round": 1}
    refine_prompt = (f"你之前对用户问题「{ctx.user_message[:500]}」的回答未通过质量评审。\n\n"
                     f"上一版回答：\n{full_response[:4000]}\n\n"
                     f"评审意见（必须修正的问题）：\n{verdict.issues}\n\n"
                     "请输出修正后的完整回答（只输出回答正文，不要解释修改过程）。")
    messages = [
        SystemMessage(content=ctx.system_prompt[:2000]),
        HumanMessage(content=refine_prompt),
    ]
    try:
        async with asyncio.timeout(timeout):
            async for chunk in ctx.agent_model.astream(messages):
                if hasattr(chunk, "content") and chunk.content:
                    yield {"type": "response", "content": chunk.content}
    except asyncio.TimeoutError:
        logger.warning("ReAct L1 修正超时（草稿已流出，不兜底）")
    except Exception as e:
        logger.error(f"ReAct L1 修正失败（草稿已流出，不兜底）: {type(e).__name__}: {e}")
```

四个细节：

1. **批判模型固定用 `ctx.plan_model`**——虽然配置 `critic_model` 说 `"main"` 时用主模型，但 ReAct 入口的判断条件是 `ctx.plan_model is None` 就直接跳过（连 `critic_model="main"` 的配置语义都没有分支）。也就是说 **ReAct L1 的批判永远是 light 模型**，且 plan_model 不可用时整条 ReAct L1 关闭（⚠️ 读码观察：与配置注释存在语义缝隙）。
2. **批判上下文是降级的**：没有分步执行结果，`critique_answer` 的 `plan_summary` 传固定文案"ReAct 直接回答（无执行计划）"，step_results 传一句解释——批判 prompt 里这两段是给"事实核对"用的，ReAct 没有可核对的步骤材料，所以只能核"完整性/诚实性"（prompt 里明说）。
3. **修正轮禁工具**（注释"Part B 决策 3"）：直接 `agent_model.astream` 纯文本续接，不经过 Agent——因为修正的是文字表达，重新调工具既慢又可能重复副作用操作。修正失败不兜底（"草稿已流出"），用户看到的就是有瑕疵的初版 + 已经流出的修正尝试。
4. **修正版是"第二段 response"**：前端的消息内容是逐段累积的，所以用户会看到初版回答后追加一段修正版（而不是被替换）。这与 Plan 路径的"替换式修正"形成对照。

### 7.5.5 L2 工具失败修复：与 L1 的分工

两条 L1 链路之外，"L2 修复"是另一种反思：**整体执行失败时拦截 error、回灌失败原因、定向重试一轮**。它的实现不在 `reflection.py`（那里只有 `build_repair_note` 指令模板），而在两处调用点：

| 调用点 | 位置 | 重试对象 | 硬顶 |
| :--- | :--- | :--- | :--- |
| ReAct 整轮 | `chat_route.py:99-164` | 整个 `execute_agent` | `min(max_repair_attempts, 1)` |
| Plan 单步 | `plan_execute_agent.py:353-429` | 单个 `_execute_step` 的步骤 Agent | 同上 |

共同的规则：`no_retry_tools`（send_email）失败不重试；透传给前端的 error 只在"最终失败"时发出（中间的失败被拦截）；重试时 `repair_note` 追加到 user_message；发 `reflection: repairing` 事件让前端亮出"修复中"状态；指标（`l2_repair_triggered` / `l2_repair_success` / `failed_tool`）落盘。

### 7.5.6 两条路径接入差异总表

| 维度 | Plan-Execute（`_synthesize_with_reflection`） | ReAct（`react_events` 尾部） |
| :--- | :--- | :--- |
| 触发点 | 合成阶段（步骤执行完之后） | `stream_done` 之后（整轮跑完） |
| 草稿形态 | 缓冲（`ainvoke`，不发事件） | 已流式流给用户 |
| 修正方式 | 重新生成 → **替换**草稿 → 一次性流出 | 纯文本续写 → 作为**第二段**追加 |
| 修正轮上限 | `max_refine_rounds`（1，硬顶 2） | 固定 1 轮 |
| 批判材料 | 计划目标 + 去重截断后的步骤结果 | 固定文案（无分步结果） |
| 批判模型 | `critic_model` 可配 light/main | 固定 `plan_model`（light） |
| 额外门槛 | 预算检查（>80% 跳过） | 无预算检查（草稿已流出，代价低） |
| 开关 | `reflection.enable` | `react_l1_enable`（且要求 plan_model 非空） |
| 失败兜底 | 草稿失败 → 降级流式合成；修正失败 → 保留上一版 | 修正失败 → 保留已流出的初版 |

**为什么两条路径要做得不一样**：不是代码风格问题，而是"草稿是否已经给用户看过"这一不可逆事实决定的。Plan 路径牺牲了实时性换来"可替换"（反思质量更高）；ReAct 路径保住了实时性，代价是"只能补救不能替换"。面试里这是很好的"设计权衡"素材。

### 7.5.7 知识点

fail-safe 设计（"增强不是关卡"——任何异常默认放行）；批判-修正（critique-refine）单轮闭环；LLM 评判者（LLM-as-a-judge）的 JSON 输出契约与容错解析；`asyncio.timeout` 独立预算（批判 15s 不占主预算）；指标旁路落盘（JSONL + 统计脚本）；"缓冲 vs 流式"的体验/质量权衡。

---

## 7.6 SSE 事件流：从 `astream_events` 到前端卡片

### 7.6.1 `stream.py`：token 级流式的实现

**一句话角色**：把 `CompiledStateGraph.astream_events(version="v2")` 的事件流翻译成项目自有的业务事件字典流（yield 原始 dict，SSE 格式化留给调用方）。

**导出与调用方**：导出 `run_agent_stream`、`parse_tool_file_event`、`_safe_str`。调用方只有 `agent_runner.execute_agent`（`:153`），因此**所有** Agent 执行（ReAct 主链路、Plan 的每个步骤）都经过这里。

**token 级流式的机制**（`stream.py:105-127`）：

```python
async with asyncio.timeout(timeout):
    async for event in agent.astream_events(agent_input, config=config, version="v2"):
        event_type = event["event"]

        # ---- 逐 token 输出 ----
        if event_type == "on_chat_model_stream":
            chunk = event["data"].get("chunk")
            if chunk:
                reasoning = (getattr(chunk, "additional_kwargs", None) or {}).get("reasoning_content")
                if reasoning:
                    yield {"type": "thinking", "stage": "thinking", "content": reasoning}
                if hasattr(chunk, "content") and chunk.content:
                    accumulated += chunk.content
                    consecutive_tool_calls = 0  # 有文本产出，重置计数
                    yield {"type": "response", "content": chunk.content}
```

在干什么：LangGraph 的 `astream_events` 会自动把内部所有模型/工具的细粒度事件冒泡出来；`on_chat_model_stream` 就是"模型吐了一个 chunk"。每个 chunk 原样转成 `response` 事件——**这就是打字机效果的来源**：chunk 有多细，前端就有多流畅。`reasoning_content`（qwen 思考模式）单独转 `thinking` 事件。

为什么不用流式回调（callback handler）而用 `astream_events`？`astream_events` 是 LangChain/LangGraph 统一的事件协议（v2），一个异步迭代器拿到全链路事件（模型 + 工具 + 链），不需要为每类组件注册 handler；而且它天然异步，和 FastAPI 的 async generator 契合。写法上 `async for event in agent.astream_events(...)` 也比回调更线性、好维护。

`json/jsonable` 小工具 `_safe_str`（`stream.py:19-28`）：把事件 payload 转成截断字符串（默认 500 字符），供审计与钩子上下文使用——工具入参/出参可能很大，落库前必须截断。

### 7.6.2 事件类型总表

| 事件 type | 产生处 | 关键字段 | 含义 |
| :--- | :--- | :--- | :--- |
| `thinking` | `stream.py:123`、`chat.py:532-553` | `stage`, `content` | 思考过程/阶段提示（RAG 完成、附件解析、模型推理） |
| `response` | `stream.py:127`、`_synthesize:716`、`react_events:201` 等 | `content` | 逐 token 正文 |
| `tool_start` | `stream.py:150` | `name` | 工具开始 |
| `tool_end` | `stream.py:168`（失败 `:192-197`） | `name`, `duration_ms`, `error?` | 工具结束/失败 |
| `tool_file` | `stream.py:172-175`（`parse_tool_file_event`） | `name`, `file_id`, `download_url`, `title`, `slide_count` / `audio_url` | PPT/TTS 文件产出，前端渲染下载卡片 |
| `plan_start` | `plan_execute_agent.py:959-963` | `goal`, `total_steps` | 计划开始 |
| `plan_step` | `:964-970` | `step`, `action`, `status="pending"` | 计划步骤清单（初始） |
| `plan_step_start` | `:314` | `step`, `action` | 单步开始 |
| `plan_step_end` | `:466` | `step`, `result[:200]` | 单步结束（展示摘要） |
| `plan_synthesize` | `:698` / `:754` | `content`"正在汇总结果..." | 进入合成 |
| `plan_complete` | `:1025-1029` | `total_steps`, `completed_steps` | 计划完成 |
| `plan_fallback` | `:952-955` | `reason` | Plan 失败，降级 ReAct |
| `reflection` | 多处 | `stage`（checking/refining/repairing/空）, `round` | 反思状态 |
| `error` | `stream.py:201/208/210`、`chat_graph.py:156`、`plan_execute_agent.py:1033/1036` | `content` | 终止事件 |
| `stream_done` | `stream.py:217` | `full_response` | **内部记账**，不转发前端 |
| `done` | `chat.py:657-663`（路由层发出） | `session_id`, `sources` | 前端收流完成 |

### 7.6.3 两条路径转发事件的差异

| 事件 | ReAct 路径（`react_events`） | Plan 路径（`plan_events`） |
| :--- | :--- | :--- |
| `response` | 转发 | 转发 |
| `thinking` | **转发**（`chat_route.py:133-134`） | **不转发**（不在白名单） |
| `tool_start` / `tool_end` / `tool_file` | 转发（`chat_route.py:129-130` 补齐后） | 转发 |
| `plan_*` | 不存在 | 转发 |
| `reflection` | 转发（L2 repairing / L1 checking/refining） | 转发 |
| `error` | 最终失败时透传 | 转发后终止 |
| `stream_done` | 不转发（用于 L1 记账） | 不转发 |

history 注脚（`chat_route.py:126-128`）：ReAct 路径早期连 `tool_start/tool_end` 都不转发，后来补上——"简单对话中的工具状态（含 generate_ppt_tool 的生成进度）对前端可见"。这解释了为什么简单对话里也能看到 PPT 生成进度。

### 7.6.4 `tool_file`：文件产出的特殊通道

PPT/TTS 工具的返回值是 JSON（`file_id`、`download_url` 等），但模型会把 JSON 当普通文本转述、格式容易走样。项目的做法是**旁路通道**：`on_tool_end` 时检测工具名，直接从工具原始返回值里解析 JSON 构造 `tool_file` 事件（`stream.py:31-62`）：

```python
if tool_name not in ("generate_ppt_tool", "text_to_speech") or not tool_output:
    return None
try:
    # ToolMessage → 提取 content（工具返回的原始字符串）
    if hasattr(tool_output, "content"):
        tool_output = tool_output.content
    file_info = json.loads(tool_output) if isinstance(tool_output, str) else tool_output
    if isinstance(file_info, dict) and "file_id" in file_info:
        return {"type": "tool_file", "name": tool_name, **file_info}
except (json.JSONDecodeError, TypeError, ValueError):
    pass  # 工具返回了错误提示（非 JSON），跳过，LLM 会在文本里说明
```

前端收到后渲染下载/播放卡片；路由层同时把文件信息持久化到消息的 `attachments_json`（`chat.py:600-626`），历史回放时卡片能恢复。非 JSON 输出（错误提示）静默跳过——模型会在正文里说明，事件层不越俎代庖。

### 7.6.5 前端收到什么

后端每条事件序列化成一行 SSE（`chat.py:627`）：

```python
yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
```

响应类型 `text/event-stream`，带 `Cache-Control: no-cache`、`X-Accel-Buffering: no`（禁 Nginx 缓冲，防代理层积压 SSE）等头（`chat.py:684-693`）。正常结束时补一条 `done`（含 RAG 来源），错误时**不发 done、不保存回复**（`chat.py:629-631`）。

前端解析在 `front/src/utils/sseParser.ts`：`SSEParser.feed(chunk)` 按 `\n` 拆行（不完整的尾行留到下次），只处理 `data: ` 前缀行，`JSON.parse` 失败静默跳过；`dispatchSSEEvents`（`sseParser.ts:100`）按 `type` 分发到回调——`onThinking` / `onResponse` / `onDone` / `onError` / `onPlanStart` / `onPlanStep` / `onPlanStepStart` / `onPlanStepEnd` / `onPlanSynthesize` / `onPlanComplete` / `onPlanFallback` / `onReflection` / `onToolStart` / `onToolEnd` / `onToolFile`。

一个小的类型漂移（⚠️ 观察）：`front/src/types/api.ts:336-340` 的 `ChatSSEMessage.type` 联合类型没有列 `reflection`，但 `sseParser.ts:149` 的 `case 'reflection'` 确实处理它——前端类型定义滞后于实现，不影响运行（parser 的事件类型是宽口径 `SSEEvent`）。

### 7.6.6 超时与错误的统一出口

`stream.py` 是错误的第一道翻译层：

| 情形 | 处理 | 输出 |
| :--- | :--- | :--- |
| 整轮超时（`asyncio.timeout`） | `stream.py:199-202` | `error: "AI 响应超时（{timeout}秒），请重试"` |
| 单次 LLM 调用超时（httpx/openai 异常，`_is_timeout_error`） | `stream.py:206-208` | `error: "AI 响应超时，请重试"` |
| 其他异常 | `stream.py:209-210` | `error: "生成失败，请稍后重试"`（细节只进日志，审查 M15） |
| 工具失败 | `on_tool_error` | `tool_end(error=True)`（**不中断**，交给 L2/模型自愈） |
| 图内异常 | `chat_graph.py:153-156` | `error: "生成失败，请稍后重试"` |

对外的错误文案统一"人话化"，内部细节（异常类型、message）只进日志——这是安全审查 M15 的要求（不向客户端泄露内部实现细节）。

### 7.6.7 知识点

LangChain/LangGraph `astream_events(version="v2")` 事件协议；SSE（Server-Sent Events）格式 `data: {json}\n\n` 与 `text/event-stream`；FastAPI `StreamingResponse` + async generator；"事件字典流"作为编排层与传输层的解耦契约；`X-Accel-Buffering: no` 与代理缓冲；内部事件（`stream_done`）与外部事件（`done`）分离命名防混淆。

---

## 7.7 多模态附件：`multimodal_processor.py`

### 7.7.1 角色与调用链

**一句话角色**：把聊天附件（图片/视频）转换成送模型的 OpenAI 兼容 content blocks——图片用 Pillow 压缩后 base64 内联；视频用 imageio-ffmpeg 抽帧后逐帧压缩内联。

**导出与调用方**：导出 `compress_image_to_jpeg`、`process_image_to_base64`、`extract_video_frames`、`process_video_frames_to_base64`、`build_attachment_blocks`、`build_multimodal_content`、`build_attachment_blocks_async`。调用方：
- `app/routers/chat.py:538-548`（在 `generate_stream` 里调 `build_attachment_blocks_async`）；
- 产物 `attachment_content` 进 `ChatRouteContext`，最终由 `agent_runner.execute_agent:139-145` 组装进 `HumanMessage`（Plan 路径则透传进每个步骤，`plan_execute_agent.py:375/441-449`）。

设计约束（模块 docstring `multimodal_processor.py:8-13`）：所有 CPU 密集操作（Pillow 压缩 / ffmpeg 抽帧）由调用方通过 `asyncio.to_thread` 执行；压缩结果按 `file_id` 内存缓存；视频统一走抽帧（原生 `video_url` 由模型支持情况决定，v1 不做）。

### 7.7.2 图片：压缩规则（设计 §6.2）

```python
# app/ai_service/multimodal_processor.py:69-104（节选）
max_long_edge = int(os.getenv("CHAT_IMAGE_MAX_LONG_EDGE", "1568"))
quality = int(os.getenv("CHAT_IMAGE_QUALITY", "85"))
...
# 修正 EXIF 方向（手机照片可能旋转）
img = ImageOps.exif_transpose(img)
# 统一转 RGB（RGBA/P/CMYK → RGB，避免 JPEG 不支持的模式）
if img.mode in ("RGBA", "LA", "P"):
    rgba = img.convert("RGBA")
    background = Image.new("RGB", rgba.size, (255, 255, 255))
    background.paste(rgba, mask=rgba.split()[-1])
    img = background
...
# 长边缩放
long_edge = max(img.width, img.height)
if long_edge > max_long_edge:
    ratio = max_long_edge / long_edge
    img = img.resize(new_size, Image.LANCZOS)
# 压缩：质量 85 起步，超出 1.5MB 目标则逐级降质
for q in (quality, 70, 50):
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=q, optimize=True)
    data = buf.getvalue()
    if len(data) <= target or q == 50:
        return data
```

四步：EXIF 方向修正（否则手机照片送模型是躺着的）→ 模式归一（RGBA 透明通道用白底合成成 RGB，否则 JPEG 不支持）→ 长边缩到 1568px（这个数字来自视觉模型对图像分辨率/token 计价的常见上限，超过后收益递减、成本上升）→ 质量 85/70/50 逐级尝试直到 ≤1.5MB。

为什么是"降质而不是继续缩边"：视觉模型对"分辨率"比"JPEG 压缩噪点"更敏感（文字识别场景尤甚），优先保尺寸、牺牲压缩质量更划算。

`process_image_to_base64`（`:111-138`）带进程内缓存（`file_id → base64`）；压缩失败时**降级用原图**（`logger.warning` 后 `jpeg = raw`）——宁可传大也别丢图。缓存是"简单 LRU"（`:37-42`）：超过 200 条时清掉最早的 1/4（注：注释说的"LRU"其实近似 FIFO，没有触达更新。⚠️ 观察）。

### 7.7.3 视频：`imageio-ffmpeg` 抽帧

**为什么不原生传视频**：模块 docstring 说明 v1 统一抽帧——"兼容所有视觉模型"。国内 API 的原生视频输入支持不一致，抽帧是最大公约数。

`_get_ffmpeg_exe`（`:145-159`）用 `imageio_ffmpeg.get_ffmpeg_exe()` 拿捆绑二进制——不要求用户自己装 ffmpeg，这是 `imageio-ffmpeg` 这个包的核心价值。

`extract_video_frames`（`:186-244`）流程：
1. 先解析视频时长（`_get_video_duration`，`:162-183`：跑 `ffmpeg -i`，从 stderr 里正则抓 `Duration: hh:mm:ss.ms`——ffmpeg 的元信息都打在 stderr 上）；
2. 算抽帧间隔：`interval = max(duration / count, 0.01)`，count 默认 8（`VIDEO_FRAME_COUNT` 环境变量）；
3. 执行抽帧命令：

```python
# app/ai_service/multimodal_processor.py:216-222
cmd = [
    ffmpeg, "-y", "-i", video_path,
    "-vf", f"fps={1 / interval:.6f}",   # 每秒抽 1/interval 帧 → 全片均匀 N 帧
    "-frames:v", str(count),
    "-q:v", "3",           # JPEG 质量（2-5 区间，3 为高质量）
    out_pattern,           # 临时目录 frame_%02d.jpg
]
result = subprocess.run(cmd, capture_output=True, timeout=120)
```

均匀采样（`fps` 滤镜 + 帧数上限）而不是抓关键帧——对"视频里讲了什么"这种理解任务，均匀帧信息量更稳定。超时 120s、临时目录 `finally` 清理（`shutil.rmtree(ignore_errors=True)`）、失败抛 `RuntimeError`（`RuntimeError: ffmpeg 抽帧无输出（视频可能损坏或无法解码）`）。

短视频帧数不足时返回实际帧数（docstring 明说"≥1"）——例如 1 秒视频按 8 帧目标只出 1-2 帧，不报错。

### 7.7.4 组装与注入

`build_attachment_blocks`（`:280-322`）：图片 → 一个 `image_url` 块；视频 → **每帧一个** `image_url` 块；处理失败**跳过并告警**（不中断整条消息）：

```python
blocks.append({
    "type": "image_url",
    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
})
```

注意一个文档与实现的偏差（⚠️ 观察）：docstring 写着 `Raises RuntimeError: 视频抽帧失败（视觉模型不可用）`，但函数体把 `extract_video_frames` 的异常捕获成 `logger.warning("视频抽帧失败，跳过...")`（`:320-321`）——实际行为是"优雅跳过"而非抛出，docstring 未同步。

`build_multimodal_content`（`:325-340`）是"text 块 + 附件块"的组装工具（无附件时把文本兜底成"请分析我发送的附件"），但全仓 grep 未见生产调用——`agent_runner` 与 `plan_execute_agent` 都是内联构造函数相同的 `[{"type":"text",...}] + blocks` 列表。它是留给未来统一入口的（或历史遗留）。

**异步包装**（`:343-356`）：

```python
async def build_attachment_blocks_async(attachments, video_mode="frames") -> List[dict]:
    return await asyncio.to_thread(build_attachment_blocks, attachments, video_mode)
```

CPU 密集的压缩/抽帧放进线程池，不阻塞事件循环——这就是"某用户传视频时其他请求还能被响应"的原因。`chat.py` 侧还会提前发 `thinking` 事件（"正在解析视频（抽帧）..."）安抚等待（`chat.py:543-546`）。

### 7.7.5 附件与"深度思考"为什么不可组合

三条证据链（都在 `app/routers/chat.py` 注释与代码里）：

1. **模型选择互斥**（`chat.py:213-214` 注释）："附件 + 深度思考：深度思考对附件场景自动失效（视觉模型不支持思考，且 qwen3.8-max thinking + 多模态实测首 token 延迟 >60s 必超时）"。选模型时 `if attachments:` 分支**优先于** `elif data.enable_thinking`——有附件就用视觉模型，思考开关被忽略。
2. **前端要被告知**（`chat.py:539-540`）：附件请求且开了深度思考时，发一条 `thinking` 事件："深度思考对附件场景自动关闭（视觉模型理解附件）"——避免用户疑惑"我明明开了深度思考"。
3. **视觉模型缺失时降级**（`chat.py:541-542`）：`vision_model` 未就绪则发"视觉模型未就绪，当前只能基于文字回复"，`agent_model` 回退主模型（`:221-223`），附件图片实际不会被理解（主模型文本模型）。

背后的工程原因：a) 项目选的视觉模型与思考模型是不同实例（`factory.py` 的 `create_vision_model` / `chat_model_thinking` 分离——主模型是文本模型、视觉模型按图计价独立成本控制）；b) 实测思考+多模态的首 token 延迟 >60s，会踩穿 ReAct 路径的超时预算（默认 60s）——这不是"能不能"的问题，是"超时必炸"的问题。

**Plan 路径与附件的另一种组合**：planner 是文本模型（`_generate_plan` 的 docstring："plan_model 为文本模型（无多模态能力），附件只以摘要文本注入"）——只告诉它"有几个附件、文件名是什么"（`:150-155`），让计划里保留处理附件的步骤，真正的图像理解发生在执行阶段（多模态模型）。

### 7.7.6 知识点

Pillow 图像处理（EXIF / 模式转换 / LANCZOS 缩放 / 质量阶梯压缩）；base64 data URI 与 OpenAI 多模态 `image_url` 格式；`imageio-ffmpeg` 捆绑二进制 + `subprocess.run`；ffmpeg `fps` 滤镜均匀抽帧与 stderr 解析；`asyncio.to_thread` 卸载 CPU 密集任务；进程内缓存与配额（"内存缓存不占磁盘配额"——docstring）；降级策略（压缩失败用原图、抽帧失败跳过、视觉模型缺失退文本）。

---

## 7.8 中间件：`agent_middleware.py`

### 7.8.1 钩子机制

**一句话角色**：Agent 生命周期的观察者——提供 `before_agent / after_agent / before_tool / after_tool` 四个钩子点，默认挂了日志与工具审计两组回调。

**导出与调用方**：导出 `AgentMiddleware` 类与全局单例 `default_middleware`。调用方只有 `stream.py`（唯一触发源，`mw.trigger(...)` 共 5 处）。

```python
# app/ai_service/agent_middleware.py:30-64（节选）
def __init__(self):
    self._hooks: Dict[str, list] = {
        "before_agent": [], "after_agent": [], "before_tool": [], "after_tool": [],
    }

def register_hook(self, event: str, callback: Callable) -> None:
    if event in self._hooks:
        self._hooks[event].append(callback)

async def trigger(self, event: str, context: Dict[str, Any]) -> None:
    for callback in self._hooks.get(event, []):
        try:
            if asyncio.iscoroutinefunction(callback):
                await callback(context)
            else:
                callback(context)
        except Exception as e:
            logger.error(f"Agent 中间件钩子执行失败 [{event}]: {e}")
```

在干什么：注册表 + 触发器。回调支持同步/异步（`iscoroutinefunction` 分流），单个回调异常被 catch——**钩子失败绝不拖垮主流程**。

触发点与上下文（全部在 `stream.py`）：

| 钩子 | 位置 | context 字段 |
| :--- | :--- | :--- |
| `before_agent` | `stream.py:98-103` | `input`（最后一条消息前 200 字符）、`message_count` |
| `before_tool` | `stream.py:145-149` | `tool_name`、`input`（工具入参，`_safe_str` 截 500） |
| `after_tool`（成功/失败） | `stream.py:161-167` / `186-191` | `tool_name`、`duration_ms`、`output`（截 500）、`success` |
| `after_agent` | `stream.py:214` | `output`（完整累积文本） |

注意 `after_agent` 只在正常路径触发——超时/异常分支提前 `return`（`stream.py:199-211`），不会走到 `:214`。所以"Agent 开始/完成"日志对是"成功完成"语义（⚠️ 阅读时的语义观察：失败轮没有 after_agent）。

### 7.8.2 工具调用审计（P2-3）

审计是中间件的"重头戏"：把每次工具调用落库成一行 `ToolCallAudit`。难点是"before 与 after 配对"——用 `ContextVar` 隔离每个请求的暂存队列：

```python
# app/ai_service/agent_middleware.py:106-120（节选）
# 每个请求的工具调用暂存队列（before_tool 入队、after_tool 出队配对成一行）。
# 用 contextvar 隔离并发请求；default=None 避免并发请求共享同一 deque。
_tool_pending: ContextVar[Optional[deque]] = ContextVar("tool_audit_pending", default=None)

async def _audit_before_tool(context: dict) -> None:
    pending = _tool_pending.get()
    if pending is None:
        pending = deque()
        _tool_pending.set(pending)
    pending.append({
        "tool_name": context.get("tool_name", "unknown"),
        "params_json": (context.get("input") or "")[:500],
    })
```

`after_tool` 时 `popleft` 取回入参，凑齐一行（`:123-142`）：

```python
row = {
    "user_id": trace_ctx.get("user_id") or "",
    "session_id": trace_ctx.get("session_id"),
    "request_id": trace_ctx.get("request_id"),
    "tool_name": start.get("tool_name") or context.get("tool_name", "unknown"),
    "params_json": start.get("params_json") or "",
    "result_preview": (context.get("output") or "")[:500],
    "latency_ms": context.get("duration_ms"),
    "success": context.get("success", True),
}
try:
    spawn_background_task(_write_audit(row), name="tool_audit_write")
except Exception as e:
    logger.warning(f"工具审计任务创建失败: {e}")
```

设计点：
- **`ContextVar` 而不是全局 deque**：`default=None` + 请求内懒创建——并发请求各自隔离（注释原文）；如果用模块级全局 deque，两个并发请求的工具调用会串配对。
- **pairing 用 FIFO（`popleft`）**：正常情况下工具调用是严格串行的，FIFO 配对成立。
- **写库 fire-and-forget**：`_write_audit`（`:145-155`）延迟导入 `async_session_factory` 与 `ToolCallAudit`（避免循环依赖），经 `spawn_background_task` 异步执行，失败只 `logger.warning`——审计是旁路，不影响对话。
- **上下文取自 trace**：`get_trace_context()`（`app/core/model_trace.py:60-62`）提供 `user_id / session_id / request_id`，与模型调用 trace 共用一套请求级上下文（ContextVar）。

### 7.8.3 它拦截了什么（以及没拦截什么）

这是最容易被误读的地方——**中间件不"拦截"任何东西**：

| 问题 | 答案 |
| :--- | :--- |
| 超时是中间件做的吗？ | 否。超时在 `stream.py:106` 的 `asyncio.timeout(timeout)`，中间件只是"看着超时发生"（且失败轮连 after_agent 都不触发）。 |
| 取消（cancel）是中间件做的吗？ | 否。取消在 `chat_graph.stream_chat_graph` 的 finally（`chat_graph.py:175-182`）与 `stream.py` 的提前 return。 |
| 能阻断工具调用吗？ | 不能。钩子返回值被忽略（`trigger` 不读回调结果），没有 veto 机制。 |
| 它做了什么？ | 日志（Agent/工具的开始完成与耗时）、工具审计落库（入参/出参/耗时/成功与否）。纯观察。 |

如果将来需要"危险工具审批"之类的能力，需要把 `trigger` 改成可返回"允许/拒绝"的语义——当前架构没有这个口子。

### 7.8.4 与 LangChain 回调机制的关系

项目里有两套并行的观测机制，各管一段：
1. **中间件（本模块）**：事件层，由 `stream.py` 手工在 `astream_events` 循环的对应分支触发，覆盖"Agent/工具"粒度，产出日志与审计表。
2. **模型级 callbacks**：`app/utils/factory.py` 创建每个 Chat 模型时挂 `callbacks=[TRACE_CALLBACK]`（classifier/vision/plan 模型都有），覆盖"单次模型调用"粒度，供模型 trace / 成本账单使用（`app/core/model_trace.py`）。

为什么不用 LangChain 原生的 callback handler 全包？工具审计需要"before/after 配对 + 用户/会话上下文 + 落库"，在事件循环里显式触发更直接可控；而模型级统计有现成的 callback 口子就顺手用了。两套机制共存不是重复，是粒度不同、消费方不同。

### 7.8.5 知识点

钩子/观察者模式（注册表 + trigger）；`ContextVar` 做请求级隔离（async 场景下替代 threading.local）；`collections.deque` 做 FIFO 配对；fire-and-forget 的受控实现（`spawn_background_task` 的引用持有 / 并发上限 / 异常记录）；"观测组件不参与决策"的边界纪律。

---

## 7.9 实战调试案例

> 前两个案例是"同一场事故的两半"：**分类器被引用卡片污染**把请求推进 Plan 路径，**synthesize 的多级截断**让 Plan 路径的答案只剩开头。第三个案例讲工具循环与修复轮的边界。全程只读代码，不修改任何源码。

### 案例一：三处截断——长笔记总结只覆盖开头

**现象**：用户引用一篇长笔记（几千字）让 AI"总结要点"，AI 的回答只覆盖笔记开头部分，后面内容像没看到一样；换一篇短笔记就正常。

**根因**：`plan_execute_agent.py` 里一组"嵌套截断"，长内容从步骤输出到最终回答要连闯数关，每一关都被砍一刀：

```mermaid
flowchart LR
    A["步骤 Agent 完整输出<br/>例：3200 字笔记内容/总结"] -->|"step.result = accumulated[:500]<br/>plan_execute_agent.py:431（或 :457）"| B["500 字"]
    B -->|"result_text[:300]<br/>plan_execute_agent.py:622"| C["300 字"]
    C --> D["Synthesize 模型<br/>实际只见开头约 300 字"]
    D --> E["最终回答只覆盖开头"]
```

任务点名的三处（精确行号）：

1. **`plan_execute_agent.py:431`**（工具步骤）/ **`:457`**（无工具步骤）：`step.result = accumulated[:500]`。步骤 Agent 无论生成多少内容，落库只留前 500 字符。
2. **`plan_execute_agent.py:622`**：综合 prompt 组装 `f"步骤 {step.step}（{step.action}）：{result_text[:300]}"`——上一关剩下的 500 字符又被砍到 300。
3. **`plan_execute_agent.py:626`**：`prompt_template.replace("{user_message}", user_message[:500])`——用户原始问题也被截到 500 字符（长指令的后半段合成阶段看不到）。

还有三处同族截断会加重问题：**`:324`** 依赖结果注入下游步骤时 `[:500]`（长内容在步骤间传递也丢尾）；**`:677` / `:708`** 合成用的 `SystemMessage(content=system_prompt[:2000])`——`prompts/main_prompt.txt` 本身 3666 字符（实测 `len()` 计数），加上 `chat.py:509-515` 追加的 RAG `<reference>` 块更超——意味着**合成阶段只看到主提示词的前半段，RAG 上下文完全不可见**；**`:814`** 反思阶段核对事实用的步骤摘要同样是 `[:300]`，所以**批判模型看到的材料也是被截断的**——它只能校验"回答与被截断的材料是否一致"，无法发现"材料尾巴缺失"。

**影响面**：只有 Plan 路径有此问题。ReAct 路径的最终回答直接由主模型输出，不经过"步骤结果 → 综合 prompt"的中转（但 ReAct 的 L2 修复 prompt 里 `user_message[:500]`、`full_response[:4000]`——`chat_route.py:188-190`——是另一处独立截断）。

**实测记录**：这不是推演。`app/utils/message_utils.py:8-10` 的模块注释记录了事故现场——"用户问「请总结提炼这篇笔记的要点」（12 字），引用的笔记正文第 4516 字符处有「步骤」二字……最终回答受 synthesize 阶段截断限制只剩开头一段"。即：**用户 12 个字的请求，因为卡片正文里一个"步骤"关键词，被推入 Plan 路径，然后被 :622 的 300 字符截断限制了回答**。

**排查手法**（照这个顺序看）：
1. 看日志的 `查询分类 [L1 规则]` 行（`query_classifier.py:87-90`）——确认是否误入 Plan；
2. 看 `查询路由: complexity=complex, route=plan_execute`（`chat_graph.py:72-75`）；
3. 看是否有 `plan_start` 事件（前端先出现计划卡片就是 Plan 路径）；
4. 对步骤结果打点：`_execute_step` 的 `step.result` 长度、合成 prompt 的 `step_results_text` 长度——两个数字会直接暴露截断层级（>500 的步骤输出在 `:622` 后一定只剩 300）。

**修复方向（思路，非现有实现）**：把"截断预算"与任务类型挂钩（长文档总结需要更大的材料窗口）；或对材料型步骤结果先做摘要再注入（"摘要不丢信息、截断丢信息"）；或让 Synthesize 阶段持有步骤原始结果的引用、只注入索引。同时注意 `:677/:708` 的 `system_prompt[:2000]` 需要重新评估——它的本意是防 prompt 膨胀，但 3666 字符的主提示词它根本装不下。

**从这个 bug 能学到什么**：截断是 token 预算的必要手段，但**分散在多层的截断会形成"漏斗效应"**——每层单独看都合理（500/300 都是够用的直觉值），叠加后 3200 → 300 就不是直觉值了。工程上应把"内容预算"做成显式的、集中配置的一环，而不是散落在各处的魔法数字。

### 案例二：引用卡片污染分类器——12 字问题被判"复杂"

**现象**：问一个很短的问题（如"请总结提炼这篇笔记的要点"），却看到前端弹出"执行计划"卡片、回答被 Plan 路径的截断限制（案例一）。不带引用卡片重问同一句话，一切正常。

**根因链路**：
1. 前端"引用笔记"功能会把卡片正文（整篇笔记内容，可能上万字）拼接在用户问题之后一起发给后端（格式细节见 `app/utils/message_utils.py:5-7` 注释与 `front/src/hooks/useChatComposer.ts`）；
2. `QueryClassifier.classify` 拿到的是完整消息（问题 + 卡片正文）；
3. L1 复杂规则里 `rule_complex_keywords` 包含 `"步骤"`、`"方案"`、`"计划"`、`"策略"` 这类**日常词**（`config/agent.yaml:54-58`）——它们出现在一篇技术笔记的正文里几乎是必然的；
4. `pattern.search(msg)` 命中 → `complex`（confidence 1.0，毫不犹豫）→ `decide_route` → Plan-Execute；
5. 随后撞上案例一的截断，回答只剩开头。

实测指针：那篇笔记的「步骤」二字出现在**第 4516 字符处**（`message_utils.py:9`）——也就是说，只要卡片超过 4.5K 字且正文含这些高频词，误判概率趋近 100%。

**修复**：`classify()` 开头先 `extract_user_intent(user_message) or user_message`（`query_classifier.py:76-82`），把卡片块剥掉只按用户真实输入分类；剥完为空的（只发卡片没写问题）回退完整消息保持原行为。

**为什么修复要放在分类器而不是别处**：`message_utils.py:12-13` 界定了边界——只有"按用户真实意图判断"的场景该剥；RAG 检索与 Agent 执行**需要**完整消息（卡片正文是给 Agent 的上下文）。所以修复点在 `classify()` 内部，而不是在 `chat.py` 入库前统一清洗（那样会破坏 Agent 对卡片的可见性）。全仓 grep 确认 `extract_user_intent` 只有分类器一个调用点，边界保持得很干净。

**为什么关键词规则如此脆弱**：L1 规则的设计前提是"关键词出现 = 意图出现"，但用户引用的**内容**不是用户的**措辞**。任何"关键词命中"式规则都要问一句："这段文本是用户说的话，还是用户贴的数据？"——分类器现在明确只信"用户说的话"。

**遗留观察**（⚠️ 静态读码）：卡片正文虽然不参与分类，但只要路由进了 Plan 路径，`user_message[:500]`（`:626`）等截断依然作用于含卡片的完整消息——用户问题排在前面所以通常安全，但"问题很长 + 卡片很大"的组合仍有隐患。

### 案例三：工具调用循环与 L2 修复的边界

**现象**：用户收到"抱歉，我在处理这个问题时遇到了困难（工具调用循环），请尝试换一种方式提问。"

**复盘**：
1. 模型进入"只调工具、不产出文本"的状态（比如反复搜索同一个词、参数不变）；
2. `stream.py:132-142` 的计数器连续累计：每次 `on_tool_start` +1、有任何文本产出就归零（`:126`）；超过 `max_consecutive_tool_calls=6`（`config/agent.yaml:10`）→ 立即发 `error` 并 `return`；
3. 该 error 被 `chat_route.react_events` 的 L2 层拦截（不在 `no_retry_tools` 里，且 `l2_repair.enable=true`）→ 发 `reflection: repairing` → `build_repair_note` 把"上次失败/最多再试 1 次"的回灌指令追加到用户消息 → 重跑一轮；
4. 重跑仍循环 → `attempt >= max_repairs`（硬顶 1）→ error 透传前端 → `chat.py` 不保存回复、不发 `done`。

**为什么这样分层是合理的**：prompt 第 5 条（"工具调用总次数不应超过 3 次"）是"教育"，`max_consecutive_tool_calls` 是"刹车"，L2 修复是"给一次改正机会"，`no_retry_tools` 是"防副作用放大"。四道闸门各管一段：教育防大部分、刹车兜所有、修复救少数、白名单保安全。

**排查手法**：日志搜 `Agent 循环检测: 连续`（`stream.py:135-137`）与 `L2 修复: ReAct 执行失败`（`chat_route.py:161`）；若 `no_retry_tools` 命中会打印"L2 修复跳过"警告（`:151`）。指标文件 `logs/reflection_metrics.jsonl` 里 `l2_repair_triggered/l2_repair_success` 可直接统计修复轮成功率。

---

## 本章知识点速查表

| 知识点 | 在本项目哪里 | 一句话解释 |
| :--- | :--- | :--- |
| LangGraph `StateGraph` | `chat_graph.py:110-124` | 用图编排"分类 → 条件分支 → 执行" |
| `TypedDict` 状态 | `chat_graph.py:29-34` | 图状态（dict 语义 + 类型提示），节点返回部分更新 |
| `add_conditional_edges` | `chat_graph.py:115-119` | 条件边：函数返回值映射到目标节点 |
| `compile()` 单例 | `chat_graph.py:101-124` | 模块级编译一次，幂等复用 |
| `recursion_limit` | `agent_runner.py:149-152` | 图执行步数上限（节点步数，非循环数）× 3 换算 |
| checkpointer | 全仓无 | 本项目不用；状态生命周期 = 单次请求 |
| 事件总线（asyncio.Queue） | `chat_graph.py:141`、`plan_execute_agent.py:496` | 节点不能 yield 事件 → 队列旁路，主协程消费 |
| 哨兵模式 | `chat_graph.py:162/170`、`plan_execute_agent.py:497` | `None`/`"DONE"` 标记流结束 |
| `astream_events(v2)` | `stream.py:107-111` | 观测 LangChain Agent 内部细粒度事件 |
| `create_agent`（LC 1.3+） | `agent.py:43-50` | 标准 Agent 构造，内部模型↔工具循环图 |
| `ToolMessage` | `stream.py:47-57` | 工具结果的包装对象；`data.output` 需取 `.content` |
| 工具循环三层刹车 | `stream.py:132-142`、`agent_runner.py:149`、`main_prompt.txt:40` | 事件计数 / 递归上限 / prompt 软约束 |
| L1 规则 + L2 LLM 分类 | `query_classifier.py:110-211` | 先便宜规则、拿不准才花钱调 LLM |
| `extract_user_intent` | `message_utils.py:28-57` | 剥引用卡片/模板，只按用户真实输入判意图 |
| 拓扑分批 | `plan_execute_agent.py:207-234` | Kahn 式分批，批内并行、批间串行，环依赖兜底 |
| `asyncio.gather(return_exceptions=True)` | `plan_execute_agent.py:531` | 等全部并行步骤收尾且不让异常炸穿 |
| `asyncio.timeout` 分层预算 | 30/180/60/300 四个值 | plan/step/synth/total 各级独立超时 |
| 代码级去重 | `plan_execute_agent.py:550-587` | 归一化后"完全相同/包含"去重，卡在合成前 |
| 截断（truncation） | `plan_execute_agent.py:431/457/622/626/677/708` | token 预算手段，多层叠加是 bug 温床 |
| Reflection fail-safe | `reflection.py:10-11`、`32-61`、`119-130` | 批判异常一律 passed=True，绝不阻塞回答 |
| LLM-as-a-judge | `reflection_critique.txt` | 5 个评判维度 + 严格 JSON 输出 |
| L2 修复轮 | `chat_route.py:99-164`、`plan_execute_agent.py:353-429` | 拦 error → 回灌原因 → 定向重试 1 次 |
| `no_retry_tools` | `agent.yaml:39-40` | 有副作用工具（send_email）不自动重试 |
| SSE 格式 | `chat.py:627` | `data: {json}\n\n` + `text/event-stream` |
| `tool_file` 旁路 | `stream.py:31-62` | 从工具原始返回值解析 JSON，前端渲染下载卡片 |
| `stream_done` vs `done` | `stream.py:217`、`chat.py:657` | 内账事件 vs 用户可见完成事件 |
| 多模态 content blocks | `multimodal_processor.py:280-322` | `image_url` + data URI base64 |
| 视频抽帧 | `multimodal_processor.py:216-222` | ffmpeg `fps` 滤镜均匀采样 N 帧 |
| `asyncio.to_thread` | `multimodal_processor.py:356` | CPU 密集（压缩/抽帧）移出事件循环 |
| 附件 × 深度思考互斥 | `chat.py:213-214` | 视觉模型不支持思考 + 首 token >60s 必超时 |
| 生命周期钩子 | `agent_middleware.py:20-64` | before/after × agent/tool，钩子异常吞掉 |
| `ContextVar` 请求隔离 | `agent_middleware.py:108` | 工具审计暂存队列的并发隔离 |
| 工具审计落库 | `agent_middleware.py:123-155` | 配对成行 → fire-and-forget 写 `ToolCallAudit` |
| 受控后台任务 | `task_runner.py` | 持有引用 + 并发上限 50 + 异常记录 |
| LangChain `@tool` 与工具注册 | `agent_tools.py` / `tool_registry.py`（详见第 8 章） | 工具的 `@tool` 定义、分组注册与 MCP 动态接入 |
| `asyncio.wait_for` | `chat.py:201` / `chat.py:559` | 等待初始化信号，带超时降级 |
| Pydantic vs TypedDict | `chat.py` 请求体用 Pydantic；`ChatState` 用 TypedDict | 入口校验（严格）vs 图状态（部分更新、零开销） |

---

## 自测题（8 题）

**Q1. 一次对话请求从 HTTP 进入后，到"决定走 ReAct 还是 Plan-Execute"，中间经过哪些组件？各自做了什么？**

答案要点：`POST /api/chat/query`（`chat.py:120`）→ 选模型（附件→vision / 思考→thinking / 默认→main，`chat.py:207-228`）→ RAG+记忆压缩并行 → 组装 system_prompt（main_prompt + RAG + 引用笔记）→ 构建 `ChatRouteContext` → `stream_chat_graph` 启动 StateGraph → `classify_node` 构造 `QueryClassifier` 分类 → `route_after_classify` 调纯函数 `decide_route`：`complex 且 plan_model 可用` → plan，否则 react。

**Q2. L1 规则的判定顺序是什么？什么时候走到 L2？L2 失败怎么降级？**

答案要点：顺序是"先复杂（复杂关键词/长文本+多问号/≥3 工具词/条件分支）→ 再简单（简单模式/短消息无工具意图/单步工具操作）→ 都不中记 `uncertain`"。`classify()` 见 `uncertain` 且 `llm_enabled 且 llm_model` 非空 → L2（prompt `classify_complexity`，`msg[:500]`，JSON 剥围栏解析）。L2 异常 → `simple, confidence 0.5`（`llm_fallback`）；L2 不可用 → `simple, no_llm_default`（`query_classifier.py:94-108`）。降级方向永远是"便宜的 ReAct"。

**Q3. `classify()` 为什么要先调用 `extract_user_intent`？不剥会发生什么？为什么修复只放在分类器里？**

答案要点：前端把引用笔记卡片正文拼在用户问题后一起入库；卡片正文里出现"步骤/方案/计划"等词会命中 `rule_complex_keywords` 造成误判（实测：12 字问题因卡片第 4516 字符处"步骤"二字被判复杂）。剥掉后只按用户真实输入判定；剥完为空则回退完整消息。修复只放分类器是因为：检索/RAG 与 Agent 执行仍需完整消息（卡片是给 Agent 的上下文），`message_utils.py:12-13` 明确了这条边界。

**Q4. ReAct 路径的防死循环有几道闸门？分别在哪实现、触发后果是什么？**

答案要点：四道——① prompt 软约束（`main_prompt.txt:40`"总次数不超过 3 次"）；② `max_consecutive_tool_calls=6` 事件层计数（`stream.py:132-142`，任何文本产出归零，超限发 error 并 return）；③ `recursion_limit = max_iterations(10)×3=30`（`agent_runner.py:149-152` 传 config，框架超限抛异常 → 转 error）；④ L2 修复轮（`chat_route.py:99-164`，失败拦截后最多补一次）+ `no_retry_tools` 防副作用重试。

**Q5. Plan-and-Execute 三个阶段各自的输入、输出与超时是什么？`plan_fallback` 怎么工作？**

答案要点：Plan——输入 user_message[:1000]+工具清单+附件名摘要，输出 `ExecutionPlan`（goal + PlanStep 列表），`plan_timeout=30`，失败抛 `ValueError`；Execute——按 `_topological_batches` 分批，每步一个 ReAct Agent 或纯 LLM，`step_timeout=180`，结果写 `step.result`（截 [:500]）；Synthesize——去重+截断后拼 prompt，`synthesize_timeout=60`，流式输出（反思路径则缓冲+批判+修正）。`plan_fallback`：`_generate_plan` 失败 → `execute_plan_agent` yield `plan_fallback` 并 return → `plan_events` 收到后内联跑 `react_events(fallback_timeout=60)`（`chat_route.py:259-265`）。

**Q6. 为什么"长笔记总结只覆盖开头"？请列出至少三处截断及其行号。**

答案要点：步骤输出 → `step.result=accumulated[:500]`（`plan_execute_agent.py:431`/`:457`）→ 综合 prompt 注入 `result_text[:300]`（`:622`）→ 合成模型只见开头 300 字符。附带：`user_message[:500]`（`:626`）截用户问题、`system_prompt[:2000]`（`:708`）截主提示词（而 main_prompt 有 3666 字符）、依赖注入 `[:500]`（`:324`）、反思核对材料同样 `[:300]`（`:814`，导致批判模型无法发现缺失）。

**Q7. Reflection 为什么强调 fail-safe？Plan 与 ReAct 两条路径的接入方式有何本质差异？**

答案要点：反思是"增强不是关卡"，任何解析失败/超时/异常一律 `passed=True`（`reflection.py:10-11, 49-61, 125-130`），保证绝不阻塞回答。差异的本质是"草稿是否已流给用户"：Plan 路径草稿先缓冲（用户看不到），修正版**替换**草稿后一次性流出；ReAct 路径草稿已流式流出，修正版只能作为**第二段 response 续接**，修正失败保留初版。其余差异见 7.5.6 总表（批判材料/模型/预算检查/开关）。

**Q8. SSE 事件流里 `thinking` / `response` / `tool_*` / `plan_*` / `reflection` / `error` / `done` 各自意味着什么？两条路径转发的事件有何区别？**

答案要点：`thinking` 思考/阶段提示；`response` 逐 token 正文；`tool_start/tool_end` 工具进度（`tool_end` 可带 `error: true`）；`tool_file` PPT/TTS 文件产出（前端下载卡片）；`plan_*` 计划生命周期（start/step/step_start/step_end/synthesize/complete/fallback）；`reflection` 反思状态（checking/refining/repairing/空=清除）；`error` 终止事件（error 后不发 done、不保存回复）；`done` 由路由层在正常结束时发出（含 session_id 与 RAG sources）。区别：ReAct 转发 response/tool_*/thinking/reflection/error；Plan 转发 plan_*/tool_*/reflection/response/error，**不转发 thinking**；两者都不转发内部的 `stream_done`。

---

（全章完。建议配合源码按 7.0 的决策流图走读一遍：`chat.py → chat_graph.py → chat_route.py → query_classifier.py → agent_runner.py → stream.py → plan_execute_agent.py → reflection.py`。）

---

➡️ 上一章：**[第 6 章 业务服务层](06-业务服务层.md)** ｜ 下一章：**[第 8 章 工具系统与 MCP](08-工具系统与MCP.md)**
