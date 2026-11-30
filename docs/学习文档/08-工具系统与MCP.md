# 第 8 章 工具系统与 MCP

> **本章导读**
> - 搞清 LangChain 的 `@tool` 装饰器到底做了什么：一个普通 Python 函数是**怎么**变成 LLM 能调用的工具的（name / description / args_schema 三要素的来源）
> - 逐个吃透 15 个内置工具：输入、返回、调了哪个 service、错误怎么兜、有没有副作用
> - 看懂「工具组 + 关键词路由 + 全量兜底」这套**按需加载**机制的设计权衡（上下文窗口 vs 幻觉率）
> - 理解 MCP（Model Context Protocol）是什么、stdio 子进程怎么拉起、`langchain-mcp-adapters` 怎么用、失败怎么降级
> - 掌握 SSRF 防护、工具审计落库、邮件限流三套安全护栏的实现细节
> - 拿到一份「新增一个工具要改哪些地方」的完整 checklist
>
> Agent 如何循环调用工具、中间件钩子如何触发，属第 7 章（Agent 编排）内容，本章只讲"工具"这一侧；被工具调用的业务 service（note_service / email_service / ppt_service）内部实现属第 6 章。

---

## 8.1 工具全景：一张表看清 15 个内置工具

先给全景表，读完本章回头再看它，应该每一列都能说出"为什么"。

| # | 工具名 | 一句话作用 | LLM 需填参数 | 返回结构 | 副作用 | 所属组 | 默认加载 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `what_time_is_now` | 获取当前日期时间 | 无 | `YYYY-MM-DD HH:MM:SS` 纯文本 | 无 | base | ✅ |
| 2 | `get_user_info_tools` | 当前用户基本信息 | 无 | 用户名/邮箱/ID 三行文本 | 无（只读库 + 进程内缓存） | base | ✅ |
| 3 | `search_notes_tool` | 语义搜索笔记 | `query`, `top_k=5` | `[分数] ID:xx \| 标题` + 200 字摘要，多篇用 `---` 分隔 | 无 | note_read | ✅ |
| 4 | `get_note_content_tool` | 取单篇笔记完整内容 | `note_id` | Markdown：标题 + 元信息头 + 全文（上限 5 万字符） | 无 | note_read | ✅ |
| 5 | `get_note_stats_tool` | 笔记分类统计 | 无 | `- 分类: N 篇` 多行文本 | 无 | note_read | ✅ |
| 6 | `get_related_notes_tool` | 关联笔记推荐 | `note_title`, `top_k=3` | 带分数的标题列表 | 无 | note_read | ✅ |
| 7 | `create_note_tool` | 创建新笔记 | `title`, `content`, `tags`, `category` | 成功文本（含新笔记 ID） | ✅ 写库 | note_write | ✅ |
| 8 | `update_note_tool` | 更新已有笔记 | `note_id` + 3 个可选字段 + `category` | 成功文本 | ✅ 写库 | note_write | ✅ |
| 9 | `get_today_reviews_tool` | 今日待回顾列表 | 无 | `今日待回顾 (N 篇)` + 标题列表 | 无 | review | ✅ |
| 10 | `mark_reviewed_tool` | 标记回顾完成 | `review_id: int` | 下次回顾日期文本 | ✅ 写库（推进艾宾浩斯间隔） | review | ✅ |
| 11 | `send_email` | 发邮件（md/pdf/text） | `to`, `subject`, `body`, `format="md"` | 成功/失败提示文本 | ✅✅ 外发不可撤销 | email | ✅ |
| 12 | `generate_ppt_tool` | 笔记生成讲解 PPT | `note_ids`(逗号分隔), `title`, `style`, `template_id` | JSON（file_id/download_url/slide_count/title） | ✅ 落盘 .pptx | ppt | ❌ 关键词触发 |
| 13 | `translate_text` | DeepL 翻译 | `text`, `target_lang`, `source_lang` | 译文纯文本 | 无（调外部 API） | translate | ❌ 关键词触发 |
| 14 | `wolfram_calculate` | Wolfram 精确计算 | `query` | 纯文本计算结果 | 无（调外部 API） | compute | ❌ 关键词触发 |
| 15 | `text_to_speech` | 文本转语音 MP3 | `text`, `voice` | JSON（file_id/audio_url/duration_estimate） | ✅ 落盘 .mp3 | tts | ❌ 关键词触发 |
| — | MCP 动态工具（运行时注册） | 联网搜索 / 网页抓取 | 由 MCP server 定义 | 由 MCP server 定义 | 视工具而定（外呼） | mcp | ✅（启用时） |

> 表里"默认加载"的含义见 8.5 / 8.6：`default_groups` 当前配置为 `base + note_read + note_write + review + email + mcp`（`config/agent.yaml:172-178`），后 4 个组（ppt / translate / compute / tts）靠关键词命中才追加。

一个容易被忽略的事实：`app/ai_service/agent_tools.py:1-17` 的模块 docstring 仍写着"12 个异步工具"并只列了 12 个——`translate_text`、`wolfram_calculate`、`text_to_speech` 是后加的（见 `app/ai_service/agent_tools.py:675-679` 的注释），docstring 没同步更新。真实数量以 `all_tools` 字典（`app/ai_service/agent_tools.py:661-680`）为准：**15 个**。这种"注释腐化"在改代码时很常见，本章所有结论以代码为准。

---

## 8.2 从 Python 函数到 LLM 工具：@tool 装饰器机制

### 8.2.1 三要素：name / description / args_schema

LLM 选工具靠的是什么？把工具暴露给模型时，每个工具会被序列化成一段 JSON（OpenAI function calling 格式）：

```json
{
  "type": "function",
  "function": {
    "name": "search_notes_tool",
    "description": "语义搜索用户的笔记\n\n注意：返回的笔记内容仅为摘要（前 200 字符）……",
    "parameters": {          // ← 由 args_schema 生成的 JSON Schema
      "type": "object",
      "properties": {
        "query": {"type": "string", "title": "Query"},
        "top_k": {"type": "integer", "title": "Top K", "default": 5}
      },
      "required": ["query"]
    }
  }
}
```

这三样东西在 LangChain 里的来源（对照 langchain-core 1.6.9 的实现在 `.venv/Lib/site-packages/langchain_core/tools/`）：

| 要素 | 裸 @tool 的来源 | 本项目的位置 |
| :--- | :--- | :--- |
| `name` | `func.__name__` | 如 `search_notes_tool`，同时也是注册表里的唯一键 |
| `description` | `inspect.getdoc(func)`——**整个 docstring** | `app/ai_service/agent_tools.py:214-223` |
| `args_schema` | 从函数签名 + 类型注解自动推断的 Pydantic 模型 | `query: str, top_k: int = 5` → `{query: str, top_k: int = 5}` |

关键实现是 `create_schema_from_function`（`langchain_core/tools/base.py:263`）：

```python
# langchain_core/tools/base.py:292-304（节选）
sig = inspect.signature(func)
...
# https://docs.pydantic.dev/latest/usage/validation_decorator/
with warnings.catch_warnings():
    # We are using deprecated functionality here.
    warnings.simplefilter("ignore", category=PydanticDeprecationWarning)
    validated = validate_arguments(func, config=_SchemaConfig)
```

**在干什么**：用 Pydantic 的 `validate_arguments` 把函数签名"编译"成一个 Pydantic 模型。`query: str` 没有默认值 → required；`top_k: int = 5` 有默认值 → optional + default。最后 `_create_subset_model`（`langchain_core/tools/base.py:362`）裁掉 `run_manager`、`callbacks` 这类框架内部参数（`FILTERED_ARGS`，`langchain_core/tools/base.py:74`）。

**为什么这么写**：Pydantic 模型自带 `model_json_schema()`，一份 schema 同时用于两件事——① 序列化成 JSON Schema 给模型看；② 模型吐回的参数字典先经 Pydantic **校验和类型转换**（字符串 `"5"` 会转成 int `5`），校验失败则报错给模型让它重试。一举两得，不用手写 JSON Schema。

**换个写法会怎样**：如果手写 `args_schema=` 显式传入一个 `BaseModel`（`@tool(args_schema=MyArgs)`），推断环节被跳过，控制力更强（可以写 `Field(description=...)`、`ge/le` 约束）；代价是每个工具多一个类。本项目选择依赖注解推断，靠类型注解 + docstring 表达。

### 8.2.2 docstring 解析的开关：Args 段落其实没进 schema

一个很多人会搞错的细节。`_infer_arg_descriptions`（`langchain_core/tools/base.py:170-201`）：

```python
# langchain_core/tools/base.py:187-193（节选）
if parse_docstring:
    description, arg_descriptions = _parse_python_function_docstring(
        fn, annotations, error_on_invalid_docstring=error_on_invalid_docstring
    )
else:
    description = inspect.getdoc(fn) or ""
    arg_descriptions = {}
```

本项目全部使用**裸装饰器** `@tool`（没有括号），`parse_docstring` 默认 `False`。因此：

- docstring **整段**（包括 `Args:` 段落）成为工具的 `description`，模型能看到；
- 逐参数描述**没有**注入到 `parameters.properties` 里（`arg_descriptions = {}`），除非用 `Annotated[str, "描述"]` 这类注解；
- `@tool(parse_docstring=True)` 才会把 Google 风格 docstring 的 `Args:` 拆成每个参数的 description。

所以本项目的写作策略是：**把关键约束写进 docstring 正文**，而不是指望参数级描述。比如 `search_notes_tool` 的 docstring 说"返回的笔记内容仅为摘要（前 200 字符）。若需要单篇笔记的完整内容……请先搜索获取 note_id，再调用 get_note_content_tool"（`app/ai_service/agent_tools.py:216-218`）——这句是给模型的操作指引，不是给开发者看的文档。

### 8.2.3 docstring 即提示词：逐个看写法

工具选择完全是"提示词工程"的结果：模型看不到函数体，只能看到 name + description + 参数 schema。项目里的 docstring 有几种典型手法：

**① 声明适用场景与反例**（`app/ai_service/agent_tools.py:77-85`）：

```python
@tool
async def translate_text(text: str, target_lang: str, source_lang: str = "") -> str:
    """使用 DeepL 将文本翻译为目标语言（质量优于 LLM 原生翻译，术语一致）。
    适用场景：用户要求「翻译 / 翻译成 XX 语言」，尤其是长文、论文摘要、术语密集文本。
    ...
    """
```

"质量优于 LLM 原生翻译"是在暗示模型：不要自己顺手翻译，要调工具。这是和 LLM 的"惰性"（能自己答就自己答）做斗争。

**② 强制调用语气，对抗"假装做了"**（`app/ai_service/agent_tools.py:490-495`）：

```python
"""发送邮件。这是唯一能真正把邮件发送出去的工具：当用户要求将笔记发送到邮箱时，必须调用本工具完成发送，
不得仅用文字回复代替。...
收件人确定规则：用户在对话中明确给出的目标邮箱地址优先（可以发送给任何人的邮箱）；
用户未给出地址时，先通过 get_user_info_tools 获取用户本人绑定邮箱作为收件人；
仍无邮箱则询问用户。无论哪种情况，发送前必须与用户确认收件人地址。
"""
```

"唯一""必须""不得"这些词直接对应 prompt 里反复强调的"严禁虚构工具调用结果"（`prompts/main_prompt.txt:44`）。LLM 常见的失败模式是回复"已帮您发送"而根本没调工具——docstring 是最后一道防线，`prompts/main_prompt.txt:64-93` 是更详细的一道（第 7 条：确认只是授权，不等于发送本身）。

**③ 明确禁止调用**（`app/ai_service/agent_tools.py:610-612`）：

```python
"""...**重要**：text 必须是【要朗读的完整内容】（如笔记全文或完整段落），不要只传标题、
篇目名或几个词——否则生成的语音只有一两秒，用户无法收听。
如果用户未提供具体内容且未引用任何笔记（如仅说"朗读一下"），【不要调用本工具】，
应回复用户请其指定要朗读的笔记或内容。
```

"不要调用本工具"是少见的写法，但它解决的是真实问题：工具参数 schema 只会说 `text: str`，模型很容易传个标题就调了，产出一两秒的废音频。负面示例 + 前置条件比正面描述更能约束行为。

**④ 声明调用链依赖**（`app/ai_service/agent_tools.py:242-246`）：

```python
"""获取单篇笔记的完整内容（Markdown，含标题、分类/标签元信息和全部正文）。
发送邮件、导出等需要完整内容的场景，必须先用 search_notes_tool 搜索
目标笔记获取 note_id，再调用本工具获取完整内容。
注意：search_notes_tool 只返回 200 字符摘要，不得直接用作邮件正文。
"""
```

工具之间通过 docstring 互相"引用"，形成多步调用流程。这是 Agent 工具设计的通用技巧：**把工作流写进工具描述**，而不是只写在系统提示词里（系统提示词会随版本漂移，工具描述跟工具同生命周期）。

**⑤ 规定输出礼仪**（`app/ai_service/agent_tools.py:571-572`）：

```python
"""...注意：生成成功后只需简短告知用户"PPT 已生成，点击下载卡片即可下载"，
不要重复输出 PPT 的大纲或详细内容。
"""
```

这与 `prompts/main_prompt.txt:43` 的第 7 条一致。工具返回的是 JSON，前端卡片已能展示下载入口，模型再复述一遍内容纯属浪费 token。

> ⚠️ 注意 docstring 是双刃剑：它既是给模型的"UI 文案"，也是给人看的维护文档。项目里 docstring 写得很长（`send_email` 的 description 有 13 行），每次请求都要占上下文——好在只在加载了该工具组时才出现。

### 8.2.4 闭包工具 vs 模块级工具

`agent_tools.py` 里有两类工具，这个划分很重要：

**模块级工具**（`app/ai_service/agent_tools.py:76-149`）：`translate_text`、`wolfram_calculate` 直接定义在模块顶层，**无用户上下文依赖**（翻译和计算不需要知道用户是谁），全局只有一个实例，可以被多个用户的请求共享。

**闭包工具**（`app/ai_service/agent_tools.py:186-659`）：其余 13 个都定义在工厂函数 `create_agent_tools(user_id, note_service, ...)` 内部，通过**闭包**捕获当前请求的 `user_id`、`db_session_factory`、各 service 实例。每次请求调一次工厂，得到一批"绑定好了当前用户"的独立工具实例。

```python
# app/ai_service/agent_tools.py:186-190（what_time_is_now 是闭包中最简单的）
@tool
async def what_time_is_now() -> str:
    """获取当前日期和时间，返回格式为 YYYY-MM-DD HH:MM:SS"""
    now = datetime.now()
    return now.strftime("%Y-%m-%d %H:%M:%S")
```

**为什么用闭包**：这是多租户 Agent 系统的核心安全问题——**权限隔离不能靠模型自觉**。如果工具是全局的、`user_id` 从参数传入，模型就可能被诱导传别人的 user_id（提示词注入），或者忘了传。闭包把 `user_id` 焊死在函数里，模型**没有能力**越权：

```python
# app/ai_service/agent_tools.py:259（user_id 是闭包变量，不在函数签名里）
note = await note_service.get_note(db, note_id, user_id)
```

**代价**：工具实例不能跨请求复用，也就不能预先注册进注册表（每个用户的实例不同）。这就是 `tool_registry.py` 只登记内置工具的**名字**、实例化仍然留在 `agent_tools` 里的原因（`app/ai_service/tool_registry.py:11-13` 的注释明说了这一点）。MCP 动态工具是全局无状态的 `Tool` 对象，注册表直接持对象。

**中间态**：`get_user_info_tools` 里有个用户信息延迟缓存（`app/ai_service/agent_tools.py:184`）：

```python
# 用户信息延迟缓存：首次调用 get_user_info_tools 时查询数据库，
# 后续调用命中缓存。始终初始化，避免 db_session_factory 为 None 时 nonlocal 引用报错
_user_cache = {"fetched": False, "user": None}
```

用可变 dict 而不是 `nonlocal` 变量，是为了在 `db_session_factory is None` 时也能安全写入（`app/ai_service/agent_tools.py:196-204`）。缓存的生命周期 = 一次请求的工具实例生命周期，天然隔离不同用户。

---

## 8.3 15 个内置工具逐个详解

### 8.3.1 what_time_is_now —— 最简单的工具

- **签名**：`async def what_time_is_now() -> str`（`app/ai_service/agent_tools.py:186-190`）
- **输入**：无参数。生成的 args_schema 是空对象 `{}`。
- **返回**：`datetime.now().strftime("%Y-%m-%d %H:%M:%S")` 纯文本。
- **调用 service**：无。
- **错误处理**：无（不可能失败）。
- **副作用**：无。
- **为什么需要它**：LLM 不知道"现在"是什么时候（训练数据有截止日期），而"今天待回顾""本周总结"这类请求需要时间锚点。时间由**服务器**提供而不是让模型猜，也保证时区一致（本地时间，非 UTC）。
- **知识点**：无参数工具是"感知类工具"的典型——给 Agent 补上模型天生缺失的环境信息。

### 8.3.2 get_user_info_tools —— 延迟加载 + 进程内缓存

- **签名**：`async def get_user_info_tools() -> str`（`app/ai_service/agent_tools.py:192-210`）
- **输入**：无参数。
- **返回**：三行文本 `用户名: xxx\n邮箱: xxx\n用户ID: xxx`；查询失败时 `当前用户 ID: {user_id}（用户信息获取失败）`。
- **调用 service**：直接用 SQLAlchemy 查 `User` 表（`app/ai_service/agent_tools.py:201-203`），没走 service 层——因为 user 是简单单表查询。
- **缓存**：首次调用查库存进 `_user_cache`，后续调用直接命中（见 8.2.4）。
- **错误处理**：找不到用户不抛异常，返回降级文案；`db_session_factory` 为空时 `fetched=True` 直接跳过查询。
- **副作用**：无（只读）。
- **为什么重要**：它是发邮件流程的第一步——用户没给收件人时，模型先调它拿到本人绑定邮箱（`prompts/main_prompt.txt:68-70`）。
- **知识点**：**请求级缓存**（request-scoped cache）。工具实例每次请求重建，所以缓存不会跨用户泄漏；换成模块级全局缓存就是安全事故。

### 8.3.3 search_notes_tool —— 返回格式是前端卡片的数据源（重点）

- **签名**：`async def search_notes_tool(query: str, top_k: int = 5) -> str`（`app/ai_service/agent_tools.py:212-237`）
- **输入**：`query`（搜索关键词，语义搜索，不要求字面匹配）、`top_k`（默认 5）。
- **内部调用**：`note_service.semantic_search(db, user_id, query, top_k)`（`app/ai_service/agent_tools.py:228`）——ChromaDB 向量检索 → MySQL 批量取笔记 → 按分数降序（`app/services/note_service.py:604-660`）。
- **返回结构**（核心）：

```python
# app/ai_service/agent_tools.py:233-237
output = []
for note, score in results:
    output.append(f"[{score:.2f}] ID:{note.id} | {note.title}\n{note.content[:200]}...")

return "\n\n---\n\n".join(output)
```

拼出的文本长这样：

```
[0.87] ID:3f2a... | Agent 与 LLM 的区别
Agent 是一套让 LLM 自主决策、调用工具、循环执行任务的系统，而 LLM 只是……

---

[0.81] ID:9c1d... | RAG 入门笔记
检索增强生成（RAG）通过外部知识库给模型补充上下文……
```

- **为什么是这个格式**：
  - `[分数]` 给模型一个"相关度"参考，方便它取舍；
  - `ID:xxx` 是**链路的关键**——后续 `get_note_content_tool` / `update_note_tool` 都需要 note_id，模型只能从这里拿到；
  - `标题` 让模型能向用户复述；
  - `content[:200]` 有意截断成摘要，防止 5 篇全文瞬间打爆上下文；
  - `---` 分隔符让多篇结果边界清晰，模型不容易把两篇记混。
- **错误处理**：`db_session_factory`/`note_service` 未初始化 → `"笔记服务未初始化"`；无结果 → `"未找到相关笔记"`。
- **副作用**：无。
- **前端卡片怎么依赖它**（完整链路，容易误解）：
  1. 工具返回上文的**原始格式**；
  2. 系统提示词第八节（`prompts/main_prompt.txt:100-108`）强制模型**不得原样输出**，必须改写成「找到 N 篇与"关键词"相关的笔记：」+「N. 笔记真实标题 - 一句话摘要」，且**禁止输出 ID**；
  3. 前端 `front/src/utils/noteSearchParser.ts:43` 用正则 `INTRO_RE` 匹配引导语、`front/src/utils/noteSearchParser.ts:46` 匹配编号/圆点条目，把回复解析成 `ParsedSearchResult[]` 交给卡片组件渲染；`extractNoteId`（`front/src/utils/noteSearchParser.ts:51-59`）还兜底支持 `ID:xxx` / `(ID: xxx)` 格式——防止模型偶尔把 ID 带出来。
  4. 所以：**前端卡片解析的是"模型的回复"，而不是工具原始输出**；但工具输出是模型的唯一数据源，格式变了模型就抽取不到 ID 和标题，整条链路都会坏。改这个格式 = 同时影响模型行为、后续工具调用、前端展示三层。
- **知识点**：工具返回值是「给 LLM 消费的结构化文本」，不是给人看的——格式设计要同时兼顾机器可解析性（ID 可提取）和 token 经济性（200 字摘要）。

### 8.3.4 get_note_content_tool —— 5 万字符截断与 M15 错误脱敏（重点）

- **签名**：`async def get_note_content_tool(note_id: str) -> str`（`app/ai_service/agent_tools.py:239-280`）
- **输入**：`note_id`（必须来自 `search_notes_tool` 的结果）。
- **内部调用**：`note_service.get_note(db, note_id, user_id)`（`app/ai_service/agent_tools.py:259`）——内部会校验笔记归属该 user（多租户隔离的关键一环）。
- **返回结构**：标题 + 元信息头 + 正文：

```python
# app/ai_service/agent_tools.py:265-279（节选）
content = note.content or ""
truncated = len(content) > MAX_CONTENT_CHARS
if truncated:
    content = content[:MAX_CONTENT_CHARS]
...
header = (
    f"# {note.title}\n\n"
    f"> 分类：{note.category or '未分类'} | 标签：{tags_str} | 更新日期：{updated_str}\n\n"
    f"---\n\n"
)
result_str = header + content
if truncated:
    result_str += f"\n\n[提示：笔记内容超过 {MAX_CONTENT_CHARS} 字符，已截断]"
```

返回样例：

```markdown
# Agent 与 LLM 的区别

> 分类：AI 基础 | 标签：Agent,LLM | 更新日期：2026-09-30

---

（笔记全文 Markdown）
```

- **`MAX_CONTENT_CHARS = 50000`**（`app/ai_service/agent_tools.py:255`）：
  - **在干什么**：超过 5 万字符的笔记截断，并在结尾明确追加截断提示。
  - **为什么是 5 万**：两个约束的交集。① 上下文窗口保护——模型上下文 32768 token（`config/agent.yaml:108`），5 万中文字符量级已相当大，但这是**上限**不是常态；② 与 `send_email` 的 `_MAX_EMAIL_BODY_CHARS = 50000`（`app/ai_service/agent_tools.py:42`）**刻意对齐**——保证"取全文 → 发邮件"管道不会被邮件侧的长度校验卡死。如果两个数字不一致，会出现"取出来却发不出去"的诡异组合。
  - **换个写法会怎样**：不截断，一篇 20 万字的长文直接把上下文撑爆（或截断在 API 侧发生，报错更难懂）；截断但不提示，模型会以为拿到的是全文，向用户承诺"已发送完整内容"——**提示文案本身就是模型行为的一部分**。
  - **注意**：`MAX_CONTENT_CHARS` 定义在函数体内（不是模块常量），每次调用重新创建，属于实现细节；要调整时直接在函数里改。
- **错误处理**（`app/ai_service/agent_tools.py:258-263`）：

```python
try:
    note = await note_service.get_note(db, note_id, user_id)
except Exception as e:
    # 审查 M15：内部异常细节仅入日志，工具返回类别级提示
    logger.warning(f"读取笔记失败: note_id={note_id}, error={e}")
    return "未找到笔记或无权访问"
```

  **在干什么**：异常细节只进日志，返给模型（进而可能进用户对话）的是类别级文案。**为什么**：安全审查 M15 的原则——内部异常可能含表名、SQL、文件路径等信息，全部返回等于给攻击者送情报；同时"未找到或无权访问"合一，避免通过错误差异探测他人笔记是否存在。**换个写法**：`return f"读取失败: {e}"` 就是典型的信息泄漏。
- **副作用**：无（只读）。
- **知识点**：`content or ""` 的防御式写法（content 理论上非空，但工具层不信任上游）；工具把"业务异常"转成"文本结果"而不是抛异常——工具抛异常会中断 Agent 循环，文本返回则让模型在循环内自纠错（详见 8.3.11 的同类模式）。

### 8.3.5 get_note_stats_tool —— 单条 LEFT JOIN 归并两次查询

- **签名**：`async def get_note_stats_tool() -> str`（`app/ai_service/agent_tools.py:282-323`）
- **输入**：无参数。
- **返回**：`笔记分类统计:\n- 分类A: 3 篇\n- 分类B: 2 篇\n- 未分类: 1 篇`。
- **内部实现**：直接查库（不经 service），一次 LEFT JOIN 同时算分类计数和未分类计数：

```python
# app/ai_service/agent_tools.py:297-314（节选）
category_name = func.coalesce(NoteCategory.name, "未分类").label("category_name")
result = await db.execute(
    select(category_name, func.count().label("note_count"))
    .select_from(Note)
    .outerjoin(
        NoteCategory,
        and_(
            Note.category_id == NoteCategory.id,
            NoteCategory.deleted_at.is_(None),
        ),
    )
    .where(
        Note.user_id == user_id,
        Note.deleted_at.is_(None),
        (Note.category_id.is_(None)) | (NoteCategory.id.is_not(None)),
    )
    .group_by(NoteCategory.id, NoteCategory.name)
)
```

  **在干什么**：`COALESCE(分类名, '未分类')` 把"没有分类"的笔记归入"未分类"；`outerjoin` 的 ON 条件带 `deleted_at IS NULL`，让已软删分类视为不存在；WHERE 里的 `(category_id IS NULL) | (NoteCategory.id IS NOT NULL)` 显式排除"分类已删但笔记还在"的孤儿笔记。注释（`app/ai_service/agent_tools.py:293-296`）说明这是把原来的两次查询合并成一次、且**语义完全对齐**原实现。
  - **为什么这么写**：两次查询 = 两次 round-trip + 两段代码可能不一致；单条 SQL 让数据库做聚合，逻辑集中一处。
  - **换个写法**：`len(note.category)` 逐条遍历计数——N 篇笔记 N 次读取，数据量大时是典型 N+1。
- **排序细节**：`rows = sorted(stats, key=lambda r: r[0] == "未分类")`（`app/ai_service/agent_tools.py:321`）——"未分类"固定排最后（False < True），和原实现输出顺序保持一致。
- **错误处理**：无分类 → `"暂无笔记"`。
- **副作用**：无。
- **知识点**：SQLAlchemy ORM 的聚合查询（`func.count` + `group_by` + `outerjoin`）；软删除（`deleted_at`）对聚合统计的影响必须在 JOIN 条件和 WHERE 里同时处理。

### 8.3.6 get_today_reviews_tool —— 输出里**没有** review_id（一个待改进点）

- **签名**：`async def get_today_reviews_tool() -> str`（`app/ai_service/agent_tools.py:325-341`）
- **输入**：无参数。
- **返回**：`今日待回顾 (2 篇):\n- [笔记标题] (第3次回顾)\n- ...`；无任务时 `"今日没有待回顾的笔记"`。
- **内部调用**：`review_service.get_today_reviews(db, user_id)`（`app/ai_service/agent_tools.py:332`），查 `next_review_at <= now` 的记录（`app/services/review_service.py:33-77`）。
- **副作用**：无。
- **⚠️ 观察到的缺口**：service 返回的字典**包含** `review_id`（`app/services/review_service.py:68`），但工具只格式化了 `note_title` 和 `review_count`（`app/ai_service/agent_tools.py:339`），review_id 没有落到模型可见的文本里。而 `mark_reviewed_tool` 的入参恰恰是 `review_id: int`——也就是说，在当前实现下模型**拿不到合法的 review_id 去标记完成**（除非用户自己报出 ID）。这是一处代码层面的不一致，不是设计意图；补法是把 `review_id` 加进格式化字符串（如 `- [{title}] (第N次回顾) review_id={id}`）。⚠️ 待确认：是否依赖其他途径（如前端组件直连 API）完成"标记完成"——从前端代码看 `front/src/pages/DailyReview.tsx:133` 是页面直接调 `reviewApi.complete(review.review_id)`，Agent 侧的这一幕流程目前是断的。
- **知识点**：工具输出是模型能看到的**全部**信息——service 返回的字段如果没被格式化进返回值，对模型就等于不存在。写工具时要做"信息可见性"自查：调用链下游需要什么，就在返回值里暴露什么。

### 8.3.7 mark_reviewed_tool —— 有副作用地推进艾宾浩斯间隔

- **签名**：`async def mark_reviewed_tool(review_id: int) -> str`（`app/ai_service/agent_tools.py:343-357`）
- **输入**：`review_id: int`（注意类型是 int，不是 str——因为转给 service 直接用）。
- **返回**：`回顾完成！下次回顾时间: 2026-10-17`（`app/ai_service/agent_tools.py:357`）。
- **内部调用**：`review_service.mark_reviewed(db, review_id, user_id)` + **显式 `db.commit()`**（`app/ai_service/agent_tools.py:355-356`）。service 内部按艾宾浩斯曲线把间隔索引 +1 得到新的 `next_review_at`（`app/services/review_service.py:79-97`）。
- **错误处理**：service 查不到记录时抛 `BusinessError(404)`——**这里没有 try/except**，异常会冒泡。对比 `update_note_tool`/`send_email` 都做了 catch，这个工具是例外（异常经 Agent 框架转化为工具错误，模型可能看到原始 message）。⚠️ 待确认这是有意还是遗漏。
- **副作用**：✅ 写库 + commit。提交后"下次回顾时间"被真实推进，不可撤销（除非手工改库）。
- **知识点**：service 只 `flush` 不 `commit`（事务由调用方控制）是本项目的约定——工具层负责 `await db.commit()`，否则 `async with db_session_factory() as db` 退出时未必提交。

### 8.3.8 create_note_tool —— 分类名→ID 的透明适配

- **签名**：`async def create_note_tool(title: str, content: str, tags: str = "", category: str = "") -> str`（`app/ai_service/agent_tools.py:384-413`）
- **输入**：`title`、`content`（Markdown）、`tags`（**逗号分隔字符串**，如 `"Python,FastAPI"`）、`category`（分类**名称**）。
- **返回**：`笔记创建成功！ID: {note.id}, 标题: {note.title}`。
- **内部调用**：`_resolve_category`（`app/ai_service/agent_tools.py:359-382`）先把分类名解析成 `(category_id, category_name)`，再走 `note_service.create_note`，最后 `db.commit()`。
- **为什么 tags 是字符串而不是列表**：LLM function calling 的 JSON Schema 对数组参数支持没问题，但字符串更不容易出错（模型对 `["a","b"]` 的格式偶尔会写成 `"a, b"`）；工具层用 `[t.strip() for t in tags.split(",") if t.strip()]`（`app/ai_service/agent_tools.py:400`）转成列表，容错了空格和空项。

```python
# app/ai_service/agent_tools.py:402-412（节选）
async with db_session_factory() as db:
    # 分类管理功能：name→ID 透明解析，双写两个字段（未匹配时降级保留字符串）
    category_id, category_name = await _resolve_category(db, category)
    note = await note_service.create_note(
        db, user_id,
        NoteCreate(
            title=title, content=content, tags=tag_list,
            category=category_name, category_id=category_id,
        )
    )
    await db.commit()
```

- **`_resolve_category` 的降级语义**（`app/ai_service/agent_tools.py:359-382`）：按 `(user_id, name, 未删除)` 查分类；查到 → `(cat.id, cat.name)`；查不到 → `(None, 原字符串)`。**"降级写入 category 字符串，笔记不丢失"**——这是分类系统 name→ID 迁移期（双写）的关键设计：宁可分类挂不上，也不能因为分类名写错而让笔记创建失败。
- **错误处理**：服务未初始化 → 文本提示；DB 异常会冒泡（没有 catch）。
- **副作用**：✅ 写库 + commit。
- **知识点**：双写（category 字符串 + category_id）是数据库迁移的经典过渡策略；`NoteCreate`（`app/schemas/note.py:13-24`）本身有 `min_length=1` 校验，title/content 为空会被 Pydantic 拦下（异常冒泡到 Agent 层）。

### 8.3.9 update_note_tool —— 部分更新 + 全量替换陷阱

- **签名**（`app/ai_service/agent_tools.py:415-461`）：

```python
async def update_note_tool(note_id: str, title: str = None, content: str = None,
                           tags: str = None, category: str = None) -> str:
```

- **输入**：`note_id` 必填；其余四个可选，**不传 = 保持原值**。
- **返回**：`笔记更新成功！ID: {note.id}, 标题: {note.title}`。
- **实现要点**：用 `if title is not None` 逐个判断，只把"明确传入"的字段放进 `update_data`（`app/ai_service/agent_tools.py:434-440`）；全空时提前返回 `"未提供任何要更新的字段"`（`app/ai_service/agent_tools.py:442-443`）——防止一次无意义写库。
- **docstring 的重要警告**（`app/ai_service/agent_tools.py:425`）："content 是完整替换，如需追加内容请先读取原内容再拼接"。这是 LLM 使用 update 类工具最常见的翻车点：模型想"追加一段"，直接传新段落，把原文全抹了。把这一点写进 docstring 是最廉价的保险。
- **错误处理**（`app/ai_service/agent_tools.py:458-461`）：catch 所有异常，日志记录细节，返回 `"笔记更新失败，请稍后重试"`（同 M15 脱敏原则）。
- **副作用**：✅ 写库 + commit。
- **知识点**：nullable 参数的默认值用 `None` 而非空字符串，才能区分"没传"和"传了空值"——经典的 PATCH 语义。tags 为 `None` 时不动，传空串 `""` 时 `[t.strip() for t in "".split(",") if t.strip()]` = `[]`，即清空标签。

### 8.3.10 get_related_notes_tool —— 用标题当查询的语义搜索

- **签名**：`async def get_related_notes_tool(note_title: str, top_k: int = 3) -> str`（`app/ai_service/agent_tools.py:463-485`）
- **输入**：`note_title`（参考笔记标题）、`top_k`（默认 3）。
- **返回**：`相关笔记:\n[0.91] 笔记A\n[0.88] 笔记B`。
- **内部调用**：复用 `note_service.semantic_search`，**用整条标题作为 query**（`app/ai_service/agent_tools.py:476`）——不做额外的"取笔记→再用全文搜"两步。为什么可行：语义搜索的 embedding 对短文本友好，标题本身就是很好的语义摘要。
- **与 search_notes_tool 的差别**：返回更简（只有分数+标题，没有 ID 和摘要），因为用途是"推荐浏览"而非"进入操作流程"。
- **错误处理**：无结果 → `"未找到相关笔记"`；服务未初始化 → 文本提示。
- **副作用**：无。
- **知识点**：同一个 service 方法被两个工具以不同输出格式复用——工具层负责"面向模型的呈现"，service 层负责"数据"，职责分离得很好。

### 8.3.11 send_email —— 唯一"外发不可撤销"的工具（重点）

- **签名**：`async def send_email(to: str, subject: str, body: str, format: str = "md") -> str`（`app/ai_service/agent_tools.py:487-555`）
- **输入**：`to`（收件人，必须与用户确认过）、`subject`、`body`（Markdown 正文）、`format`（`md`/`pdf`/`text`）。
- **返回**：成功文案 `笔记已成功以{Markdown|PDF|文本}形式发送至 {to}（若收件人长时间未收到，请让其检查垃圾邮件箱）`；各类校验失败返回具体的失败文案。
- **调用的 service**：`email_service.send_email(...)`（`app/services/email_service.py:94`）与 `email_service.render_markdown_pdf(...)`（`app/services/email_service.py:261`）。
- **校验链**（全在工具层，`app/ai_service/agent_tools.py:503-523`）：

```python
# app/ai_service/agent_tools.py:503-523（节选）
# ===== 安全校验（P2-3）=====
to = (to or "").strip()
if not _EMAIL_RE.fullmatch(to):
    return "邮件发送失败：收件人邮箱地址格式不正确"
if len(to) > _MAX_EMAIL_ADDR_CHARS:
    return "邮件发送失败：收件人邮箱地址过长"
...
if len(body) > _MAX_EMAIL_BODY_CHARS:
    return f"邮件发送失败：邮件正文过长（最多 {_MAX_EMAIL_BODY_CHARS} 字符）"
if format not in _EMAIL_FORMATS:
    return "邮件发送失败：format 仅支持 md / pdf / text"
# 每用户限流（发送成功后才计数）
from app.utils.config import get_security_config
rate_limit_per_hour = get_security_config().get("email_rate_limit_per_hour", 10)
if not _email_rate_allowed(user_id, rate_limit_per_hour):
    return f"邮件发送过于频繁，请稍后再试（每小时最多发送 {rate_limit_per_hour} 封）"
```

  五个校验：**邮箱正则**（`_EMAIL_RE`，`app/ai_service/agent_tools.py:39`，`fullmatch` 全串匹配）、**地址长度 254**（`_MAX_EMAIL_ADDR_CHARS`，RFC 5321 的邮箱最大长度）、**主题非空且 ≤200**、**正文 ≤50000**、**format 枚举白名单**。顺序有讲究：先无副作用的格式校验，再限流，最后才碰 SMTP。
- **PDF 附件生成与降级**（`app/ai_service/agent_tools.py:529-546`）：`format="pdf"` 时调 `render_markdown_pdf` 生成 PDF 字节；**失败则降级为 md 附件**并记 error 日志——PDF 渲染（PyMuPDF Story 排版）是重操作，不能因它失败让整封邮件发不出去。
- **附件文件名安全化**（`app/ai_service/agent_tools.py:44-47`）：

```python
# 邮件附件文件名安全化：Windows 非法字符统一替换为下划线
# 注：抽成模块级常量而非内联进 f-string —— 反斜杠出现在 f-string 表达式内
# 需要 Python 3.12+（PEP 701），3.11 及更早会直接 SyntaxError
_FILENAME_UNSAFE_RE = re.compile(r'[\\/:*?"<>|]')
```

  两个知识点：① 文件名来自**模型生成的 subject**，必须过滤 `\ / : * ? " < > |` 防路径穿越/文件名炸裂；② 把正则以模块常量抽出而不是内联在 f-string 里，是为了兼容 Python 3.11（PEP 701 之前，f-string 表达式内不能出现反斜杠）——本仓库有 3.11 兼容补丁的历史，这个注释是同一个坑的产物。

- **错误处理**（`app/ai_service/agent_tools.py:552-555`）：catch 所有异常 → 友好文案。**为什么**：SMTP 异常冒泡会中断整个 Agent 循环，用户看到的是通用错误；返回文本则让模型告诉用户"失败原因+建议"，对话继续。注意 `f"邮件发送失败：{e}"` 这里**把异常细节暴露给模型**了——与 M15 的脱敏原则不彻底一致（SMTP 异常通常含主机/端口/响应码），⚠️ 待确认是否有意为之（也可能判断 SMTP 错误无敏感信息）。
- **`send_email` 为什么在配置里被列为不可自动重试**（`config/agent.yaml:39-40`）：

```yaml
no_retry_tools:         # 不自动重试的工具（有副作用：避免重复发送）
  - send_email
```

  这对应 Reflection 的 L2 工具失败修复机制（`app/ai_service/plan_execute_agent.py:348`, `:400-403`）：Plan-Execute 某一步整体失败时会**重跑整个步骤**；如果失败的步骤调的就是 `send_email`，"失败"可能是**发送成功但后续环节出错**，重跑会**再发一封**。邮件是外发动作、不可撤回，重复发送是比"没发成功"更糟的体验，所以直接禁掉自动重试，把决定权交还用户。
  - 注意区分两个"重试"：**email_service 内部的瞬时错误重试**（`app/services/email_service.py:163-191`，对 `SMTPConnectError`/`SMTPTimeoutError` 指数退避 2s→4s 重试 2 次，认证错误不重试）——这是"同一次发送内的连接层重试"，安全；而 L2 是"整步重跑"，会重新走一遍工具调用，不安全。**同一个词，两个层级，一个保留一个禁止**。
- **副作用**：✅✅ 最强副作用——真实外发邮件，第三方（收件人）可见，不可撤销。
- **知识点**：正则校验（`re.fullmatch` vs `re.match` 的锚定差异）；副作用工具的三重防线 = docstring 提示 + 系统提示词强制确认 + 代码层硬校验/限流/禁重试。

### 8.3.12 generate_ppt_tool —— 返回 JSON 直通前端下载卡片

- **签名**（`app/ai_service/agent_tools.py:557-563`）：参数用行内注释标注语义，`note_ids: str`（**逗号分隔字符串**，如 `"id1,id2"`）、`title`、`style`（business/academic/minimal）、`template_id`。
- **输入约束**：docstring 明确 `note_ids` 必须来自 `<referenced_notes>`（用户引用的笔记），`template_id` 必须来自 `<ppt_template>` 块（`app/ai_service/agent_tools.py:566-569`）——引用笔记的 ID 由前端组装进用户消息（`front/src/hooks/useChatComposer.ts:277`），避免模型凭空编 ID。
- **返回**：`ppt_service.generate(...)` 直接返回 JSON 字符串（`file_id / download_url / slide_count / title / note_count`，`app/services/ppt_service.py:99-117`）。
- **JSON 返回的用途**：`app/ai_service/stream.py:31-62` 的 `parse_tool_file_event` 专门检测 `generate_ppt_tool` / `text_to_speech` 的输出，`json.loads` 后若含 `file_id` 就额外产出一个 `tool_file` 事件（`app/ai_service/stream.py:170-175`），前端据此渲染 `PptDownloadCard`（`front/src/components/chat/MessageBubble.tsx:167`）。**工具返回 JSON 是为了被程序解析，不只是给 LLM 看**——模型收到的也是同一份 JSON，但前端卡片和模型叙述是两条独立的消费路径。
- **错误处理**（`app/ai_service/agent_tools.py:574-603`）：三层——① 前置检查 `ppt_service`/`note_service`/`db_session_factory` 是否就绪；② `note_ids` 解析为空时提前返回；③ try/except 中区分 `PptError`（面向用户的业务错误，message 可透传）与未知异常（`"PPT 生成失败，请稍后重试或检查笔记内容"`）。
- **副作用**：✅ 生成 .pptx 文件落盘（用户目录，带 TTL/配额清理）。
- **知识点**：结构化输出的工具（文件、链接类）用 JSON 字符串作为返回，是 Agent 工具与前端 UI 协作的标准手法；`parse_tool_file_event` 的容错设计——非 JSON（错误文案）直接跳过，不抛异常。

### 8.3.13 translate_text —— 模块级工具 + 共享 HTTP 客户端

- **签名**：`async def translate_text(text: str, target_lang: str, source_lang: str = "") -> str`（`app/ai_service/agent_tools.py:76-120`）
- **输入**：`text`（≤5000 字符，超出自动截断）、`target_lang`（如 `ZH, EN, JA`）、`source_lang`（可选，留空自动检测）。
- **内部调用**：DeepL REST API（`https://api-free.deepl.com/v2/translate`，可用 `DEEPL_API_URL` 切 Pro 端点），复用 `get_shared_async_client()`（`app/utils/factory.py:28-53`）。
- **错误处理**：三档降级——缺 `DEEPL_API_KEY` → `"翻译服务未配置（缺少 DEEPL_API_KEY）"`；请求异常 catch → `"翻译失败：{e}。请稍后重试。"`；返回体无 `translations` → `"翻译结果为空"`。
- **截断策略**（`app/ai_service/agent_tools.py:91-93`, `:118-119`）：超过 5000 字符先截断，**翻译完成后**在输出尾部追加 `[提示：原文超过 5000 字符，已截断]`——提示放译文后面，不污染待翻译文本。
- **副作用**：无本地写入；对外部 API 有网络调用（有成本/配额）。
- **知识点**：
  - **共享 httpx 客户端**：`timeout=15` 是请求级超时，覆盖共享客户端默认 120s（`app/ai_service/agent_tools.py:102-103` 注释）。共享客户端保持 TCP/TLS 连接复用（最多 20 空闲连接，`app/utils/factory.py:45-49`），避免每次翻译重新握手。
  - 环境变量在**调用时**读取（`os.getenv`），不是模块导入时——方便测试时 monkeypatch，也避免启动即要求配置齐全。

### 8.3.14 wolfram_calculate —— 用外部符号计算对抗 LLM 幻觉

- **签名**：`async def wolfram_calculate(query: str) -> str`（`app/ai_service/agent_tools.py:123-149`）
- **输入**：`query`（docstring 建议英文效果最佳，如 `"solve x^2+5x+6=0"`）。
- **内部调用**：Wolfram Alpha **Short Answers API**（`/v1/result`，返回纯文本而非完整结果页，`app/ai_service/agent_tools.py:138-146`）。
- **返回**：`resp.text` 纯文本；Wolfram 听不懂（HTTP 400）时返回 `"Wolfram Alpha 无法理解查询: {query}"`——**不是错误异常，而是让模型知道"换个问法再试"**。
- **错误处理**：缺 `WOLFRAM_APP_ID` → 未配置文案；其他异常 → `"计算失败：{e}。请稍后重试。"`。
- **副作用**：无本地写入；外部 API 调用。
- **为什么需要它**：LLM 做多位数乘法/解方程会"一本正经算错"，这是概率生成模型的固有缺陷。docstring 里写"当 LLM 自身计算不确定时，优先调用本工具获取可靠结果"（`app/ai_service/agent_tools.py:127`）——把"自知之明"写进工具描述。
- **知识点**：`resp.status_code == 400` 特判在 `raise_for_status()` 之前——先处理"可预期的业务失败"（查询无法理解），再处理"意外错误"，避免把 400 也变成异常抛出。这与 MCP 的 `handle_tool_errors=True` 思想一致：**可预期失败作为文本返回，让 Agent 自纠错**。

### 8.3.15 text_to_speech —— edge-tts 合成 + 用户目录隔离 + 生成后清理

- **签名**：`async def text_to_speech(text: str, voice: str = "zh-CN-XiaoxiaoNeural") -> str`（`app/ai_service/agent_tools.py:605-659`）
- **输入**：`text`（**完整朗读内容**，≤2000 字符自动截断）、`voice`（Edge TTS 音色名，默认晓晓，英文可选 Jenny）。
- **返回**：JSON 字符串（`file_id` / `audio_url` / `duration_estimate`），与 PPT 同理会被 `parse_tool_file_event` 转成 `tool_file` 事件 → 前端 `TtsAudioCard`。
- **实现要点**：

```python
# app/ai_service/agent_tools.py:620-637（节选）
try:
    import edge_tts
except ImportError:
    return "语音服务不可用（未安装 edge-tts），请改用文字阅读"
truncated = len(text) > 2000  # 保护上下文窗口（截断前记录原始长度）
text = text[:2000]
...
# 按用户目录隔离存储（与 ppt_router 安全模型一致：音频含笔记内容，不走公开目录）
from app.routers.tts_router import TTS_FILE_ROOT
file_id = uuid.uuid4().hex
user_tts_dir = Path(TTS_FILE_ROOT) / user_id
...
communicate = edge_tts.Communicate(text, voice)
await communicate.save(str(output_file))
```

  - **延迟导入 `edge_tts`**：缺少该依赖时给降级文案而不是启动即崩——外部可选依赖的常见处理。
  - **目录隔离**：文件放 `data/tts/{user_id}/`（`app/routers/tts_router.py:26`），下载路由按 `user_id` + `file_id` 校验（`app/routers/tts_router.py:59`）；音频里是用户笔记内容，绝不能放公开目录。`file_id = uuid4().hex`（32 位十六进制），下载端用 `^[0-9a-f]{32}$` 正则再校验（`app/routers/tts_router.py:34`），防路径穿越。
  - **生成后清理**（`app/ai_service/agent_tools.py:646-653`）：调 `cleanup_user_tts_files`（TTL 24h + 每用户最多 50 个，`app/routers/tts_router.py:71-95`），`asyncio.to_thread` 放线程池执行（同步文件 IO 不阻塞事件循环）；定时任务 `cleanup_orphan_tts_files` 兜底生成中断的场景（`app/core/scheduler.py:54`）。
- **时长估算**：`f"~{max(len(text) // 10, 1)}s"`（`app/ai_service/agent_tools.py:642`）——按中文 ~10 字/秒粗估，只作展示参考。
- **错误处理**：空文本 → `"文本内容为空，无法生成语音"`；合成异常 → `"语音生成失败：{e}。请稍后重试或改用文字阅读。"`；清理失败仅 warning（`app/ai_service/agent_tools.py:652-653`）——**清理是辅助动作，不能影响主结果返回**。
- **副作用**：✅ 落盘 mp3。
- **知识点**：`len(text)//10` 的估算与"截断前记录原始长度"（先算 `truncated` 再截断）的顺序——若先截断再判断就永远 False；UUID + 正则双重校验的下载安全模型。

### 8.3.16 15 个工具的共性模式

把 15 个工具横向对比，能看到项目一致遵守的几条约定：

1. **失败返回文本、不抛异常**：除 `mark_reviewed_tool`（异常冒泡）外，全部 catch 后返回降级文案。原因：Agent 循环里工具异常会变成框架级错误，而文本能让模型在循环内自纠错（换参数、换工具、向用户解释）。
2. **服务未就绪的防御**：每个依赖 service 的工具第一行都是 `if not db_session_factory or not X_service: return "服务未初始化"`——初始化是异步的（`main.py` 分阶段），请求可能早于服务就绪。
3. **M15 脱敏**：内部异常细节进日志，返回值只给类别级提示（`get_note_content_tool` / `update_note_tool` 有明确的"M15"注释）；`send_email` 是尚存疑的例外。
4. **读工具无副作用，写工具显式 commit**，外发工具（邮件）额外加限流 + 禁自动重试。
5. **长度上限保护上下文**：内容 50000、翻译 5000、TTS 2000、搜索摘要 200——每个工具的输入/输出都有意设了天花板。
6. **面向模型的数据格式设计**：ID 必须可见（search）、元信息头统一（content）、文件类返回 JSON（ppt/tts）。

---

## 8.4 工具注册表 tool_registry.py

### 8.4.1 一句话角色

`app/ai_service/tool_registry.py:1-14` 的 docstring 说得很清楚：它是**工具名与工具组的账本**——组定义从 `agent.yaml` 加载、工具名全局唯一冲突检测、承载 MCP 动态工具注册、按组解析出工具名列表。**注意它不管实例化**：内置工具的实例在 `agent_tools.create_agent_tools` 里按用户创建（闭包），注册表只登记名字与元数据。

### 8.4.2 三个字典，三种职责

```python
# app/ai_service/tool_registry.py:25-28
def __init__(self):
    self._groups: Dict[str, List[str]] = {}        # 组名 -> 工具名（有序）
    self._builtin_meta: Dict[str, dict] = {}       # 内置工具名 -> 元数据（冲突检测基准）
    self._dynamic_tools: Dict[str, Callable] = {}  # 动态工具名 -> Tool 对象/工厂
```

- `_groups` 用 **list 而不是 set**：保持组内注册顺序（影响模型看到的工具顺序，也影响 `resolve_names` 的输出顺序）。
- `_builtin_meta` 只存名字和 `{"group": ...}` 元数据——因为内置工具实例是请求级的，注册表存不了。
- `_dynamic_tools` 存**真实对象**——MCP 工具是全局无状态的 `StructuredTool`，可以共享。

### 8.4.3 注册与冲突检测

```python
# app/ai_service/tool_registry.py:56-66（register_tool 节选）
if name in self._builtin_meta or name in self._dynamic_tools:
    raise ValueError(
        f"工具名冲突: '{name}' 已注册（内置或动态），拒绝动态注册"
    )
group = group or "mcp"
if group not in self._groups:
    logger.info(f"动态注册创建新工具组: {group}")
    self.register_group(group, [])
self._dynamic_tools[name] = tool
self._groups[group].append(name)
```

**在干什么**：**内置与动态统一命名空间**做冲突检测，任何重名直接 `raise ValueError`。**为什么**：工具名是模型调用时的唯一标识，重名会导致调用路由歧义（注册表解析出两个同名工具，模型也分不清该调哪个）；宁可启动时报错（fail fast），不要运行期行为不可预测。**换个写法**：后者覆盖前者 + warning——省事，但一个 MCP server 暴露了叫 `search_notes_tool` 的工具时，你会静默替换掉内置搜索，排查成本极高。

组名重复时则是覆盖 + 告警（`app/ai_service/tool_registry.py:32-36`），因为组只是分桶，覆盖的语义是明确的。

### 8.4.4 组解析：保序 + 跨组去重

```python
# app/ai_service/tool_registry.py:80-89
if groups is None:
    groups = list(self._groups.keys())
seen: set = set()
names: List[str] = []
for g in groups:
    for name in self._groups.get(g, []):
        if name not in seen:
            seen.add(name)
            names.append(name)
return names
```

- `groups=None` → 全部组（向后兼容"不传组就全量加载"）。
- 跨组去重：同一个工具出现在多个组里也只解析一次（用 `seen` set 做 O(1) 判重，输出仍是 list 保序）。
- 未注册的组名静默返回空贡献——**容错设计**：配置里写了不存在的组不会让 Agent 创建失败，只在 `create_agent_tools` 里留一条 warning（`app/ai_service/agent_tools.py:686-688`）。

### 8.4.5 初始化：从 YAML 到注册表

```python
# app/ai_service/tool_registry.py:117-132（节选）
if tool_registry._groups:
    return  # 已初始化

from app.utils.config import get_tool_groups_config

groups = get_tool_groups_config()
for group, names in groups.items():
    tool_registry.register_group(group, names)
    for name in names:
        if not tool_registry.is_registered(name):
            tool_registry.register_builtin(name, {"group": group})
# 无条件注册空 mcp 组：MCP server 全部未启用/连接失败时，消除
# create_agent_tools 每轮的 "工具组 'mcp' 未在 agent.yaml 中定义" warning
if "mcp" not in tool_registry.all_groups():
    tool_registry.register_group("mcp", [])
```

三个设计点：

1. **幂等守卫**（`:117-118`）：`if tool_registry._groups: return`。`create_agent_tools` **每次请求**都调 `init_tool_registry()`（`app/ai_service/agent_tools.py:684`），靠这个守卫保证只真正初始化一次。代价：**改了 `agent.yaml` 必须重启进程**才生效——注册表在首次请求/启动时定型，运行期只读（`:23` 注释："仅启动期注册，运行期只读"）。
2. **无条件注册空 `mcp` 组**（`:128-132`）：即使没有任何 MCP server，也创建空组。因为 `default_groups` 里写了 `mcp`（`config/agent.yaml:178`），若不注册，每轮请求都会打一条 "工具组 'mcp' 未在 agent.yaml 中定义" 的 warning——**注释里明说了这是日志噪音消除**。这是"配置驱动 + 动态注册"两套机制交汇处的典型缝合点。
3. **初始化顺序陷阱**（`app/ai_service/mcp_manager.py:42-45` 的 docstring）：

```python
"""
顺序保证：必须先 init_tool_registry() —— 若 MCP 工具先注册，
register_tool 自动创建的 "mcp" 组会使 init_tool_registry 的幂等守卫
提前返回，内置工具组（base/note_read 等）将永远不会注册。
"""
```

   这是幂等守卫的**副作用 bug**：守卫判断的是"有没有任何组"，MCP 先建了 `mcp` 组也会让守卫误判"已初始化"，内置组全部消失。所以 `mcp_manager.start()` 在拉起 MCP 前先显式调 `init_tool_registry()`（`app/ai_service/mcp_manager.py:56-57`）。**知识点**：用"集合非空"当初始化标志是脆弱设计，更稳的是独立 `_initialized: bool` 标志位——这里靠调用顺序约定规避，读者必须知道这个约定。

---

## 8.5 工具路由：关键词命中与按需加载

### 8.5.1 resolve_tool_groups：两次遍历的字符串匹配

```python
# app/ai_service/agent_runner.py:41-60（节选）
routing_config = get_tool_routing_config()
if not routing_config:
    # 未配置路由规则 → 返回 None 表示全量加载
    return None

default_groups = routing_config.get("default_groups", ["base", "note_read", "note_write", "review"])
keyword_rules = routing_config.get("keyword_rules", {})

selected = list(default_groups)
for group_name, keywords in keyword_rules.items():
    if group_name in selected:
        continue  # 已在列表中，跳过
    for kw in keywords:
        if kw in user_message:
            selected.append(group_name)
            logger.debug(f"工具路由匹配: 关键词 '{kw}' → 追加工具组 '{group_name}'")
            break  # 命中一个即可，无需继续匹配同组
```

**在干什么**：`default_groups` 作为起点 → 遍历 `keyword_rules`，**子串匹配**（`kw in user_message`）命中就追加该组 → 去重。要点：

- 匹配是**大小写敏感的纯子串**，不是正则、不是分词、不分词边界。所以 `config/agent.yaml:242-243` 同时列了 `"PPT"` 和 `"ppt"` 两个词——覆盖两种大小写写法，而不是写正则 `(?i)ppt`。这是"简单机制 + 词表冗余"的权衡：实现 3 行代码，代价是词表要人工覆盖变体。
- 每个组命中一个关键词就 `break`，不再继续扫该组词表（同组加一次没有额外效果）。
- 用户消息里出现"总结"会命中 `note_read`（`config/agent.yaml:222`），出现"翻译"命中 `translate`……词表的误伤率是主要的调优对象，例如 ppt 组**刻意只用组合词**（`config/agent.yaml:241` 注释："讲解"单独用误伤率高，如「帮我讲解一下这个概念」）。
- `override_groups` 参数（`app/ai_service/agent_runner.py:112-116`）：Plan-Execute 的步骤执行直接指定组，跳过关键词匹配——见 8.5.4。

### 8.5.2 全量兜底 vs 按需加载：当前配置的选择与理由

这是本章最值得面试时展开的**设计权衡**。`config/agent.yaml:168-178` 的注释就是答案：

```yaml
# 默认加载的工具组（未命中任何关键词时使用）
# 全量加载（含 email）：让 LLM 自己决定使用哪个工具，关键词规则仅作为加速补充，
# 避免关键词穷举不完整导致"想用工具却没有"的问题。
# 系统提示词已约束"仅当用户要求发送邮件时才调用 send_email"。
default_groups:
  - base
  - note_read
  - note_write
  - review
  - email
  - mcp           # MCP 动态工具组（tool_registry 自动创建，实施文档 §5.2）
```

两个方案对比：

| 方案 | 优点 | 缺点 |
| :--- | :--- | :--- |
| **纯按需**（default_groups 只放 base） | 工具 schema 少 → 上下文省、模型选择准确率高（工具越少越不容易选错） | 关键词穷举不可能完备：用户说"帮我存一下"没命中词表 → 工具不在列表 → 模型"没有这个能力"，体验直接崩 |
| **全量兜底 + 关键词加速**（当前） | 任何表达方式都有工具可用，行为可预期 | 工具 schema 多占上下文（约 11 个内置 + 可选 MCP）；工具多会抬高幻觉率（选错工具、乱填参数） |

当前选择是"**可用性优先**"：核心工具（base/note_read/note_write/review/email）全量加载保底，可控地牺牲一点上下文和准确率；**重工具**（ppt/translate/compute/tts）排除在 default 之外，因为它们的共同特征是"**意图表达高度模式化**"——用户要说"做 PPT""翻译""算一下""朗读"才会需要，关键词命中的召回率接近 100%，误伤代价只是多加载一个组的 schema。

`config/agent.yaml:151-153` 的注释把 ppt 组不默认加载的原因写得很直白："qwen3-max 的工具 schema 越少幻觉率越低，见设计方案 §4.2"。**上下文窗口 vs 幻觉率**是同一枚硬币的两面：schema 占的 token 挤压任务上下文（长对话更容易被截断），工具选项过多则让模型的"选工具"这一步从确定性猜测变成碰运气。

另外注意 `email` 组虽然默认加载，但**行为上**被系统提示词约束成"按需"：`prompts/main_prompt.txt:64-93` 用整整一节规定发邮件的前置流程（确认收件人、取全文、禁止虚构）。这是"能力全量给、行为用提示词约束"的第三条路——schema 层面的按需加载改为提示词层面的按需调用。

### 8.5.3 create_agent_tools 的组装与兜底

工具工厂最后把"解析出的名字列表"变成"工具对象列表"（`app/ai_service/agent_tools.py:682-710`）：

```python
# app/ai_service/agent_tools.py:691-707（节选）
resolved_names = tool_registry.resolve_names(groups)

result = []
for name in resolved_names:
    if name in all_tools:
        result.append(all_tools[name])
    else:
        dyn = tool_registry.get_dynamic(name)
        if dyn is not None:
            result.append(dyn)  # MCP 动态工具（P2-6 预留）
        else:
            logger.warning(f"工具路由: 工具 '{name}' 未注册，跳过")

# 安全保底：至少包含 base 组工具
if not result:
    logger.warning("按需加载结果为空，回退到全量工具")
    return list(all_tools.values())
```

- 先查内置实例表 `all_tools`（每次请求新建的闭包），再查注册表的动态工具（MCP 全局对象）——**两级查找**对应两类工具的生命周期。
- **空结果兜底**：如果 resolve 出来一个工具都没有（配置错、组名全拼错），直接返回全量工具。注释写"安全保底：至少包含 base 组工具"，实现上更激进——全量。宁可多占上下文，不能出现"零工具 Agent"这种废状态。
- 兜底之外还有一层：`groups=None` 时 `resolve_names(None)` 返回所有组——所以"显式传空列表"和"传 None"语义不同：`[]` 会走到全量兜底（`:704-707`），`None` 走注册表全量（`:691`）。当前实现殊途同归，但语义要分清。

### 8.5.4 Plan-Execute 的 override_groups：从工具反查组

Plan-Execute 的每一步执行时**跳过关键词路由**，而是从计划里指定的工具名**反查所属组**（`app/ai_service/plan_execute_agent.py:237-288`）：

- 构建 `tool_groups` 的反向映射（工具名 → 组名），由 plan 步骤的 `step.tool` 找到组；
- 始终包含 `"base"`（时间/用户信息是通用依赖）；
- `step.tool` 未匹配内置组时：若是 MCP 动态工具 → 返回 `["base", "mcp"]`；否则回退 `None`（触发全量默认组），**避免步骤没有工具可用**（`app/ai_service/plan_execute_agent.py:266-272`）；
- 末尾再追加 `mcp` 组（注册了才追加，没注册时 `resolve_names(["mcp"])` 返回空，无副作用，`app/ai_service/plan_execute_agent.py:281-284`）。

规划阶段的工具清单也来自配置而不是硬编码：`_build_plan_tool_list`（`app/ai_service/plan_execute_agent.py:76-99`）遍历 `tool_groups` 的**所有组**（含未默认加载的 ppt/tts 等，让规划模型知道有这些能力）+ MCP 动态工具名，描述取 `_PLAN_TOOL_DESC` 静态表，MCP 工具则取 `tool.description` 截断 150 字符（`app/ai_service/plan_execute_agent.py:102-114`）。注释（`:79-82`）说明这是修复过的问题：原 prompt 硬编码工具清单，新工具不会被规划模型感知——现在**新增工具只要改 YAML 就自动同步到规划清单**。

---

## 8.6 配置驱动：agent.yaml 四段逐项解释

配置文件是 `config/agent.yaml`，读取函数都在 `app/utils/config.py`（`load_yaml` + 各 getter）。`load_yaml` 用 `yaml.safe_load`，**不会展开 `${VAR}`**（`app/ai_service/mcp_manager.py:63-64` 注释），需要展开的地方自己做（见 8.7.6）。

### 8.6.1 tool_groups：内置工具的 9 个组

| 组名 | 成员 | 定位与设计意图 |
| :--- | :--- | :--- |
| `base`（`:130-132`） | `what_time_is_now`, `get_user_info_tools` | 每次对话默认加载的"感知类"工具 |
| `note_read`（`:134-138`） | 4 个读工具（search/content/stats/related） | 笔记读取全家桶，默认加载 |
| `note_write`（`:140-142`） | `create_note_tool`, `update_note_tool` | 笔记写入，默认加载（关键词"创建/修改"也会命中，但 default 已含） |
| `review`（`:144-146`） | 今日回顾 + 标记完成 | 回顾管理，默认加载 |
| `email`（`:147-153`） | `send_email` | 低频高副作用；注释说明"当前 default_groups 全量加载，由 LLM 按需选用，系统提示词已约束" |
| `ppt`（`:154-158`） | `generate_ppt_tool` | **不加入 default**，保持轻量工具集（schema 越少幻觉率越低） |
| `translate`（`:159-162`） | `translate_text` | 不加入 default，关键词触发（外部 API 工具接入文档 §5.1） |
| `compute`（`:163-165`） | `wolfram_calculate` | 同上 |
| `tts`（`:166-168`） | `text_to_speech` | 同上 |
| `mcp`（动态） | 运行时由 `register_tool` 挂入 | 不在 YAML 中定义，`init_tool_registry` 无条件建空组 |

注意 `email` 组的注释里提到了"若需真按需加载，见实施文档 P2-6 §6.2"——设计上留了把 email 移出 default 的口子，当前没启用。

### 8.6.2 tool_routing：default_groups 与 keyword_rules

- `default_groups`（`:172-178`）：`base + note_read + note_write + review + email + mcp`。语义在 8.5.2 已展开。
- `keyword_rules`（`:180-267`）：组名 → 关键词列表。逐组含义：

| 组 | 关键词样例 | 覆盖意图 |
| :--- | :--- | :--- |
| `note_write` | 创建/新建/写笔记/记录/保存/修改/更新/追加…（`:181-210`） | 创建与编辑两大类，词表最长（因为用户表达最发散） |
| `review` | 回顾/复习/review/待回顾/回顾完成（`:211-216`） | 回顾相关（中英混排，用户可能直接说 review） |
| `note_read` | 搜索/查找/总结/统计/关联/推荐（`:217-226`） | 读取与信息提取 |
| `email` | 发送邮件/发邮件/发到邮箱/发给/转发/email（`:227-239`） | 邮件意图；"发给""发到"这类模糊词也收了 |
| `ppt` | PPT/ppt/幻灯片/演示文稿/做个ppt…（`:240-249`） | **只用组合词**（注释说明单独"讲解"误伤率高） |
| `translate` | 翻译/翻译成/translate/…（`:250-255`） | 翻译意图 |
| `compute` | 计算/求解/解方程/单位换算（`:256-261`） | 数学计算 |
| `tts` | 朗读/读给我听/转成语音/念给我听（`:262-267`） | 语音合成 |

关键词命中**只影响"追加"不影响"移除"**——default 里的组永远在。

### 8.6.3 mcp_servers：两个外部 server 的完整配置

```yaml
# config/agent.yaml:270-292
mcp_servers:
  # #1 Tavily：联网搜索 + URL 内容提取（Phase 1 必接）
  # 实测暴露 5 个工具，tools_include 白名单仅启用搜索与 URL 提取
  tavily:
    transport: "stdio"
    command: "npx"
    args: ["-y", "tavily-mcp@latest"]
    env:
      TAVILY_API_KEY: "${TAVILY_API_KEY}"
    tools_include: ["tavily_search", "tavily_extract"]
    enabled: true

  # #2 Fetch：通用网页抓取（Phase 1 必接）
  # 必须固定 mcp<2 —— mcp-server-fetch 2026.7.10 与 mcp SDK 2.x 不兼容
  # （2.x 移除了 mcp.shared.exceptions.McpError，不固定时启动即 ImportError，实测 2026-08-08）
  fetch:
    transport: "stdio"
    command: "uvx"
    args: ["--with", "mcp<2", "mcp-server-fetch"]
    tools_include: ["fetch"]
    enabled: true
```

- `transport: stdio`：子进程标准输入输出通信（见 8.7.3）。
- `command/args`：`npx -y tavily-mcp@latest`（Node 生态，`-y` 免交互确认）与 `uvx --with "mcp<2" mcp-server-fetch`（Python 生态，uvx 是 uv 的临时环境执行器）。**`mcp<2` 版本钉死**是实测坑：mcp SDK 2.x 移除 `mcp.shared.exceptions.McpError`，新版 mcp-server-fetch 启动即 ImportError——这种"依赖上限钉死 + 注释记录实测日期"是运维友好写法。
- `env`：环境变量注入子进程；值 `${TAVILY_API_KEY}` 由代码用 `os.path.expandvars` 展开（见 8.7.6）。
- `tools_include`：**白名单**。tavily 实测暴露 5 个工具，只启用 `tavily_search` + `tavily_extract`；fetch 只启用 `fetch`——注释说是"白名单兜底，避免未来版本暴露额外工具"（`:286`）。**为什么重要**：MCP server 是外部依赖，升级可能悄悄多出写操作/任意 URL 工具；白名单让"能力面"由我方配置决定，不由上游版本决定。
- `enabled`：总开关。`enabled: false` 的 server 在 `start()` 里就被过滤掉（`app/ai_service/mcp_manager.py:47-54`）。

### 8.6.4 security：邮件限流配置

```yaml
# config/agent.yaml:294-297
security:
  # send_email 每用户每小时发送上限（进程内滑动窗口；多进程部署需换 Redis）
  email_rate_limit_per_hour: 10
```

读取处是 `send_email` 工具内 `get_security_config().get("email_rate_limit_per_hour", 10)`（`app/ai_service/agent_tools.py:520-521`）——**每次调用时读**，改配置不需要重启（与工具组注册表的"启动定型"不同）。**注意**：这里的"进程内滑动窗口"指的是 `agent_tools.py` 里的 `_email_send_history` 实现，不是 `app/core/rate_limit.py`（那个是 Redis 的 API 端点限流）——两个"限流"名字相近，别混（详见 8.8.3 / 8.8.4）。

### 8.6.5 新增一个工具需要改哪些地方：完整 checklist

假设要加一个 `export_note_markdown_tool`（导出笔记为文件），按依赖顺序：

1. **写工具函数**
   - 有用户上下文 / 需要 service：在 `create_agent_tools` 内定义 `@tool` 闭包（`app/ai_service/agent_tools.py:186` 起）；
   - 无用户上下文：定义成模块级 `@tool`（参照 `translate_text`，`app/ai_service/agent_tools.py:76`）。
2. **登记进 `all_tools` 字典**（`app/ai_service/agent_tools.py:661-680`）——漏了这一步，注册表解析出名字也找不到实例，只会打 `工具路由: 工具 'x' 未注册，跳过` 的 warning。
3. **`config/agent.yaml` 的 `tool_groups` 加组/加成员**（决定属于哪个组）。
4. **决定路由策略**（`config/agent.yaml` 的 `tool_routing`）：
   - 常用 → 加进 `default_groups`；
   - 意图模式化 → 加一个 `keyword_rules` 条目（词表要覆盖大小写变体）；
   - 也可以两者都有（当前 email 组就是这样）。
5. **如果是新 service 依赖**：`create_agent_tools` 签名加参数 → `execute_agent` 签名加参数（`app/ai_service/agent_runner.py:70-84`）→ 调用处传参（`app/ai_service/chat_route.py:102`、`app/ai_service/plan_execute_agent.py:357`）→ 在 `main.py` 的 `BackgroundInitManager` 里初始化服务实例（参照 email/ppt 的 try/except 降级模式，`main.py:66-84`）。
6. **规划器感知**：`_PLAN_TOOL_DESC` 加短描述（`app/ai_service/plan_execute_agent.py:60-73`）——不加则规划清单里显示 `"可用工具"`（`app/ai_service/plan_execute_agent.py:114`），规划模型可能不会选它。规划清单本身从 YAML 自动同步，不用手改。
7. **系统提示词**：`prompts/main_prompt.txt:46-62` 的"工具能力"清单加一行；若工具有复杂使用规则（如 send_email 的确认流程），单独加一节。
8. **有文件产出** → `app/ai_service/stream.py:31-62` 的 `parse_tool_file_event` 白名单加工具名（并保持返回 JSON 含 `file_id`），否则前端收不到下载卡片。
9. **有副作用 / 外呼** → 考虑在 `config/agent.yaml:39-40` 的 `no_retry_tools` 里加名字（防止 L2 自动重试造成重复副作用）。
10. **重启进程**：工具组注册表是启动期定型（`app/ai_service/tool_registry.py:117-118`），YAML 改动不重启不生效。
11. （可选）测试：`tests/` 下加纯逻辑测试（参照 `tests/test_smoke.py` 对 SSRF 守卫的测法），外部依赖用 monkeypatch。

这份 checklist 的本质：**工具的"注册面"分散在 5 个文件**（agent_tools / agent.yaml / plan_execute_agent / main_prompt / stream）。这是配置驱动架构的典型代价——增加声明点换取了运行时灵活性；改的时候顺藤摸瓜别漏。

---

## 8.7 MCP：Model Context Protocol

### 8.7.1 MCP 是什么

MCP（Model Context Protocol）是一个开放协议，用统一的 JSON-RPC 接口把「外部能力」（工具、资源、提示词模板）暴露给 LLM 应用。类比：**USB-C 之于设备**——在 MCP 之前，每个 Agent 框架对接每个外部服务都要写一份私有适配器（M 个框架 × N 个服务）；有了 MCP，服务方实现一次 server，客户端（Agent）实现一次 client，组合数从 M×N 降到 M+N。

角色划分：
- **Host**：宿主应用（本项目 = FastAPI 后端里的 Agent 运行时）；
- **Client**：Host 内部为每个 server 建立的连接（`MultiServerMCPClient` 管理）；
- **Server**：能力提供方（`tavily-mcp`、`mcp-server-fetch` 都是现成开源 server）。

本项目的使用动机（`app/ai_service/mcp_manager.py:1-7`）：**给 Agent 补上"联网搜索 + 网页抓取"这类本地知识库之外的能力**，且要求不把外部服务的细节写进 Agent 代码。

### 8.7.2 为什么要 stdio transport：把 server 当子进程拉起

MCP 定义了多种传输：stdio、Streamable HTTP（SSE）等。本项目两个 server 都用 `stdio`：

- Client 用 `command + args` 启动一个**子进程**（`npx -y tavily-mcp@latest` / `uvx ... mcp-server-fetch`）；
- 双方通过**标准输入/标准输出**收发 JSON-RPC 消息（stdout 是协议通道，stderr 通常留给日志）；
- 进程退出 = 连接断开。

**为什么选 stdio**：零网络配置（不用起端口、不用管鉴权/证书）、天然本机隔离（server 只能被本机启动者访问）、部署简单（`npx`/`uvx` 按需拉包）。代价：server 与 Host 同机（不能远程复用）、每个会话可能拉起独立进程（有启动开销）、依赖运行时环境（Node/Python 工具链）。

**`npx -y` 的 `-y`**：npx 默认会交互式询问"是否安装该包"，Agent 启动是无人值守的，`-y` 自动确认，否则子进程会卡在提问上直到超时。**`uvx --with mcp<2`**：uvx 在临时隔离环境里执行 Python 工具，`--with` 注入版本约束（见 8.6.3 的版本坑）。

### 8.7.3 langchain-mcp-adapters：MCP 工具 → LangChain Tool

`langchain-mcp-adapters`（本项目 0.3.2，配合 mcp 1.30.0）负责把 MCP server 暴露的工具转成 LangChain `StructuredTool`，这样它们能和内置工具**混在同一个列表里**交给 Agent。项目用法（`app/ai_service/mcp_manager.py:59-86`）：

```python
# app/ai_service/mcp_manager.py:59-84（节选）
from langchain_mcp_adapters.client import MultiServerMCPClient

# 连接配置必须只含 stdio 参数：MultiServerMCPClient 会将整个连接字典
# 作为 **kwargs 传给 _create_stdio_session()，自定义键（tools_include/enabled）
# 会导致 TypeError（实测 2026-08-08）。自定义键保存在 _server_configs 供白名单过滤。
stdio_keys = ("transport", "command", "args", "env", "cwd")
clean_connections = {}
for name, cfg in enabled.items():
    self._server_configs[name] = dict(cfg)
    conn = {k: v for k, v in cfg.items() if k in stdio_keys}
    env = conn.get("env") or {}
    expanded = {k: os.path.expandvars(str(v)) for k, v in env.items()}
    conn["env"] = expanded
    ...
    clean_connections[name] = conn

self._client = MultiServerMCPClient(clean_connections)
for server_name in enabled:
    await self._load_server(server_name)
```

四个要点：

1. **连接字典只保留 stdio 键**（`transport/command/args/env/cwd`）：`MultiServerMCPClient` 把整个字典 `**kwargs` 透传给 `_create_stdio_session()`，多一个 `tools_include` 就 TypeError。所以自定义键先抽出来存到 `_server_configs`，配置对象（带白名单）和连接对象（纯 stdio 参数）分离——**框架的隐式透传契约**是这类第三方库的典型坑，注释里标了实测日期。
2. **`os.path.expandvars` 展开 `${TAVILY_API_KEY}`**：`yaml.safe_load` 不展开环境变量，手动补上（`app/ai_service/mcp_manager.py:70-72`）。限制：只能展开 `${VAR}` 形态，且环境变量不存在时保留原样——所以下面还有 keyless 告警（:73-79）：
   - tavily 未配置 key 时 server 会退化成"keyless 模式"（搜索可用但 crawl/map/research 不可用），启动时 warning 提示尽早发现。
3. **0.3.x API 变更**（`app/ai_service/mcp_manager.py:11-15` 注释）：`load_servers()` 已移除，改为 `await client.get_tools(server_name=...)`；**这不是笔误，是版本变更记录**。工具执行错误默认以 `ToolMessage(status="error")` 返回给模型（`handle_tool_errors=True`），由 Agent 自纠错而非中断运行——与本项目"工具失败返回文本"的整体风格一致。
4. **0.3.x 无持久连接**（`app/ai_service/mcp_manager.py:8-9`）：工具是**无状态对象**，每次调用自建 stdio 会话、用完自动回收。所以 `close()` 只是状态清理 + 为未来持久会话预留接口（`app/ai_service/mcp_manager.py:88-97`），当前没有"连接池"要关。并发/延迟代价由库承担。

### 8.7.4 白名单过滤与降级

```python
# app/ai_service/mcp_manager.py:101-124（节选）
async def _load_server(self, server_name: str) -> None:
    """加载单个 MCP Server 的工具并注册（失败仅降级跳过，不影响其他 server）"""
    cfg = self._server_configs[server_name]
    include = set(cfg.get("tools_include") or [])
    try:
        tools = await self._client.get_tools(server_name=server_name)
    except Exception as e:
        logger.error(
            f"[mcp] server '{server_name}' 连接失败，跳过（Agent 主流程不受影响）: {e}"
        )
        return

    for tool in tools:
        name = getattr(tool, "name", "")
        if include and name not in include:
            logger.info(f"[mcp] {server_name}: 工具 '{name}' 不在白名单（tools_include）内，跳过")
            continue
        ...
```

- **连接失败 → 记 error 日志后 return**：不影响其他 server、不影响 Agent 主流程（`app/ai_service/mcp_manager.py:6-7` 的降级策略，对应实施文档 §7 风险 #5）。MCP 是**增强能力**不是核心依赖——Tavily 挂了 Agent 还能管理笔记，绝不能让外部服务拖垮主流程。
- **白名单语义**：`include` 为空 → 全部放行（不配置即全启用）；非空 → 只放行列出的名字。还有一层兜底在注册环节：`register_tool` 抛 `ValueError`（与内置工具重名）时 catch 后 warning 跳过（`app/ai_service/mcp_manager.py:123-124`）——**外部来源的工具不能覆盖内置工具**。
- 注意 `_wrap_ssrf_guard`（下一节）在注册**之前**执行，即每个进入注册表的 MCP 工具都先过安全包装。

### 8.7.5 连接失败的连锁反应与"最后一道"检查

- 任一 server 失败：只影响该 server 的工具（`_load_server` 内部 catch）。
- 连 `MultiServerMCPClient` 构造都失败：`start()` 会抛出，但 `main.py` 的 `init_mcp` 整体 try/except（`main.py:221-233`）兜住，只打一条 error：`MCP 工具初始化失败（联网搜索/网页抓取不可用）`。
- 因此 MCP 工具"有没有"是**运行时状态**：系统提示词里写的 `tavily_search` / `fetch` 能力是"系统动态注入，请以实际可用工具列表为准"（`prompts/main_prompt.txt:46`）——提示词都为此留了余地。

### 8.7.6 生命周期：与 main.py 启动的配合

```python
# main.py:306-307（lifespan 启动段）
# 5.1 后台初始化 MCP 工具（独立任务，与模型加载并行；失败仅降级，不影响主流程）
asyncio.create_task(init_manager.init_mcp())
```

`init_mcp`（`main.py:221-233`）是 `BackgroundInitManager` 的方法，被包成独立后台任务：

- **独立任务的理由**：MCP 启动要拉子进程（`npx` 首次可能还要下载包），可能耗时几十秒；若串在 4 阶段初始化里，会拖慢 `/ready` 就绪时间。并行化后模型加载与 MCP 拉起互不阻塞（`main.py:87-89` 注释："无状态对象（配置 + 已注册工具），`__init__` 中引用即可"）。
- **关闭**：lifespan 的关闭段调 `await init_manager.close_mcp()`（`main.py:324-325`），内部幂等（`app/ai_service/mcp_manager.py:88-97`）。
- **与工具注册表的顺序约束**：`mcp_manager.start()` 第一步（在拉起任何 server 之前）就调 `init_tool_registry()`（`app/ai_service/mcp_manager.py:56-57`），原因见 8.4.5 的幂等守卫陷阱。
- **竞态窗口**：MCP 后台任务与首批请求并发时，可能出现"请求先到、MCP 工具还没注册"——该请求的工具列表里没有 MCP 工具（`resolve_names(["mcp"])` 返回空）。这是**有意接受**的最终一致性：增强能力晚几百毫秒可用，好过阻塞服务启动。⚠️ 待确认：是否有请求级别的等待/重试机制（当前代码没看到）。

### 8.7.7 MCP 工具如何进入 Agent 的三条路径

注册进 `tool_registry` 的 `mcp` 组后，MCP 工具在三个地方被消费：

1. **ReAct 对话**：`default_groups` 含 `mcp`（`config/agent.yaml:178`）→ 每轮对话的工具列表自动带上已注册的 MCP 工具；`create_agent_tools` 通过 `tool_registry.get_dynamic(name)` 取到对象（`app/ai_service/agent_tools.py:698-700`）。
2. **Plan-Execute 规划**：`_build_plan_tool_list` 追加 `resolve_names(["mcp"])` 的名字 + description（`app/ai_service/plan_execute_agent.py:91-95`），规划模型可以规划 `tool="tavily_search"` 的步骤；步骤执行时 `_resolve_step_tool_groups` 对 MCP 工具返回 `["base", "mcp"]`（`app/ai_service/plan_execute_agent.py:266-272`）。
3. **系统提示词**：`prompts/main_prompt.txt:57-58` 描述联网能力，供模型在 ReAct 路径下主动调用。

### 8.7.8 SSRF 守卫包装：给 MCP 工具穿一层马甲

`_wrap_ssrf_guard`（`app/ai_service/mcp_manager.py:127-180`）是 MCP 接入里最精巧的一段——**用它讲清"装饰器包装 + 鸭子类型探测"**：

```python
# app/ai_service/mcp_manager.py:139-147（节选）
args_schema = getattr(tool, "args_schema", None)
model_fields = getattr(args_schema, "model_fields", None) or {}
if "url" not in model_fields:
    return tool  # 无 url 参数的工具（如 tavily_search）无需守卫

original_run = getattr(tool, "_run", None)
original_arun = getattr(tool, "_arun", None)
if original_arun is None:
    return tool  # 无异步入口，跳过（MCP 工具均为 StructuredTool，正常不会走到）
```

- **探测方式**：不看工具名（名字不可靠），而是看 `args_schema.model_fields` 里有没有 `url` 参数——**按行为特征识别**，`fetch` / `tavily_extract` / `tavily_crawl` / `tavily_map` 都会命中，未来新增的 URL 类工具也自动被覆盖。这是"面向接口编程"的实用变体：在没法改上游类的场景下用鸭子类型探测。
- **包装方式**：替换实例的 `_run` / `_arun` 方法（不是创建子类），`@wraps` 保留元信息。同步/异步两个入口都包，因为 LangChain 从任一入口调用都合法；只有异步入口的（正常情况）也接受。
- **拦截行为**：URL 校验失败**返回错误文案而不是抛异常**（`app/ai_service/mcp_manager.py:149-153`）：

```python
def _guard_error(url, err: Exception) -> str:
    return (
        f"拒绝抓取不安全地址: {str(url)[:200]} — {err}。"
        "仅允许公网 http/https 地址，请提示用户更换为合法外网 URL。"
    )
```

  为什么不给异常：与 `langchain-mcp-adapters` 的 `handle_tool_errors=True` 语义一致——LLM 以普通工具结果看到"拒绝原因"，可以自纠错（提示用户换链接），Agent 不中断。文案里还写了"请提示用户更换为合法外网 URL"，直接指导模型的下一步动作。URL 截断 200 字符防超长输入刷日志/刷上下文。
- **测试**见 8.8.1（`tests/test_smoke.py:116-160`）。

---

## 8.8 安全与审计

### 8.8.1 SSRF 防护：为什么 fetch 工具必须有这一层

**SSRF（Server-Side Request Forgery，服务端请求伪造）**：攻击者诱导**服务器**去请求一个本不可达的地址，把服务器当作内网探测/访问的跳板。经典目标：
- `http://169.254.169.254/...` —— **云元数据服务**（AWS/GCP/阿里云的实例元数据），可能泄露临时凭证，是云上 SSRF 的头号目标；
- `http://127.0.0.1:6379` / `http://192.168.x.x` —— 内网服务（Redis 未授权访问、管理后台、数据库 HTTP 接口）；
- `http://0.0.0.0`、`http://[::1]` —— 回环的变体写法。

**为什么 Agent 项目尤其危险**（`app/utils/ssrf_guard.py:6-10` 的注释说得很准确）：LLM Agent 的抓取工具是 SSRF 的 **agent 变体**——
1. 攻击面从"接口参数"变成"自然语言"：任意注册用户发一条聊天消息就能诱导模型抓任意 URL；
2. 更隐蔽的**间接提示注入**：恶意指令藏在 RAG 文档/网页里，模型读到后"自己决定"去抓内网地址，用户全程无感；
3. 抓取结果会作为工具文本**回传进对话**（甚至被模型复述给攻击者）——等价于服务器的任意内网探测 + 数据外带。**所以守卫必须加在工具执行的边界上，不能指望模型/提示词自律。**

守卫实现（`app/utils/ssrf_guard.py`）三层校验：

```python
# app/utils/ssrf_guard.py:73-89（第一、二层：协议 + 字面 IP）
parsed = urlparse(url.strip())
if parsed.scheme not in ("http", "https"):
    raise ValueError(f"仅允许 http/https 协议，收到: {parsed.scheme or '无协议'}")

host = parsed.hostname
if not host:
    raise ValueError(f"URL 缺少主机名: {url[:200]}")

# 主机名本身是字面 IP → 直接校验（支持 IPv6 字面量）
try:
    ipaddress.ip_address(host)
except ValueError:
    pass  # 非字面 IP，走 DNS 解析
else:
    if is_blocked_ip(host):
        raise ValueError(f"禁止访问私网/保留地址: {host}")
    return
```

```python
# app/utils/ssrf_guard.py:91-102（第三层：DNS 解析后校验）
try:
    infos = socket.getaddrinfo(host, None)
except socket.gaierror as e:
    raise ValueError(f"域名解析失败: {host}（{e}）")

ips = {info[4][0] for info in infos}
if not ips:
    raise ValueError(f"域名未解析出任何 IP: {host}")
for ip in ips:
    if is_blocked_ip(ip):
        raise ValueError(f"域名 {host} 解析到禁止访问的地址: {ip}")
```

三层分别是：
1. **协议白名单**：只允许 `http`/`https`——挡掉 `file://`（读本地文件）、`gopher://`、`javascript:` 等协议走私；
2. **字面 IP 直接校验**：`http://127.0.0.1/` 这类不带域名的直接拦；
3. **DNS 解析后校验**：域名可能解析到内网（如内网 DNS 或攻击者控制的域名指向 `169.254.169.254`）——`getaddrinfo` 拿到全部 A/AAAA 记录，**任一 IP 命中禁止段就拒绝**（`app/utils/ssrf_guard.py:14-15` 注释："域名解析为多 IP 时按'任一命中禁止段即拒绝'处理（防绕过）"）。

禁止段清单（`app/utils/ssrf_guard.py:24-40`）覆盖 IPv4 + IPv6 共 15 个网段：0.0.0.0/8、10/8、100.64/10（运营商 NAT）、127/8、169.254/16（云元数据）、172.16/12、192.168/16、198.18/15（基准测试段，也是某些代理 fake-IP 段）、224/4（组播）、240/4（保留）、::1、::/128、fc00::/7、fe80::/10、ff00::/8。

**fail-closed 原则**（`app/utils/ssrf_guard.py:43-57`）：`is_blocked_ip` 对无法解析的 IP 一律返回 `True`（视为不安全）——校验器自己出问题时，选择"拒绝"而不是"放行"。

**残余风险**（`app/utils/ssrf_guard.py:12-15` 注释主动承认）：
- **DNS rebinding**：校验时刻解析到公网 IP，工具真正发起请求时 DNS 被换成内网 IP——守卫与请求之间存在**竞态窗口**（TOCTOU）。注释说明彻底防御需在连接层（如代理）再次校验；当前架构的缓解是：校验刚做完就调用（窗口小），且本项目的抓取最终由 MCP 子进程发起（多一层进程边界）。
- 域名解析依赖本机 DNS，代理环境的 fake-IP（如 198.18.x.x）会误伤——测试里用 monkeypatch 固定 DNS 返回规避（见下）。

**测试覆盖**（`tests/test_smoke.py:21-76`）：纯逻辑、无外部依赖，CI 可跑。
- 拦截用例（`tests/test_smoke.py:26-43`）：`127.0.0.1`、`localhost`、`169.254.169.254`、`10.0.0.5`、`172.16.0.1`、`192.168.1.1`、`[::1]`、`0.0.0.0`、`ftp://`、`javascript:`、`file://`、空串、None —— 全部必须 `raise ValueError`；
- 放行用例（`tests/test_smoke.py:45-58`）：`8.8.8.8`、`1.1.1.1` 直接放行；`example.com` 用 monkeypatch 伪造 `getaddrinfo` 返回公网 IP（注释说明真实环境可能被代理 fake-IP 污染，测试要确定性）；
- DNS 路径拦截（`tests/test_smoke.py:60-67`）：域名解析到 `127.0.0.1` → 必须拦；
- `extract_url_arg` 三种入参形态（`tests/test_smoke.py:69-76`）：kwargs、位置 dict、无 url 返回 None。
- MCP 包装的端到端测试（`tests/test_smoke.py:116-160`）：伪造一个 `args_schema` 含/不含 `url` 的 FakeTool，验证"含 url 的被包装且调用时拦截私网、公网放行（mock DNS）；不含 url 的不被包装"（`tests/test_smoke.py:160` 起的断言）。

### 8.8.2 工具调用审计：谁在什么时候写什么

**模型** `app/models/tool_audit.py`，对应 MySQL 表 `tool_call_audit`。记录字段（`app/models/tool_audit.py:27-52`）：

| 字段 | 类型 | 含义 |
| :--- | :--- | :--- |
| `id` | BigInteger PK 自增 | 审计行 ID |
| `request_id` | String(32), index | 请求链路 ID（复用 model_trace 的 contextvar；后台任务可能为空） |
| `user_id` / `session_id` | String(36) | 归属（按 user+时间建复合索引） |
| `tool_name` | String(50), index | 工具名 |
| `params_json` | Text | **入参预览，截断 500 字符** |
| `result_preview` | Text | **结果预览，截断 500 字符** |
| `latency_ms` | Integer | 耗时（毫秒） |
| `success` | Boolean | 成败 |
| `created_at` | DateTime server_default now() | 落库时间 |

设计要点：只存**截断预览**（500 字符）不存完整内容——审计表不能变成敏感数据（笔记正文、邮件正文）的第二副本；只有 INSERT/SELECT 没有 UPDATE/DELETE（`app/models/tool_audit.py:9-10` 注释）——审计日志可追加、不可篡改。索引按"用户+时间"和"工具名"建（`app/models/tool_audit.py:48-52`），对应两种追溯场景：问"某用户某时段干了什么"和问"某工具最近失败率"。

**写入链路**（`app/ai_service/agent_middleware.py:106-160`）：审计由中间件的 `before_tool` / `after_tool` 钩子**配对**写入：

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

- **为什么用 `deque` + 配对**：`before_tool` 才能拿到入参，`after_tool` 才能拿到结果和耗时——一行审计需要两边的信息，所以 before 入队、after 出队（FIFO 配对）。同一请求内多个工具串行/并行调用时，deque 保证按调用顺序配对。
- **为什么用 `ContextVar`**：FastAPI 的并发请求跑在同一事件循环里，全局 deque 会串台（A 用户的入参配 B 用户的结果）；ContextVar 是 asyncio 下的"每请求隐式上下文"，天然隔离（`app/ai_service/agent_middleware.py:107` 注释："default=None 避免并发请求共享同一 deque"）。**注意**：deque 本身仍是可变对象，并行工具调用（同一请求内）的配对顺序可能与实际完成顺序不一致——当前工具调用基本串行（ReAct 循环），⚠️ 这是潜在边界。
- **钩子触发方**：`app/ai_service/stream.py` 在 `on_tool_start` / `on_tool_end` / `on_tool_error` 事件里 `mw.trigger("before_tool"/"after_tool", {...})`（`app/ai_service/stream.py:150-197`），其中 `output` 经 `_safe_str` 序列化 + **500 字符截断**（`app/ai_service/stream.py:16-28`）——截断发生两次（钩子上下文一次、落库字段一次），双保险。
- **落库异步化**（`app/ai_service/agent_middleware.py:123-155`）：`after_tool` 里用 `spawn_background_task(_write_audit(row))` 把写库丢进后台任务，失败仅 warning——**审计不能拖慢/打断主链路**。`_write_audit` 延迟导入 `async_session_factory` 避免循环依赖（`app/ai_service/agent_middleware.py:146-147`）。
- 时机总结：**每次工具调用 = before 钩子记录入参 → 工具执行 → after 钩子记录结果/耗时/成败 → 异步 INSERT 一行**。代价是工具"中途崩溃/超时被杀"时 before 有记录、after 没有，审计表里不会出现这行（没有 orphan 兜底逻辑）——⚠️ 待确认是否可接受。

### 8.8.3 邮件限流：进程内滑动窗口算法

实现在 `agent_tools.py` 顶部（`app/ai_service/agent_tools.py:49-65`）——**不在 `app/core/rate_limit.py`**（那个文件是另一套 API 端点限流，见 8.8.4）：

```python
# 每用户发送记录（user_id -> [发送时刻时间戳]），进程内滑动窗口；
# 多进程/多机部署时需改用 Redis 等共享存储
_email_send_history: dict = {}


def _email_rate_allowed(user_id: str, limit: int, window_sec: int = 3600) -> bool:
    """检查每用户每小时发送上限（仅检查不计数，发送成功后再记录）"""
    now = time.time()
    history = _email_send_history.setdefault(user_id, [])
    while history and history[0] <= now - window_sec:
        history.pop(0)
    return len(history) < limit


def _email_send_record(user_id: str) -> None:
    """记录一次成功发送（供限流窗口使用）"""
    _email_send_history.setdefault(user_id, []).append(time.time())
```

**滑动窗口算法**：每个用户维护一个**时间戳列表**。
- 检查时（`_email_rate_allowed`）：从列表头开始，把所有"早于 `now - 3600s`"的时间戳弹出（`pop(0)`）——这样列表里永远只剩窗口内的记录；再看长度是否 `< limit`。
- 记录时（`_email_send_record`）：只追加 `time.time()`。
- **和固定窗口的区别**：固定窗口（如"每小时的 0-59 分"）在窗口边界可被"59 分发 10 封 + 00 分发 10 封"绕过（瞬时 20 封）；滑动窗口用"过去连续 3600 秒"定义窗口，不存在边界突刺。
- **复杂度**：旧记录惰性清理（只在检查该用户时 pop），均摊 O(1)/次；列表长度受 limit 约束不会无限涨（被拒绝时不记录）。
- **"仅检查不计数，发送成功后再记录"** 的顺序（`:55`, `:549`）：先 `_email_rate_allowed` 检查 → 真的发出去 → `_email_send_record`。**为什么**：失败的发送（SMTP 挂了）不该消耗用户配额；反过来若发送前就计数，用户在服务故障期间会被"骂着"用完额度。这个顺序还天然防止了"检查通过但发送失败后反复重试"的额度泄漏。
- **调用点**：`send_email` 工具内（`app/ai_service/agent_tools.py:520-523`），配额读配置 `security.email_rate_limit_per_hour`（默认 10）。
- **多进程为什么必须换 Redis**（注释 + `config/agent.yaml:296` 都写了）：`_email_send_history` 是**进程内内存**——uvicorn 起 4 个 worker 就是 4 份独立字典，实际上限变成 `4 × 10 = 40 封/小时`，且用户请求被负载均衡到哪个 worker 有随机性，限流状态不一致。换成 Redis 的方案：用 `INCR + EXPIRE` 的固定窗口（项目里已有实现，见 8.8.4）或 `ZADD + ZREMRANGEBYSCORE` 的 Redis 版滑动窗口（`ZSET` 存时间戳，天然就是本实现的分布式版本）。这也写进了项目对"多实例部署改造"的已知局限清单。

> 另一个名字相近的文件：`app/core/rate_limit.py` 的模块 docstring 叫"令牌桶限流模块"，但实现是 **Redis 固定窗口计数**（"令牌桶算法简化版 - 固定窗口计数"，`app/core/rate_limit.py:48`）。它管的是 **API 端点**级别的防护，与邮件的进程内滑动窗口是两套独立机制。任务书里"`rate_limit.py`（邮件限流，进程内滑动窗口）"的描述与代码不符——以代码为准。

### 8.8.4 API 端点限流：Redis 固定窗口（rate_limit.py 补充说明）

虽然不属于"工具系统"，但既然排除了误解、顺手补全：`app/core/rate_limit.py` 给路由提供 `Depends(rate_limit(...))` 依赖（`app/core/rate_limit.py:120-181`），双层级：

- **全局限流** 100 次/分钟/用户（`GLOBAL_RATE_LIMIT`，`:34`）；
- **接口级限流** 按端点配置，**最长前缀匹配**（`ENDPOINT_RATE_LIMITS`，`:22-28`；匹配逻辑 `:96-117`）：如 `/api/v1/chat` 10 次/分钟、`/api/v1/auth/send-code` 10 次/分钟（比其前缀 `/api/v1/auth` 的 5 更具体、优先命中）、默认 30 次/分钟。
- 实现：`INCR`（key 带分钟窗口号 `current_time // 60`，`:63-64`）+ 首次 `EXPIRE 61s`（`:69-70`），超限返回 429（`:172-179`）。
- 未认证请求（登录/注册）用 `anon:{客户端IP}` 作标识（`:153-159`）——否则"登录防暴力破解"限流对未登录用户无效。
- 调用点：`app/routers/chat.py:120`、`app/routers/user.py:64/111/214` 等（`dependencies=[Depends(rate_limit(endpoint_limit=N))]`）。
- 与邮件滑动窗口的对比：Redis 固定窗口**跨进程一致**但存在窗口边界突刺；本项目对端点限流选择了"简单 + 分布式"，对邮件选择了"精确 + 单进程"——**精度与部署复杂度按场景取舍**。

### 8.8.5 副作用工具的四道防线（汇总）

以 `send_email` 为例，安全设计不是某一处代码，而是四层叠加：

1. **docstring 层**：强制调用语气 + 收件人确认规则（`app/ai_service/agent_tools.py:490-501`）；
2. **系统提示词层**：第五节工具说明 + 第六节邮箱规则 + 第七节安全规则（内容即数据、拒绝未授权操作）（`prompts/main_prompt.txt:64-98`）；
3. **代码校验层**：正则/长度/枚举校验 + 每小时限流（`app/ai_service/agent_tools.py:503-523`）；
4. **自动化降级层**：`no_retry_tools` 禁止 L2 自动重试（`config/agent.yaml:39-40`）+ M15 错误脱敏。

---

## 8.9 本章知识点速查表

| 知识点 | 一句话要点 | 代码位置 |
| :--- | :--- | :--- |
| `@tool` 装饰器 | 函数 → `StructuredTool`；name=函数名，description=整个 docstring，args_schema=Pydantic 推断 | `app/ai_service/agent_tools.py:76` |
| args_schema 生成 | `validate_arguments` 把签名编译成 Pydantic 模型；一份 schema 两用（给模型看 + 校验入参） | langchain-core `tools/base.py:263` |
| docstring 即提示词 | 裸 `@tool` 下 `parse_docstring=False`，Args 段不进口令参数 schema，整段进 description | langchain-core `tools/base.py:187-193` |
| JSON Schema 到模型 | `tool_call_schema` → `convert_to_openai_tool` → `function.parameters`（OpenAI function calling 格式） | langchain-core `utils/function_calling.py:515` |
| 闭包工具 | 工厂函数内定义，捕获 user_id/service，实现**权限不可越权** | `app/ai_service/agent_tools.py:152-184` |
| 请求级缓存 | `_user_cache` 生命周期=工具实例=单请求，天然隔离用户 | `app/ai_service/agent_tools.py:184` |
| 内容截断三件套 | 截断 + 明确提示 + 与下游上限对齐（50000 笔记 ↔ 50000 邮件正文） | `app/ai_service/agent_tools.py:255`, `:42` |
| 工具失败返回文本 | 不抛异常 → 模型在循环内自纠错；与 MCP `handle_tool_errors=True` 同思想 | `app/ai_service/agent_tools.py:262-263` |
| M15 脱敏 | 异常细节进日志，返回值只给类别级提示 | `app/ai_service/agent_tools.py:458-461` |
| 外发副作用禁令 | `no_retry_tools: [send_email]` 防 L2 整步重跑重复发送 | `config/agent.yaml:39-40` |
| 两层重试区分 | email_service 内部 SMTP 瞬时错误重试（安全） vs L2 整步重跑（禁止） | `app/services/email_service.py:163-191` |
| 工具注册表 | 三个字典：组→名字、内置元数据、动态工具对象；内置只存名字（实例是闭包） | `app/ai_service/tool_registry.py:25-28` |
| 冲突检测 | 内置 + 动态统一命名空间，重名 `raise ValueError`（fail fast） | `app/ai_service/tool_registry.py:56-59` |
| 幂等守卫陷阱 | `if _groups: return` 的守卫会被 MCP 先注册的空组骗过 → 必须先 init | `app/ai_service/tool_registry.py:117`, `mcp_manager.py:42-45` |
| 关键词路由 | 纯子串匹配、大小写敏感；命中即追加组；default_groups 起点 | `app/ai_service/agent_runner.py:41-60` |
| 全量兜底权衡 | 可用性优先：核心工具全量加载；重工具（ppt/tts/translate/compute）关键词触发，控 schema 数量降幻觉 | `config/agent.yaml:168-178` |
| 空结果兜底 | 解析出零工具 → 回退全量，绝不出现"零工具 Agent" | `app/ai_service/agent_tools.py:704-707` |
| 规划器工具清单 | 从 `tool_groups` + MCP 动态名自动生成，新工具自动同步 | `app/ai_service/plan_execute_agent.py:76-99` |
| MCP 协议 | 统一 JSON-RPC 暴露外部能力；角色 Host/Client/Server；M+N 替代 M×N | `app/ai_service/mcp_manager.py:1-16` |
| stdio transport | Client 拉起子进程（npx/uvx），stdin/stdout 走 JSON-RPC | `config/agent.yaml:273-278`, `:287-291` |
| 连接字典纯净化 | 自定义键（tools_include/enabled）不能进连接字典，否则 `**kwargs` TypeError | `app/ai_service/mcp_manager.py:61-69` |
| `${VAR}` 展开 | yaml.safe_load 不展开，手动 `os.path.expandvars` | `app/ai_service/mcp_manager.py:70-72` |
| 白名单过滤 | `tools_include` 限制 server 暴露面，升级不加权限 | `app/ai_service/mcp_manager.py:113-117` |
| 降级策略 | 单 server 失败只跳过自己，主流程不受影响 | `app/ai_service/mcp_manager.py:106-111` |
| MCP 生命周期 | `init_mcp` 独立后台任务与模型加载并行；close 幂等（0.3.x 无持久连接） | `main.py:221-241`, `:306-307` |
| SSRF | 服务端请求伪造；Agent 场景 = 自然语言诱导 + 间接提示注入 | `app/utils/ssrf_guard.py:6-10` |
| SSRF 三层校验 | 协议白名单 → 字面 IP → DNS 解析后校验（多 IP 任一命中即拒） | `app/utils/ssrf_guard.py:73-102` |
| fail-closed | 无法解析的 IP 一律视为不安全（拒绝优先） | `app/utils/ssrf_guard.py:53-57` |
| DNS rebinding 残余风险 | 校验与请求间的竞态窗口，需连接层再校验 | `app/utils/ssrf_guard.py:12-15` |
| 鸭子类型守卫包装 | 用 `args_schema.model_fields` 探测 `url` 参数，替换 `_run`/`_arun` | `app/ai_service/mcp_manager.py:127-180` |
| 工具审计 | `tool_call_audit` 表；before/after 钩子配对写（deque + ContextVar）；仅 INSERT/SELECT；500 字符预览 | `app/models/tool_audit.py`, `app/ai_service/agent_middleware.py:106-160` |
| 审计异步化 | `spawn_background_task` 落库，失败仅 warning，不阻塞链路 | `app/ai_service/agent_middleware.py:139-155` |
| 进程内滑动窗口 | 每用户时间戳列表，惰性清理过期项；成功后计数 | `app/ai_service/agent_tools.py:49-65` |
| 多进程限流失效 | 每 worker 独立字典 → 上限放大 N 倍；需 Redis（ZSET/INCR）共享 | `app/ai_service/agent_tools.py:50-51` |
| 端点限流 | Redis INCR+EXPIRE 固定窗口；最长前缀匹配；未登录按 IP | `app/core/rate_limit.py:40-117` |

---

## 自测题

<details>
<summary>1. 一个普通 async 函数加上 @tool 之后，LLM 看到的 name、description、参数 schema 分别从哪里来？</summary>

**答案要点**：
- name = `func.__name__`（除非显式传 name）；
- description = `inspect.getdoc(func)`，即**整个 docstring**；
- args_schema = 由 `inspect.signature` + 类型注解经 Pydantic `validate_arguments` 推断出的模型（langchain-core `tools/base.py:263` 的 `create_schema_from_function`），模型通过 `tool_call_schema` → `convert_to_openai_tool` 得到 JSON Schema；
- 加分点：裸 `@tool` 时 `parse_docstring=False`，docstring 的 Args 段**不会**变成参数级描述，只是 description 文本的一部分；要用 `Annotated` 或 `parse_docstring=True` 才有参数级描述。
</details>

<details>
<summary>2. 为什么工具要写成 create_agent_tools 里的闭包，而不是全局函数 + user_id 参数？</summary>

**答案要点**：
- 安全：user_id 焊死在闭包里，模型无法通过参数越权（提示词注入也改不了）；
- service 实例（note_service 等）同样注入闭包，工具不需要全局单例；
- 代价：实例不能跨请求复用/预注册，所以注册表只登记名字（`tool_registry.py:11-13`）；
- 例外：无用户上下文的工具（translate/wolfram）是模块级单例，可以共享。
</details>

<details>
<summary>3. search_notes_tool 的返回格式为什么重要？前端卡片是怎么拿到笔记标题和 ID 的？</summary>

**答案要点**：
- 格式：`[score] ID:{id} | {title}\n{content[:200]}...`，多篇用 `\n\n---\n\n` 连接（`agent_tools.py:233-237`）；
- ID 是后续 get_note_content_tool / update_note_tool 的唯一入口，截断 200 字保护上下文；
- 前端卡片**不直接解析工具输出**：系统提示词第八节强制模型改写成「找到 N 篇…」+「N. 标题 - 摘要」格式，前端 `front/src/utils/noteSearchParser.ts:43` 的正则解析模型的回复；`extractNoteId` 兜底兼容 `ID:xxx`；
- 所以改格式会同时影响 模型抽取 → 后续工具调用 → 前端渲染 三层。
</details>

<details>
<summary>4. get_note_content_tool 的 MAX_CONTENT_CHARS = 50000 为什么是这个值？截断后为什么必须提示？</summary>

**答案要点**：
- 保护模型上下文（config 里 model_context_size 32768 token），防止超长笔记打爆窗口；
- 与 send_email 的 `_MAX_EMAIL_BODY_CHARS = 50000`（`agent_tools.py:42`）刻意对齐——保证"取全文 → 发邮件"管道不被邮件侧校验卡死；
- 截断提示是给**模型**看的：不提示，模型会以为拿到全文并承诺"已发送完整内容"，产生事实性错误；提示文件本身就是行为控制的一部分。
</details>

<details>
<summary>5. send_email 为什么被放进 no_retry_tools？它内部不是也有重试吗，矛盾吗？</summary>

**答案要点**：
- 不矛盾，是两层：email_service 内部对 SMTPConnectError/SMTPTimeoutError 指数退避重试（同一次发送内、安全）；L2 修复是**整步重跑**，会重新调用工具 → 可能重复发信；
- 邮件是外发不可撤销动作，"失败"可能是"已发出但后续环节报错"，重试的代价（重复骚扰收件人）高于不重试；
- 除 `no_retry_tools` 外，send_email 还有 docstring 强制语气、系统提示词确认流程、格式校验、每小时限流四道防线。
</details>

<details>
<summary>6. tool_registry 的幂等初始化守卫有什么坑？mcp_manager 怎么绕过的？</summary>

**答案要点**：
- 守卫是 `if tool_registry._groups: return`（`tool_registry.py:117`）；
- 若 MCP 工具先注册，`register_tool` 会自动创建 "mcp" 组，`_groups` 非空 → 守卫误判"已初始化"，内置组永远不会注册；
- 所以 `mcp_manager.start()` 在拉起任何 server 之前先显式调 `init_tool_registry()`（`mcp_manager.py:56-57`），并由 docstring 记录这个顺序约定；
- 更稳的替代：独立 bool 标志位。另外这个设计意味着 **改 agent.yaml 必须重启**（注册表启动期定型）。
</details>

<details>
<summary>7. MCP 在本项目里为什么用 stdio？tools_include 白名单解决什么问题？单个 server 连不上会怎样？</summary>

**答案要点**：
- stdio = client 拉起子进程（npx / uvx）走标准输入输出 JSON-RPC：零网络配置、本机隔离、部署简单；代价是同机、有进程启动开销、依赖 Node/Python 工具链；
- 白名单限制 server 暴露的工具面（tavily 5 个只启用 2 个），避免上游升级悄悄引入写操作/任意 URL 工具；
- 单 server 失败在 `_load_server` 里 catch 后跳过并记日志，其他 server 与 Agent 主流程不受影响；连构造都失败由 `main.py:init_mcp` 兜底；MCP 是增强能力，永远不能拖垮主流程；
- 加分点：`mcp<2` 版本钉死是因为 mcp SDK 2.x 移除 McpError 导致 ImportError；`${TAVILY_API_KEY}` 由 `os.path.expandvars` 手动展开（yaml 不展开）。
</details>

<details>
<summary>8. SSRF 守卫具体校验哪几层？为什么说 DNS rebinding 是残余风险？</summary>

**答案要点**：
- 三层：① 协议只允许 http/https；② host 是字面 IP 时直接查禁止段；③ 域名走 `getaddrinfo` DNS 解析，**任一**解析出的 IP 命中禁止段即拒绝（防多 IP 绕过）；无法解析的 IP 一律视为不安全（fail-closed）；
- 禁止段含 169.254.0.0/16（云元数据）、127/8、10/8、172.16/12、192.168/16、IPv6 回环/ULA/链路本地等；
- DNS rebinding：校验时域名解析到公网，真正发请求时 DNS 被换成内网 → 校验与请求之间的 TOCTOU 竞态；彻底防御需在连接层（代理）二次校验；
- 测试覆盖：`tests/test_smoke.py:21-76`（拦截/放行/DNS 路径）与 `:116-160`（MCP 工具包装：含 url 被包、不含 url 不包、私网拦截、公网放行）。
</details>


---

➡️ 上一章：**[第 7 章 AI Agent 编排](07-AI-Agent编排.md)** ｜ 下一章：**[第 9 章 RAG 检索管线](09-RAG检索管线.md)**
