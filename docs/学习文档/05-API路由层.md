# 第 5 章 API 路由层

> 对应代码：`app/routers/` 全目录（12 个文件，约 3200 行）+ 路由注册段 `main.py:430-470`
> 上游依赖：`app/schemas/*`（请求/响应模型）、`app/utils/auth_utils.py`（JWT 与鉴权依赖）、`app/core/success_response.py` / `app/core/failed_response.py`（统一响应封装）、`app/core/rate_limit.py`（限流依赖）、`app/utils/file_handler.py`（上传校验）
> 下游：`app/services/*`（业务逻辑，详见第 6 章）、`app/ai_service/*`（Agent 编排，详见第 7 章）

## 本章导读

API 路由层是"HTTP 世界"与"业务世界"之间的唯一关口：它把 URL、方法、请求头、请求体翻译成函数调用，再把函数返回值翻译成 HTTP 响应。本章要回答的问题：

- 66 个端点是如何被组织进 12 个文件、又有哪些共同约定？（5.1 全 API 一览表）
- `APIRouter` / `include_router` / `tags` / `/api/v1` 前缀分别解决了什么问题？（5.1）
- 一次请求进来，`Depends` 到底按什么顺序、在哪些层执行？JWT 在哪一层解码？（5.2）
- **`POST /chat/query` 这条 968 行的主链路**：为什么它刻意不用 `Depends(get_db)`？SSE 是怎么从生成器一步步 yield 到浏览器的？客户端断开时发生了什么？（5.3，本章重点，约占 1/3 篇幅）
- 文件上传、鉴权下载、流式响应三种"非 JSON 响应"各自怎么写？（5.3 / 5.7 / 5.10）
- 统一响应格式 `{code, message, data, request_id}` 与全局异常处理器如何配合？（5.13）

阅读建议：先扫 5.1 的全景表和 5.2 的依赖注入机制，再精读 5.3（chat.py），其余路由文件（5.4~5.12）按"角色 → 端点表 → 关键实现 → 设计动机 → 知识点"五段式快速过一遍。业务逻辑的具体实现属于第 6 章，Agent 编排属于第 7 章，本章只在必要处一句话带过。

---

## 5.1 全局视角：路由如何组织

### 5.1.1 应用装配：从 FastAPI() 到 include_router

路由的"总装配车间"是 `main.py`。第一步创建应用实例：

```python
# main.py:369-374
app = FastAPI(
    title="RAG LearnLittle",
    description="AI 驱动的个人知识管理工具 — 智能笔记助手 API",
    version="1.0.0",
    lifespan=lifespan,
)
```

**在干什么**：创建 FastAPI 应用，挂载 `lifespan` 生命周期（启动时做模型加载、MySQL/Redis 连接等后台初始化，这一段详见第 3/6 章）。
**为什么这么写**：`title`/`description`/`version` 三个字段直接决定 Swagger UI（`/docs`）与 OpenAPI JSON（`/openapi.json`）的展示内容；`lifespan` 取代了老式的 `@app.on_event("startup")`，是 FastAPI 官方推荐的现代写法。
**换个写法会怎样**：如果把初始化直接写在模块顶层，导入 `main` 模块就会触发模型加载，测试与 Alembic 迁移都会被拖慢；用 lifespan 则只在真正启动服务时执行。

第二步是注册路由（本章的核心装配段）：

```python
# main.py:432-463
from app.routers import (
    health, user, chat, note_router, category_router, knowledge_router,
    review_router, note_template_router, usage,
    ppt_router, ppt_template_router, tts_router,
)

# 健康检查（不需要认证）
app.include_router(health.router, tags=["Health"])

# 业务路由（统一 /api/v1 前缀）
API_PREFIX = "/api/v1"

app.include_router(user.router, prefix=API_PREFIX, tags=["User & Auth"])
app.include_router(chat.router, prefix=API_PREFIX, tags=["Chat"])
app.include_router(note_router.router, prefix=API_PREFIX, tags=["Note"])
app.include_router(category_router.router, prefix=API_PREFIX, tags=["Category"])
app.include_router(knowledge_router.router, prefix=API_PREFIX, tags=["Knowledge"])
app.include_router(review_router.router, prefix=API_PREFIX, tags=["Review"])
app.include_router(note_template_router.router, prefix=API_PREFIX, tags=["Note Template"])
app.include_router(usage.router, prefix=API_PREFIX, tags=["Usage"])
app.include_router(ppt_router.router, prefix=API_PREFIX, tags=["PPT"])
app.include_router(ppt_template_router.router, prefix=API_PREFIX, tags=["PPT"])
app.include_router(tts_router.router, prefix=API_PREFIX, tags=["TTS"])
```

**在干什么**：把 12 个模块各自导出的 `router` 对象挂到应用上，业务路由统一加 `/api/v1` 前缀，并给每组路由打上 Swagger 标签。
**为什么这么写**：
- 每个路由文件内部**不写前缀**（`app/routers/chat.py:42` 只有一句 `router = APIRouter()`），前缀集中在这一处声明——以后要升版本（`/api/v2`），改一行即可。
- 健康检查刻意**不加前缀**（`main.py:448`）：K8s/负载均衡探针通常约定打在 `/health`、`/ready` 根路径，且 `/metrics` 是 Prometheus 抓取目标，加版本号反而别扭。
- `ppt_router` 与 `ppt_template_router` 共用 `tags=["PPT"]`：Swagger 里两个文件会被折叠进同一组，因为对使用者来说它们属于同一业务域。

**换个写法会怎样**：若在每个路由文件里写死 `APIRouter(prefix="/api/v1/chat")`，路径前缀就会散落在 12 个文件里，改版本要全局搜索替换，且同一文件无法被以不同前缀挂载两次（测试时常用这种技巧）。

应用挂载的其余部分（StaticFiles 头像目录）在 `main.py:465-469`：

```python
# main.py:465-469
avatar_dir = os.path.join("data", "avatars")
os.makedirs(avatar_dir, exist_ok=True)
app.mount("/static/avatars", StaticFiles(directory=avatar_dir), name="avatars")
```

**在干什么**：把本地上传目录挂成公开静态资源，使 `GET /static/avatars/{user_id}/{file}` 可直接被 `<img>` 标签访问（无需 JWT）。
**为什么这么写**：头像属于"低敏感 + 高频读取"资源，走静态服务让浏览器/CDN 直接缓存；注意对比 5.10 节——PPT/TTS 文件因为含用户笔记内容，**刻意不走静态目录**，必须走鉴权端点。

### 5.1.2 为什么统一 `/api/v1` 前缀

这不是 Spring 式的仪式感，有三个实际收益：

1. **反代/网关分流**：Nginx 只需按 `location /api/` 转发到后端，`/static/`、`/docs` 各走各的规则，前端 SPA 的其它路径全部 fallback 到 `index.html`。
2. **版本演进空间**：URL 版本号是兼容性契约。将来 `/api/v2/chat/query` 改请求体字段时，老客户端打 v1 不受影响。
3. **前后端对齐锚点**：前端把前缀收敛到一处（`front/src/api/endpoints.ts` 顶部 `const API_PREFIX = '/api/v1'`），路径字典与后端严格一一对应，改路由只改一处。

### 5.1.3 `APIRouter` 的声明方式与 tags

本项目的声明风格统一为：

```python
router = APIRouter()          # 文件级单例，不带 prefix / tags

@router.post("/chat/query", summary="Agent 流式对话",
             dependencies=[Depends(rate_limit(endpoint_limit=10))])
async def chat_query(...):
    ...
```

**在干什么**：`APIRouter` 是一个"迷你 FastAPI 应用"，只收集路由、不监听端口。`include_router` 时把收集到的路由展开注册到真正的 app 上。
**为什么这么写**：
- `summary="..."` 会显示在 Swagger 列表页每条端点的右侧，是"给人看的接口名"；配合函数 docstring（自动成为 Swagger 的详细描述）几乎零成本地生成可读文档。
- `tags` 在 `include_router` 统一给，避免每个 `@router.get` 重复；Swagger 会按 tag 分组成可折叠的区块。tags 只是字符串，**没有 `openapi_tags` 元数据声明**（`main.py:369-374` 未传该参数）——所以 Swagger 里看不到每个分组的描述文字，这是可以做的小改进。
- 路由**装饰器里写完整子路径**（`"/chat/query"` 而不是 `"/query"`），是为了与 `include_router(prefix=...)` 配合时只在一处定义版本前缀；虽然 `APIRouter(prefix="/chat")` 也能做到，但那样会把"域"拆散在装饰器与构造函数两处。

### 5.1.4 各路由文件的职责边界

| 文件 | 行数 | 职责（一句话） | Swagger tag |
| :--- | ---: | :--- | :--- |
| `app/routers/chat.py` | 967 | 对话主链路：SSE 流式问答、附件、会话管理 | Chat |
| `app/routers/user.py` | 602 | 认证（注册/登录/令牌）与个人信息、头像 | User & Auth |
| `app/routers/knowledge_router.py` | 447 | 知识库文档上传（SSE 进度）/列表/删除 | Knowledge |
| `app/routers/note_router.py` | 327 | 笔记 CRUD、回收站、搜索、批量操作 | Note |
| `app/routers/category_router.py` | 244 | 分类树 CRUD、移动、合并、回收站 | Category |
| `app/routers/tts_router.py` | 145 | TTS 音频下载 + 文件清理函数 | TTS |
| `app/routers/health.py` | 117 | 存活/就绪探针、Prometheus 指标 | Health / 无 |
| `app/routers/note_template_router.py` | 82 | 笔记模板 CRUD | Note Template |
| `app/routers/ppt_template_router.py` | 71 | PPT 模板上传/列表/删除 | PPT |
| `app/routers/ppt_router.py` | 69 | 生成的 PPT 文件下载 | PPT |
| `app/routers/review_router.py` | 69 | 间隔重复回顾：今日/完成/统计 | Review |
| `app/routers/usage.py` | 28 | 模型调用用量与费用汇总 | Usage |
| `app/routers/__init__.py` | 0 | 空文件，使 `app.routers` 成为包 | — |

边界划分的两条潜规则：
1. **按业务域切，不按 HTTP 动词切**。没有"get_router / post_router"这种切法。
2. **路由层只做"翻译 + 编排 + 权限"，不写业务规则**。比如分类"层级不超过 3 级"的校验在 `CategoryService.create_category`（`app/services/category_service.py`）里，路由只负责收参数、调服务、commit、包响应。唯一的重业务在 `chat.py`——因为 SSE 生命周期管理必须发生在路由层（见 5.3.3）。

### 5.1.5 全 API 一览表

共 66 个端点。"鉴权"列为"是"表示依赖 `get_current_user_id`（5.2.3）；"限流"指端点级限流（5.2.5）。

**健康检查（无前缀）**

| 方法 | 路径 | 作用 | 鉴权 |
| :--- | :--- | :--- | :--- |
| GET | `/health` | 存活探针，进程活着即 200 | 否 |
| GET | `/ready` | 就绪探针：初始化完成 + MySQL/Redis 连通才 200 | 否 |
| GET | `/metrics` | Prometheus 指标（`include_in_schema=False`，不出现在 Swagger） | 否 |

**认证与用户（`/api/v1`）**

| 方法 | 路径 | 作用 | 鉴权 | 限流 |
| :--- | :--- | :--- | :--- | :--- |
| POST | `/auth/register` | 注册（邮箱验证码 + 唯一性 + 密码强度 + 播种分类树） | 否 | 5/分 |
| POST | `/auth/send-code` | 发送邮箱验证码（邮箱 60s 冷却 + IP 10 次/时） | 否 | 10/分 |
| POST | `/auth/login` | 登录，返回 Access+Refresh，5 次失败锁 15 分钟 | 否 | 5/分 |
| POST | `/auth/logout` | 登出：Access 进黑名单 + 撤销 Refresh/设备会话 | 是 | 全局 |
| POST | `/auth/refresh` | 刷新令牌（Rotation：旧 Refresh 立即失效） | 否 | 全局 |
| POST | `/auth/sse-token` | 用 Access 换 60 秒一次性 SSE Token | 是 | 全局 |
| GET | `/auth/sessions` | 活跃设备会话列表 | 是 | 全局 |
| DELETE | `/auth/sessions/{device_id}` | 撤销指定设备会话 | 是 | 全局 |
| GET | `/user/me` | 当前用户信息 | 是 | 全局 |
| PUT | `/user/me` | 更新资料（仅 bio；email 被显式拒绝） | 是 | 全局 |
| POST | `/user/me/password` | 改密码（验旧密码 + 撤销所有 Refresh） | 是 | 全局 |
| POST | `/user/change-email` | 修改/绑定邮箱（验证码两步流程） | 是 | 全局 |
| POST | `/file/avatar` | 上传头像（PNG/JPG/WebP ≤5MB） | 是 | 全局 |

**对话（`/api/v1`）**

| 方法 | 路径 | 作用 | 鉴权 | 限流 |
| :--- | :--- | :--- | :--- | :--- |
| POST | `/chat/query` | Agent 流式对话（SSE）**本章重点** | 是 | 10/分 |
| POST | `/chat/rag` | 独立 RAG 查询（一次性返回） | 是 | 10/分 |
| POST | `/chat/files` | 上传聊天附件（图片/视频） | 是 | 10/分 |
| GET | `/chat/files/{file_id}` | 预览/下载附件（Header 或 `?token=` 鉴权） | 手动 | 全局 |
| DELETE | `/chat/files/{file_id}` | 删除未绑定消息的附件 | 是 | 全局 |
| GET | `/chat/sessions` | 会话列表 | 是 | 全局 |
| DELETE | `/chat/sessions/{session_id}` | 删除会话（级联清附件/工具文件） | 是 | 全局 |
| GET | `/chat/{session_id}/messages` | 消息历史（游标分页） | 是 | 全局 |
| PUT | `/chat/{session_id}/title` | 修改会话标题 | 是 | 全局 |

**笔记（`/api/v1`）**

| 方法 | 路径 | 作用 | 鉴权 |
| :--- | :--- | :--- | :--- |
| POST | `/note` | 创建笔记（同步写向量 + 异步标签） | 是 |
| GET | `/note` | 分页列表（按 category_id / category 过滤） | 是 |
| GET | `/note/{note_id}` | 详情 | 是 |
| PUT | `/note/{note_id}` | 更新（同步更新向量） | 是 |
| PUT | `/note/{note_id}/category` | 移动到分类（`category_id` 为查询参数） | 是 |
| DELETE | `/note/{note_id}` | 软删除（进回收站） | 是 |
| POST | `/note/{note_id}/restore` | 从回收站恢复（重建向量） | 是 |
| DELETE | `/note/{note_id}/permanent` | 彻底删除（每用户 30 次/分） | 是 |
| GET | `/note/recycle-bin` | 回收站列表（含剩余清理天数） | 是 |
| POST | `/note/search` | 关键词搜索（MySQL LIKE，非向量） | 是 |
| POST | `/note/batch` | 批量：delete/pin/unpin/move/restore/permanent_delete | 是 |
| POST | `/note/autocomplete` | AI 内联补全（**TODO 占位**） | 是 |
| POST | `/note/write-assistant` | AI 写作辅助（**TODO 占位**） | 是 |

**分类（`/api/v1`）**

| 方法 | 路径 | 作用 | 鉴权 |
| :--- | :--- | :--- | :--- |
| GET | `/category/tree` | 分类树（含子孙 note_count 与未分类统计） | 是 |
| POST | `/category` | 创建（父级归属、≤3 级、同级同名唯一） | 是 |
| PUT | `/category/{category_id}` | 改名/图标/颜色（改父级走 move） | 是 |
| DELETE | `/category/{category_id}` | 软删除（子孙级联，笔记移为未分类） | 是 |
| POST | `/category/{category_id}/move` | 移动父级（循环引用校验） | 是 |
| POST | `/category/{category_id}/restore` | 恢复（级联恢复祖先链） | 是 |
| DELETE | `/category/{category_id}/permanent` | 彻底删除 | 是 |
| POST | `/category/reorder` | 拖拽后批量重排 sort_order | 是 |
| POST | `/category/batch` | 批量 delete/merge/permanent_delete/restore | 是 |
| GET | `/category/recycle-bin` | 回收站分类列表 | 是 |

**知识库 / 回顾 / 模板 / 导出（`/api/v1`）**

| 方法 | 路径 | 作用 | 鉴权 | 限流 |
| :--- | :--- | :--- | :--- | :--- |
| POST | `/knowledge/upload` | 上传文档，SSE 推送处理进度 | 是 | 20/分 |
| GET | `/knowledge/documents` | 文档列表 | 是 | 全局 |
| GET | `/knowledge/documents/{doc_id}` | 文档详情 | 是 | 全局 |
| DELETE | `/knowledge/documents/{doc_id}` | 删除文档（文件 + 向量 + 记录） | 是 | 全局 |
| GET | `/review/today` | 今日待回顾 | 是 | 全局 |
| POST | `/review/{review_id}/complete?quality=` | 标记完成（艾宾浩斯计算下次时间） | 是 | 全局 |
| GET | `/review/stats` | 回顾统计 | 是 | 全局 |
| POST | `/note-template` | 创建笔记模板 | 是 | 全局 |
| GET | `/note-template` | 模板列表 | 是 | 全局 |
| GET | `/note-template/{template_id}` | 模板详情 | 是 | 全局 |
| PUT | `/note-template/{template_id}` | 更新模板 | 是 | 全局 |
| DELETE | `/note-template/{template_id}` | 删除模板 | 是 | 全局 |
| POST | `/ppt-template/upload` | 上传 .pptx 模板（multipart: file+name） | 是 | 全局 |
| GET | `/ppt-template` | PPT 模板列表 | 是 | 全局 |
| DELETE | `/ppt-template/{template_id}` | 删除 PPT 模板 | 是 | 全局 |
| GET | `/ppt/{file_id}` | 下载生成的 PPT | 是 | 全局 |
| GET | `/tts/{file_id}` | 下载 TTS 音频 | 是 | 全局 |
| GET | `/usage/summary` | 模型调用用量/费用汇总 | 是 | 全局 |

> "限流"列的"全局"指未声明端点级限流，仍受 `rate_limit` 的**全局限额 100 次/分/标识**保护（`app/core/rate_limit.py:34`）——只要端点写了 `dependencies=[Depends(rate_limit(...))]`。⚠️ 注意：**没有声明该依赖的端点完全不限流**（如 `/chat/sessions`、`/note` 系列），全局限流只在依赖被注入时生效，详见 5.2.5。

---

## 5.2 依赖注入：Depends 在这套代码里的三种用法

FastAPI 的依赖注入（Dependency Injection）本质是：**在进入端点函数之前，按声明顺序解析一组"前置函数"，把返回值注入参数**。本项目的 `Depends` 有三种典型形态：

| 形态 | 例子 | 语义 |
| :--- | :--- | :--- |
| 参数级依赖 | `user_id: str = Depends(get_current_user_id)` | 返回值注入端点参数 |
| 装饰器级依赖 | `dependencies=[Depends(rate_limit(endpoint_limit=10))]` | 只执行副作用，不要返回值 |
| 依赖的依赖 | `get_current_user_id` 内部再 `Depends(get_db)` | 形成依赖树，FastAPI 负责去重与缓存 |

### 5.2.1 `get_db`：请求级数据库会话

```python
# app/db/database.py:79-109（节选）
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        try:
            yield session
            try:
                await session.commit()
            except Exception as commit_err:
                logger.warning(f"get_db auto-commit 异常（已提交数据不受影响）: {commit_err}")
                ...
        except Exception:
            # 异常路径 rollback
            ...
```

**在干什么**：这是 FastAPI 里标准的"生成器依赖"——`yield` 之前是准备阶段（开 session），`yield` 的值注入端点参数，`yield` 之后是清理阶段（commit / rollback / close）。
**为什么这么写**：每个请求一个独立 `AsyncSession`，天然隔离；同时把"正常结束自动 commit"做成了兜底，路由不写 commit 也能落库。
**换个写法会怎样**：如果全局共享一个 session，并发请求会互相污染事务（SQLAlchemy AsyncSession 非线程安全）；如果不做 auto-commit 兜底，任何忘了写 `await db.commit()` 的路由都会静默丢数据——事实上本项目**处处显式 commit**（见 5.5），auto-commit 只是保险丝：路由已 commit 后，这里的 commit 是一个 autobegin 空事务，是空操作。

### 5.2.2 `get_current_user_id`：JWT 解码发生的那一层

鉴权不是中间件，而是一个普通依赖函数，位于 `app/utils/auth_utils.py:381-449`：

```python
# app/utils/auth_utils.py:381-449（节选）
async def get_current_user_id(
    authorization: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db)
) -> str:
    if not authorization:
        raise BusinessError(code=ErrorCode.TOKEN_INVALID, message="缺少认证信息", http_status=401)

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise BusinessError(code=ErrorCode.TOKEN_INVALID,
                            message="Authorization 格式错误，应为 'Bearer <token>'", http_status=401)

    token = parts[1]
    payload = decode_token(token)                    # ① JWT 解码 + 过期校验
    if payload.get("type") != "access":              # ② 只认 access 类型
        raise BusinessError(code=ErrorCode.TOKEN_INVALID, message="Token 类型错误", http_status=401)

    jti = payload.get("jti")                         # ③ 黑名单校验（登出后的 token 立即失效）
    if jti and await is_token_blacklisted(jti):
        raise BusinessError(code=ErrorCode.TOKEN_INVALID, message="Token 已被撤销", http_status=401)

    user_id = payload.get("sub")
    if not user_id:
        raise BusinessError(code=ErrorCode.TOKEN_INVALID, http_status=401)
    return user_id
```

**在干什么**：把 `Authorization: Bearer <JWT>` 请求头解析成当前用户的 UUID 字符串。
**为什么这么写**：
- JWT 解码被封装在 `decode_token`（`app/utils/auth_utils.py:173-201`），失败时区分"过期"（`TOKEN_EXPIRED=40101`）与"无效"（`TOKEN_INVALID=40102`），前端可以据此决定"静默刷新"还是"踢去登录页"。
- 解码用的是对称密钥 HS256（`app/utils/auth_utils.py:57`），`jwt.decode` 里**同时校验签名与 exp**，所以"解码"就是"验签 + 验期"。
- 依赖是 `async` 的，因为黑名单查询要走 Redis。FastAPI 对同步/异步依赖一视同仁，但异步依赖必须 `await` 调用。
- 返回类型标注为 `str`，端点处写 `user_id: str = Depends(get_current_user_id)`——**端点里出现的只是 user_id，永远碰不到 token 原文**，这是良好的边界设计。

**为什么不用 OAuth2PasswordBearer**：FastAPI 官方教程的写法是

```python
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")
async def get_current_user(token: str = Depends(oauth2_scheme)): ...
```

它会在 Swagger 右上角生成一个 Authorize 按钮，但也带来两个约束：① 未带 token 时它自己先抛 401，你的自定义错误体（`{code, message, detail, request_id}`）就发不出去；② 它默认把 401 响应的 `WWW-Authenticate` 头写成 `Bearer`，而本项目前端是按 `code` 字段做分支的。项目选择手写 `Header(None)` 解析，把"错误码体系"的所有权攥在自己手里。代价是 Swagger 里没有 Authorize 按钮，调试 SSE 接口本来也要用 curl/前端，影响很小。

**换个写法会怎样**：若把鉴权做成 ASGI 中间件，就无法做到"按端点开关"——`/auth/login`、`/health` 必须白名单排除，白名单本身又成了维护负担；而依赖注入天然按端点粒度生效，`health.py` 与 `user.py` 的登录/注册就不写这个依赖。

**知识点：依赖树与去重**。`get_current_user_id` 内部依赖 `get_db`；如果端点同时写了 `db: AsyncSession = Depends(get_db)`，FastAPI 在一次请求内**只解析一次** `get_db`（默认 `use_cache=True`），两个参数拿到同一个 session 对象——这正是 `/user/me` 这类端点能"鉴权用的 session"和"查询用的 session"是同一个的原因。反过来，`chat.py` 刻意绕开了这套机制（5.3.3）。

### 5.2.3 三种配置驱动的鉴权变体

除了标准依赖，项目里还有两类"变体鉴权"，都来自同一个 `decode_token`：

**变体一：Header 或 query 二选一**（`GET /chat/files/{file_id}`，`app/routers/chat.py:798-850`）。因为 `<img src>` / `<video src>` 标签无法携带自定义请求头，前端把 token 拼进 URL（`front/src/api/chat.ts:131-135`）：

```python
# app/routers/chat.py:819-835（节选）
token_str = None
if authorization:
    parts = authorization.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        token_str = parts[1]
if not token_str:
    token_str = token
if not token_str:
    raise _BE(code=_EC.TOKEN_INVALID, message="缺少认证信息", http_status=401)

payload = decode_token(token_str)
if payload.get("type") != "access":
    raise _BE(code=_EC.TOKEN_INVALID, message="Token 类型错误", http_status=401)
user_id = payload.get("sub", "")
```

**在干什么**：优先 Header，回退 query 参数，之后完全复刻 `get_current_user_id` 的三步（解类型、查 sub）。**为什么不能直接 `Depends(get_current_user_id)`**：标准依赖只认 Header，`<img>` 场景必然 401。**代价**：query token 会出现在浏览器历史/访问日志里，所以 docstring 明确写了"token 为短时效 access token（默认 30 分钟），仅用于当次回显，风险可控"。这段代码是"标准依赖不够用就手写"的典型例子，代价是**三处重复的解析逻辑没有抽公共函数**，⚠️ 属于可优化点。

**变体二：SSE 短期一次性 token**（`POST /auth/sse-token`，`app/routers/user.py:370-386`）。因为浏览器的 `EventSource` 既不能带 Header 也不能发 POST，SSE 鉴权通常只能用 query token；用长期 access token 挂在 URL 上风险太大，于是设计了"60 秒一次性票据"：`create_access_token(user_id, extra_claims={"type": "sse", "jti": sse_jti})` + Redis `setex(f"sse_token:{sse_jti}", 60, user_id)`。⚠️ 待确认：全仓库搜索（`app/` 与 `front/src`）未发现任何消费 `sse_token:{jti}` 的读取方，当前实际走 SSE 的是 `fetch` + `ReadableStream`（`front/src/hooks/useSSE.ts:69-77`），可以携带 Header，因此这个端点目前更像预留能力。

### 5.2.4 `rate_limit`：依赖工厂函数

限流依赖不是函数，而是"返回函数的函数"——依赖工厂（`app/core/rate_limit.py:120-181`）：

```python
# app/core/rate_limit.py:120-181（节选）
def rate_limit(global_limit: int = GLOBAL_RATE_LIMIT,
               endpoint_limit: Optional[int] = None):
    async def dependency(request: Request):
        redis_client: aioredis.Redis = request.app.state.redis

        user_id = getattr(request.state, "user_id", None)
        if user_id is None:
            user_id = request.client.host if request.client else "unknown"
            user_id = f"anon:{user_id}"

        endpoint = request.url.path
        allowed = await check_rate_limit(
            redis_client=redis_client, user_id=user_id, endpoint=endpoint,
            global_limit=global_limit, endpoint_limit=endpoint_limit)
        if not allowed:
            raise HTTPException(status_code=429, detail={
                "code": ErrorCode.ENDPOINT_RATE_LIMIT,
                "message": "请求频率过高，请稍后再试"})
    return dependency
```

**在干什么**：工厂收参数（限额），返回一个符合依赖协议的 `dependency` 函数；装饰器里 `Depends(rate_limit(endpoint_limit=10))` 即"每请求执行一次固定窗口计数（`INCR` + `EXPIRE`，键 = `rate_limit:{标识}:{path}:{分钟桶}`）"。
**为什么这么写**：不同端点成本差异巨大（对话要调大模型，列表查询几乎零成本），工厂模式让限额变成声明式参数；Redis 键带"分钟桶"（`current_time // 60`）而不是滑动窗口，一条 `INCR` 搞定，性能极好但边界效应明显（跨分钟瞬间可双倍通过，工程上可接受）。
**关键细节与坑**：
- `request.state.user_id` 在本项目中**从未被赋值**（全仓库 grep 无 `request.state.xxx =` 写入）。所以限流标识实际总是 `anon:{客户端 IP}`——对未登录接口（登录爆破防护）恰好正确；对已登录接口则退化为"按 IP 限流"，同一 WiFi 下多人共用一个额度。⚠️ 这与注释声称的"优先使用已认证的 user_id"不符，属于实现与注释的偏差（源码注释在 `app/core/rate_limit.py:146-148`）。
- 限流依赖与鉴权依赖**互不感知**：`dependencies=[...]` 与参数级 `Depends` 在同一依赖图里解析，但没有声明先后约束；即便将来给 `request.state.user_id` 赋值，也要保证赋值发生在限流依赖之前。
- 端点级配置表在 `app/core/rate_limit.py:22-28`，用**最长前缀匹配**（`_get_endpoint_limit`，行 96-117）：`/api/v1/auth/send-code` 会命中更长的 `/api/v1/auth/send-code: 10`，而不是 `/api/v1/auth: 5`。
- `rate_limit` 抛的是 `HTTPException`（不是 `BusinessError`），全局异常处理器没接管 HTTPException，所以 429 的响应体是 FastAPI 默认的 `{"detail": {...}}`——与项目其它错误体（`{code, message, detail, request_id}`）**不一致**。⚠️ 前端 `front/src/hooks/useSSE.ts:83-90` 里 `err?.detail || err?.message` 的取值顺序正是为了兼容这种混合格式。

---

## 5.3 `chat.py` 深度拆解（本章重点）

> `app/routers/chat.py`，967 行，全项目最重的路由文件。它同时承担：SSE 主链路、并发连接治理、附件上传/预览、会话管理。

### 5.3.1 文件角色与端点清单

**角色**：对话域的唯一入口。把"用户发来一条消息"翻译成"Agent 编排图执行 + 事件流式回吐 + 消息持久化 + 后台标题/摘要任务"。

| 方法 | 路径 | 作用 | 认证方式 |
| :--- | :--- | :--- | :--- |
| POST | `/chat/query` | Agent 流式对话（SSE），本章重点 | Depends |
| POST | `/chat/rag` | RAG 查询（非流式，一次性 JSON） | Depends |
| POST | `/chat/files` | 上传图片/视频附件 | Depends |
| GET | `/chat/files/{file_id}` | 预览/下载附件 | 手写（Header 或 `?token=`） |
| DELETE | `/chat/files/{file_id}` | 删除未绑定消息的附件 | Depends |
| GET | `/chat/sessions` | 会话列表 | Depends |
| DELETE | `/chat/sessions/{session_id}` | 删除会话（级联清文件） | Depends |
| GET | `/chat/{session_id}/messages` | 消息历史（游标分页） | Depends |
| PUT | `/chat/{session_id}/title` | 改名 | Depends |

模块级只做三件事：建 router、实例化三个服务、定义三个常量（`app/routers/chat.py:42-56`）：

```python
# app/routers/chat.py:42-56
router = APIRouter()

# 服务实例
chat_service = ChatService()
session_manager = DatabaseSessionManager()
chat_attachment_service = ChatAttachmentService()

# LLM 流式响应超时时间（秒）
LLM_STREAM_TIMEOUT = int(os.getenv("LLM_STREAM_TIMEOUT", "60"))

# SSE 单用户最大并发连接数
# 防止恶意用户通过大量 SSE 连接耗尽服务器资源
SSE_MAX_CONNECTIONS_PER_USER = 3
```

**为什么服务实例放模块级**：三个服务都是无状态/可共享的（各自持有 DB 工厂与工具方法），每请求 new 一次纯属浪费；这与 `note_router`_get_note_service 的"优先复用 init_manager 单例"策略不同（后者有向量库/模型依赖，必须等后台初始化）。

### 5.3.2 请求体：`QueryRequest` 的四个字段

```python
# app/schemas/chat.py:15-36
class QueryRequest(BaseModel):
    session_id: Optional[str] = Field(None, description="会话 ID（为空则创建新会话）")
    message: str = Field("", max_length=50000, description="用户消息（可空，仅发附件时）")
    idempotency_key: Optional[str] = Field(None, description="幂等键（防重复提交）")
    enable_thinking: bool = Field(False, description="是否开启深度思考（思考模式，质量更高但响应更慢）")
    attachment_ids: List[str] = Field(default_factory=list, max_length=8,
                                      description="附件 ID 列表（图片 ≤6 张 + 视频 ≤1 个）")

    @model_validator(mode="after")
    def _require_message_or_attachment(self):
        """空消息 + 无附件 → 拒绝（替代原 min_length=1 的兜底）"""
        if not self.message.strip() and not self.attachment_ids:
            raise ValueError("message 为空时必须附带 attachment_ids")
        return self
```

**在干什么**：定义 `/chat/query` 的请求体。
**为什么这么写**：
- `message` 上限 50000 字符，注释里写明了原因：前端会把"引用笔记"的正文拼进 message（单篇内联上限 5000 字符），**原来的 10000 上限在引用长笔记时必然 422**（实测 3.3 万字符的笔记直接请求失败）。这是"业务约束倒逼 schema 放宽"的真实案例。
- `attachment_ids` 的 `max_length=8` 在 Pydantic v2 中作用于**列表长度**（不是元素长度）——一道便宜的防滥用闸门。
- `model_validator(mode="after")` 实现跨字段校验："要么有文字，要么有附件"。换成 `min_length=1` 的字段约束就无法表达这个或关系。
- 校验失败会走全局 `RequestValidationError` 处理器 → 422 + `{code: 40002, message: "请求参数校验失败", detail: "body -> message: ..."}`（`app/core/failed_response_register.py:50-77`）。前端 `useSSE.ts:83-90` 专门从 `detail` 取原因展示，闭环。

`enable_thinking` 与 `idempotency_key` 字段本身无校验，语义在路由内解读（见 5.3.4 / 5.3.5）。

### 5.3.3 为什么 `chat_query` 不用 `Depends(get_db)`（最重要的设计决策）

端点签名只有两个参数：

```python
# app/routers/chat.py:120-135（节选）
@router.post("/chat/query", summary="Agent 流式对话",
             dependencies=[Depends(rate_limit(endpoint_limit=10))])
async def chat_query(
    data: QueryRequest,
    user_id: str = Depends(get_current_user_id),
):
    """
    注意：不使用请求级 db session（Depends(get_db)），
    因为 StreamingResponse 返回后请求上下文会关闭 db，
    导致后续异步任务中 db.execute() 报 NoneType 错误。
    所有数据库操作均使用独立 session。
    """
```

**在干什么**：把请求生命周期与数据库会话生命周期**解耦**。
**为什么这么写**：`get_db` 的清理发生在"响应发送完毕"之后，而 SSE 的"响应"要从头流到尾（可能 60~120 秒）。流式期间生成器里还要多次写库（保存回复、绑附件、后台标题生成），如果这些操作复用请求级 session，会踩两个坑：① 请求上下文关闭后 session 已 `close()`，再 `execute` 会报错；② 多个并发写共享一个 session，事务边界混乱。
**做法**：全部改用 `async_session_factory()` 短生命周期独立 session（`app/routers/chat.py:147`、`185`、`323`、`327`、`644` 等处），每个业务动作"开 session → 做事 → commit → 立刻关"。
**换个写法会怎样**：把整个流式生成器塞进 `async with async_session_factory()` 一个长事务里，会长时间占用连接池连接（每用户一条，池满即全站阻塞），且中途异常容易留下悬挂事务。注意副作用：`get_current_user_id` **内部**依然依赖 `get_db`（用于黑名单查询是 Redis，不需要 db；这里的 `db` 参数目前是冗余声明）——但由于该依赖在端点执行前就完成了解析，其 session 只服务于鉴权阶段的短暂窗口，不影响 SSE。

### 5.3.4 第一步：会话创建/复用 + 附件归属 + 幂等写库

主流程的第一段（`app/routers/chat.py:145-195`）在一个 try 里完成四件事：

```python
# app/routers/chat.py:146-160（节选）
async with async_session_factory() as db:
    session_id = await chat_service.get_or_create_session(db, user_id, data.session_id)
    # 设置模型调用 trace 上下文（P0）：请求 ID + 用户 + 会话，供 factory 层回调读取
    set_trace_context(new_request_id(), user_id=user_id, session_id=session_id, stage="chat")
    # 附件归属校验（不属于当前用户的 ID 直接忽略）+ 绑定会话（脱离孤儿状态）
    if data.attachment_ids:
        attachments = await chat_attachment_service.get_owned_list(
            db, user_id, data.attachment_ids)
        if attachments:
            await chat_attachment_service.bind_session(
                db, user_id, [a.file_id for a in attachments], session_id)
    await db.commit()  # 提交事务，确保会话创建成功
```

**会话复用**：`get_or_create_session`（`app/services/chat_service.py:59-82`）——`session_id` 非空则 `session_manager.get_session(db, session_id, user_id)` 验证归属（不属于当前用户会在这里抛错），为空则新建一条 `ChatSession`。**先验证归属再复用**是关键：否则任何人拿别人的 session_id 就能往别人会话里塞消息。

**附件归属校验**：`get_owned_list` 只返回属于当前用户的附件（`app/services/chat_attachment_service.py:204` 起）——不属于自己的 ID 被**静默忽略**而不是报错，防止用报错信息探测他人 file_id。绑定会话后附件脱离"孤儿态"，24 小时内未被消息引用就会被定时任务清理（docstring，`app/routers/chat.py:770`）。

**trace 上下文**：`set_trace_context`（`app/core/model_trace.py:33-45`）把 request_id/user/session 写进 `contextvars`，模型调用层（factory 回调）读取后把每次 LLM 调用的 token/费用记入 `model_trace` 表——这是 `GET /usage/summary` 的数据来源。用 contextvar 而非显式传参，是因为模型调用发生在很深的调用栈里。

随后是"附件元数据冗余"与"空消息兜底"（`app/routers/chat.py:162-189`）：

```python
# app/routers/chat.py:179-189（节选）
# 用户消息内容兜底（空文本 + 附件 → 占位内容，避免空串入库）
user_content = data.message
if not user_content.strip() and attachment_meta_json:
    user_content = "[视频]" if any(a.file_type == "video" for a in attachments) else "[图片]"

# 保存用户消息（使用独立 session + commit，确保持久化）
user_msg_id = await chat_service.save_message_with_commit(
    session_id, user_id, "user", user_content,
    data.idempotency_key,
    attachments_json=attachment_meta_json,
)
```

**幂等键去重**发生在 `save_message_with_commit` → `session_manager.add_message`（`app/services/database_session_manager.py:201-210`）：

```python
# app/services/database_session_manager.py:201-210
# 幂等检查
if idempotency_key:
    existing = await db.execute(
        select(ChatMessage).where(ChatMessage.idempotency_key == idempotency_key)
    )
    if existing.scalar_one_or_none():
        raise BusinessError(code=ErrorCode.IDEMPOTENCY_DUPLICATE, http_status=409)
```

**在干什么**：`chat_messages.idempotency_key` 上做唯一性查询，同 key 重复提交直接抛 40902（"请求重复提交"）。
**为什么这么写**：前端在弱网重试时会带同一个 key（生成于用户点击发送时），保证"一条消息只入库一次"。
**⚠️ 关键观察**：在 `/chat/query` 这条路径上，这个 409 **不会**返回给客户端——`chat_service.save_message_with_commit` 内部 `except Exception` 把异常吞掉并返回 `None`（`app/services/chat_service.py:106-117`）。也就是说该端点的幂等保护真实行为是"**重复提交不重复存库，但流式回答仍会照常生成**"，而非 HTTP 层 409。真正的 409 语义只在直接调用 `add_message` 的路径（如单测）暴露。这是阅读源码时必须看穿的一层——**docstring 承诺的语义 ≠ 调用链实际语义**。

**空消息 + 附件**：Pydantic 层已经保证"message 与 attachment_ids 至少有一个非空"，这里进一步处理"只有附件"的情况，写入 `[图片]`/`[视频]` 占位，避免空串入库（空串会让历史列表/标题生成很难处理）。

初始化阶段的异常被统一捕获（`app/routers/chat.py:190-195`）：**不返回 500，而是返回一个只含 error 事件的 SSE 流**——因为客户端永远按 `text/event-stream` 解析，返回 JSON 500 会让前端 `response.ok` 判断与解析器行为割裂（`front/src/hooks/useSSE.ts:79-92` 对非 2xx 有兜底，但流式接口保持"HTTP 200 + error 事件"是更一致的契约）。对外文案做了脱敏（"会话创建失败，请稍后重试"），内部细节只进日志（审查 M15）。

### 5.3.5 第二步：等待初始化 + 模型选择

```python
# app/routers/chat.py:197-234（节选）
if not init_manager.stage1_complete.is_set():
    try:
        await asyncio.wait_for(init_manager.stage1_complete.wait(), timeout=30)
    except asyncio.TimeoutError:
        async def timeout_stream():
            yield f"data: {json.dumps({'type': 'error', 'content': 'AI 模型初始化超时，请稍后重试'})}\n\n"
        return StreamingResponse(timeout_stream(), media_type="text/event-stream")

chat_model = init_manager.chat_model
if attachments:
    vision_model = getattr(init_manager, "vision_model", None)
    if vision_model:
        agent_model = vision_model
    else:
        agent_model = chat_model
elif data.enable_thinking and getattr(init_manager, "chat_model_thinking", None):
    agent_model = init_manager.chat_model_thinking
else:
    agent_model = chat_model
```

**在干什么**：三个模型实例按请求特征路由——`chat_model`（文本主线）、`vision_model`（有附件时）、`chat_model_thinking`（开深度思考时）；标量 `stage1_complete` 是后台初始化完成信号。
**为什么这么写**：`init_manager` 由 `main.py` 的 lifespan 异步初始化（模型加载数秒到数十秒），冷启动后第一个请求需要"等一下"；`asyncio.Event.wait()` 比轮询优雅，30 秒上限防止无限挂起。
**注释里的两个重要业务事实**（源码注释，`app/routers/chat.py:207-214`）：
- 附件 + 深度思考时，深度思考**自动失效**——视觉模型不支持 thinking，且"qwen3.8-max thinking + 多模态实测首 token 延迟 >60s 必超时"。因此模型选择是 if-elif：附件优先于思考开关。
- 视觉模型不可用时降级主模型并打 warning，保证功能可用性优先。

**`getattr(init_manager, "xxx", None)` 的写法**贯穿全文件：初始化阶段被逐步赋值的属性（`vision_model`、`chat_model_thinking`、`plan_model`、`classifier_model`、`ppt_service`）用 getattr 防御，避免"初始化走到一半"时 AttributeError。代价是类型检查器失效，全靠约定。

模型都没有时返回 error 事件的 SSE（`app/routers/chat.py:230-234`），与上面同一模式。

### 5.3.6 第三步：SSE 并发连接配额

```python
# app/routers/chat.py:59-87（节选）
async def _acquire_sse_slot(user_id: str) -> bool:
    """获取 SSE 连接槽位（Redis 计数优先，多进程部署天然生效）"""
    from app.db.redis_client import get_redis
    try:
        redis = get_redis()
        key = f"sse_conn:{user_id}"
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 120)   # TTL 兜底：连接异常释放时自动清理
        if count > SSE_MAX_CONNECTIONS_PER_USER:
            await redis.decr(key)          # 回退计数
            return False
        return True
    except Exception as e:
        logger.warning(f"SSE Redis 计数不可用，降级进程内: {e}")

    if _sse_active_counts.get(user_id, 0) >= SSE_MAX_CONNECTIONS_PER_USER:
        return False
    _sse_active_counts[user_id] = _sse_active_counts.get(user_id, 0) + 1
    return True
```

**在干什么**：每个用户最多 3 条并发 SSE 连接；Redis `INCR` 计数，超限 `DECR` 回退并拒绝；Redis 故障时降级到进程内 dict。
**为什么这么写**：SSE 连接是**长连接 + 每连接持有一次 Agent 执行**，成本远高于普通请求；不限制的话一个用户开 100 个标签页就能把模型并发打满。多进程部署时进程内计数会各算各的，所以优先 Redis；TTL 120 秒是"释放逻辑没跑到"时的兜底（正常释放走 `_release_sse_slot` 的 `DECR`，`app/routers/chat.py:90-99`）。
**换个写法会怎样**：用信号量（`asyncio.Semaphore`）实现简单，但只对单进程有效；用连接池中间件做全局限制粒度又太粗（无法按用户）。此处"Redis 计数 + 进程内兜底"的分层降级值得学习：**依赖外部组件做限流时，永远要定义降级行为**（此处选择"降级也要保证聊天可用"而不是"直接拒绝服务"）。
**拿捏时机**：配额在昂贵操作（RAG 检索、模型调用）**之前**获取（`app/routers/chat.py:236-240`），失败时返回 error 事件 SSE + 提示"关闭多余标签页后重试"。

### 5.3.7 第四步：并行执行 RAG 检索 + 记忆压缩

这一段是 `chat.py` 里最"业务"的部分，但路由层只做**编排**——两个互不依赖的重活并行跑（`app/routers/chat.py:467-468`）：

```python
# app/routers/chat.py:467-468
# 并行执行 RAG + 记忆压缩
await asyncio.gather(_run_rag(), _run_memory_compression())
```

**在干什么**：`asyncio.gather` 并发跑两个协程；两者通过 `nonlocal` 把结果写进闭包变量 `rag_context` / `rag_sources` / `compressed_messages`。
**为什么这么写**：`_run_rag` 走 embedding + 向量检索 +（可选）重排，`_run_memory_compression` 走两次 DB 查询 + CPU 密集的 token 预算压缩，两者无数据依赖，串行会白白叠加延迟（RAG 数百 ms 到数秒、压缩数十 ms）。**为什么不用 `asyncio.create_task`**：`gather` 会等两者都完成，保证后续逻辑读到的闭包变量一定已就绪，且任一异常可统一处理——这两段都自带 try/except 吞异常，所以 gather 不会炸。

`_run_rag`（`app/routers/chat.py:260-312`）的三个要点：
1. **空消息（仅附件）跳过 RAG**——没有查询文本，检索无意义。
2. **先做路由判断再检索**：`vector_store.compute_route_score(data.message)` 返回一个"与知识库的距离"，大于阈值（`RAG_ROUTE_THRESHOLD` 默认 0.5）就直接跳过，避免"今天天气怎么样"这类无关问题也去翻知识库。路由判断本身失败时选择**继续执行 RAG**（fail-open），因为漏检索比多检索伤。
3. **复用 `init_manager.rag_service` 单例**（`app/routers/chat.py:283`），拿不到才现建——RagService 构造涉及配置解析，每请求重建是浪费。

`_run_memory_compression`（`app/routers/chat.py:314-414`）的骨架：
- 两次 DB 查询（全量消息、已有摘要）用 `asyncio.gather` 并行，且**各自开独立 session**（`app/routers/chat.py:322-331`）——`async_session_factory` 是会话工厂，不能并发共用一个 session。
- `TokenBudget` + `MemoryCompressor.build_context(..., token_quota=history_quota)` 在预算内挑选窗口消息（实现见第 6 章）。
- `_preload_history_images`（`app/routers/chat.py:416-465`）把最近 2 条带图用户消息的图片转 base64，支持"上一张图里……"追问；图片压缩是 CPU 密集操作，走 `asyncio.to_thread` 线程池，不阻塞事件循环。
- **整个压缩管线失败时回退**到"简单截断最近 N 轮"（`max_history_rounds` 默认 20，`app/routers/chat.py:391-414`）——同样的降级哲学：上下文可以变粗糙，但对话不能中断。

路由层的职责到此为止：**它只决定"什么时候并行跑什么"，具体算法全部在 services（第 6 章）**。

### 5.3.8 第五步：消息中的结构化引用解析 + system_prompt 组装

前端会把用户引用的笔记/PPT 模板以**约定的 XML 标签**拼在 message 里（见 `front/src/hooks/useChatComposer.ts`），路由层用正则提取并转成提示词片段：

```python
# app/routers/chat.py:473-484（节选）
_ref_match = _re.search(r'<referenced_notes>\s*(.*?)\s*</referenced_notes>', data.message, _re.DOTALL)
if _ref_match:
    ref_block = _ref_match.group(1).strip()
    ref_lines = [l.strip() for l in ref_block.split('\n') if l.strip().startswith('- ID:')]
    if ref_lines:
        referenced_notes_text = (
            "\n\n## 用户当前引用的笔记（可直接使用 ID 操作）：\n"
            + "\n".join(ref_lines)
            + "\n提示：当用户要求修改/更新/编辑这些笔记时，直接使用上述 ID 调用 update_note_tool，无需再次搜索。"
        )
```

**在干什么**：从消息里提取 `- ID: xxx | 标题: yyy` 行，注入 system_prompt，让 Agent 知道"可以对这些笔记直接动手，不用再搜"。
**为什么这么写**：LLM 无法从自然语言里稳定地反推出笔记 ID；把 ID 以结构化方式喂给模型是最短的路径。PPT 模板选择（`<ppt_template>`，`app/routers/chat.py:486-500`）用同一模式，注释还写明"工具内强校验归属，双保险"——**提示词注入不可信，权限校验必须在工具层再做一次**，这是 Prompt 工程的正确姿势。
**换个写法会怎样**：让前端把这些结构化信息放进独立请求字段，会污染 QueryRequest 契约，也让"复制粘贴一条消息文本"丢失引用语义；做成标签内嵌在 message 里，消息自包含，历史回放/转发天然保留。

system_prompt 组装（`app/routers/chat.py:502-523`）：加载 `prompts/main` 模板 → 替换 `{current_time}` → 追加 RAG 上下文（`<reference>` 包裹）→ 追加引用笔记/PPT 模板提示。加载失败时有兜底文案，保证流程不炸。

### 5.3.9 第六步：`generate_stream` 与事件协议

响应体是一个异步生成器函数（`app/routers/chat.py:526-683`），它 yield 的每个字符串就是一条 SSE 帧。事件协议如下（与前端 `front/src/utils/sseParser.ts` 严格对应）：

| `type` | 载荷 | 含义 | 前端回调 |
| :--- | :--- | :--- | :--- |
| `thinking` | `stage`, `content` | 思考过程（rag/processing/attachment 等阶段） | `onThinking` |
| `response` | `content` | 回答正文增量（打字机效果） | `onResponse` |
| `tool_start` / `tool_end` | `name`... | 工具调用开始/结束 | `onToolStart/End` |
| `tool_file` | `file_id`, `download_url`, `title`... | 工具产出文件（PPT/TTS）下载信息 | `onToolFile` |
| `plan_start` / `plan_step` / `plan_step_start` / `plan_step_end` / `plan_synthesize` / `plan_complete` / `plan_fallback` | 见 `app/schemas/chat.py:143-188` | Plan-and-Execute 过程可视化 | `onPlan*` |
| `reflection` | `stage`, `round` | Reflection 自检阶段 | `onReflection` |
| `done` | `session_id`, `sources`(可选) | 正常结束，附 RAG 来源 | `onDone` |
| `error` | `content` | 失败（脱敏文案），error 后不发 done | `onError` |

事件的产生与转发是"图 → 队列 → SSE"三段式：

```python
# app/routers/chat.py:597-631（节选）
accumulated = ""
errored = False
ppt_file_info = None
async for event in stream_chat_graph(ctx):
    if event.get("type") == "response":
        accumulated += event.get("content", "")
    elif event.get("type") == "error":
        errored = True
    elif event.get("type") == "tool_file":
        # 补全 AttachmentMeta 必填字段（file_type/original_name），
        # 否则历史接口 MessageListResponse 校验 500（v1.6 修复）
        if event.get("name") == "text_to_speech":
            ppt_file_info = {"file_id": event.get("file_id"), "file_type": "tts", ...}
        else:
            ppt_file_info = {"file_id": event.get("file_id"), "file_type": "ppt", ...}
    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

if errored:
    # 与现状一致：error 事件后不发送 done、不保存回复
    return
```

**在干什么**：`stream_chat_graph(ctx)` 是第 7 章的异步生成器（内部用 `asyncio.Queue` 把 LangGraph 节点产出的事件串成流，`app/ai_service/chat_graph.py:127-157`）。路由层做三件事：累积 `response` 文本（用于落库）、监听 `error`（决定不保存）、捕获 `tool_file`（PPT/TTS 产物元数据，随后要持久化到消息附件里）。
**为什么这么写**：
- `accumulated` 在路由层累积而不是在图里返回：**流式端点的"落库内容"必须与"发出去的内容"严格同源**，否则用户看到的和刷新后看到的会不一致。
- `ensure_ascii=False` 保证中文按 UTF-8 直接输出，事件体积更小、调试可读。
- `error` 后不补发 `done`：前端契约是"done 或 error 二选一收尾"，收到 error 就收尾，避免前端把失败当成功（`front/src/hooks/useSSE.ts` 的 dispatch 逻辑按最后事件决定 UI 状态）。

事件完成后是"三段尾活"：**保存回复（后台任务）→ 发送 done（含 sources）→ 生成标题（后台任务）**：

```python
# app/routers/chat.py:633-674（节选）
if accumulated:
    async def _save_reply_and_bind():
        await chat_service.save_message_with_commit(
            session_id, user_id, "assistant", accumulated,
            attachments_json=[ppt_file_info] if ppt_file_info else None)
        if user_msg_id and attachments:
            async with async_session_factory() as db:
                await chat_attachment_service.bind_message(db, user_id, [...], session_id, user_msg_id)
                await db.commit()
    spawn_background_task(_save_reply_and_bind(), name="chat_save_reply")

done_data = {'type': 'done', 'session_id': session_id}
if rag_sources:
    done_data['sources'] = [{'content': s.get('content', '')[:100], 'source': s.get('source', '')}
                            for s in rag_sources[:3]]
yield f"data: {json.dumps(done_data)}\n\n"

spawn_background_task(
    chat_service.generate_and_update_title(session_id, data.message, title_model, ...),
    name="chat_title_generate")
```

**为什么保存要扔后台**：`save_message_with_commit` 里还有一次 Redis 热缓存写（`app/services/database_session_manager.py:233`），若同步等待会推迟 `done` 事件的到达时间——用户感知上"回答已经结束但界面还转圈"。`spawn_background_task`（`app/core/task_runner.py`）是统一的受控后台任务入口：持有引用防 GC、活跃上限 50、done 回调统一记异常，替代裸 `asyncio.create_task`（审查 M9）。
**标题为什么等 done 之后再生成**：源码注释（`app/routers/chat.py:665-667`）写得很直白——"与主流程错峰执行，消除并发挤 DashScope 连接导致的 Connection error；轻量模型调用快，标题更新延迟几秒对用户无感"。**用并发压力反向决定任务编排顺序**，是实战里很典型的取舍。

### 5.3.10 `StreamingResponse` 与响应头：禁用 Nginx 缓冲

```python
# app/routers/chat.py:685-693
return StreamingResponse(
    generate_stream(),
    media_type="text/event-stream",
    headers={
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",  # 禁用 Nginx 缓冲  #TODO  这为什么要禁用Nginx缓冲
    }
)
```

**在干什么**：把一个异步生成器包装成流式 HTTP 响应。
**为什么这么写**：
- `media_type="text/event-stream"` 是 SSE 协议规定的 MIME；不写的话浏览器 `fetch` 拿到的仍是普通响应，但中间件/代理会按普通内容处理。
- `Cache-Control: no-cache`：事件流是一次性的，任何缓存层都不该存。
- `X-Accel-Buffering: no`：**这是整段里最容易踩坑的一行**。Nginx 的反向代理默认会开启 `proxy_buffering`，把上游响应攒在缓冲区里再转发——对普通 HTML 是优化，对 SSE 是灾难（攒够一整块才吐给浏览器，打字机效果变成"憋 10 秒一次性出现"）。这个响应头是 Nginx 认识的"关闭本响应缓冲"开关（源码里的 `#TODO` 正是留给自己复盘的注释）。同类头还有 `Cache-Control: no-transform`（防某些 CDN 压缩改写）。
- **SSE 协议格式本身**：每条消息是 `data: <payload>\n\n`（双换行表示帧结束），本项目不支持 `event:`/`id:`/`retry:` 字段，全部信息藏在 JSON 的 `type` 字段里——所以前端解析器只需要"按空行切帧、`JSON.parse` 掉 `data: ` 前缀"（`front/src/utils/sseParser.ts`）。

**为什么选 SSE 而不是 WebSocket**：本场景是**单向、请求-响应式**的流（一问一答，回答流完即结束），SSE 基于普通 HTTP，天然兼容现有鉴权（Bearer Header）、负载均衡、HTTP/2 多路复用；WebSocket 需要双向握手和独立的心跳/重连/鉴权协议栈，成本高且收益为零。**代价**：SSE 是单向的（前端不能在这条连接上中途发消息），所以"停止生成"只能靠 `AbortController` 断开连接（`front/src/hooks/useSSE.ts:56-77`）。

### 5.3.11 客户端断连时会发生什么

代码里的处理集中在生成器的 `finally`：

```python
# app/routers/chat.py:676-683
except Exception as e:
    logger.error(f"AI 对话流生成失败: {type(e).__name__}: {e}", exc_info=True)
    # 对外统一文案（审查 M15：内部异常细节仅入日志，不直出客户端）
    yield f"data: {json.dumps({'type': 'error', 'content': '生成失败，请稍后重试'})}\n\n"
finally:
    # SSE 连接计数释放（生成器结束时释放，无论正常完成还是异常）
    await _release_sse_slot(user_id)
    logger.debug(f"SSE 连接 -1: user={user_id[:8]}")
```

**在干什么**：无论正常结束、异常还是被取消，都走 `finally` 释放 Redis 计数槽位。
**断连路径推演**（基于 Starlette 的行为组合源码结构，⚠️ 未实测）：
1. 前端"停止生成"→ `AbortController.abort()` → TCP 连接断开；
2. Starlette 的 `StreamingResponse` 在发送下一块时感知断连，取消承载生成器的任务；
3. 异步生成器被 `aclose()`，在挂起点抛 `GeneratorExit`/`CancelledError`，触发 `finally` → `_release_sse_slot` 执行；
4. 此时若还没执行到 `spawn_background_task(_save_reply_and_bind())`（该调用在 `yield done` 之前、主循环之后），**已经生成的部分回答不会落库**——用户中途取消 = 这轮对话不留痕（含已显示的半截内容）；附件绑定也不会发生，附件退回孤儿态等待 24h 清理；
5. Redis 计数即使因进程崩溃没释放，120 秒 TTL 也会兜底（`app/routers/chat.py:72-73`）。

**为什么没有写 `request.is_disconnected()` 轮询**：轮询只适合"长时间等待且不产出的阶段"（如轮询外部任务）；本生成器一直在产出事件，取消机制天然生效，再加轮询是重复建设。**若要"取消也保存半截回答"**，需要把保存动作也搬进 `finally`（并处理"正常路径已保存"的幂等），这是可以提给面试官讨论的改进点。

### 5.3.12 `POST /chat/files`：附件上传的三重校验

```python
# app/routers/chat.py:760-795（节选）
@router.post("/chat/files", summary="上传聊天附件（图片/视频）",
             dependencies=[Depends(rate_limit(endpoint_limit=10))])
async def upload_chat_file(
    file: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id),
):
    # 分块限流读取（上限取图片/视频两者最大 50MB，防内存 DoS；
    # 具体类型限制由 chat_attachment_service 按 magic bytes 校验）
    content = await read_upload_limited(file, max_size_mb=50)
    async with async_session_factory() as db:
        attachment = await chat_attachment_service.save_upload(db, user_id, file.filename or "", content)
        # server_default 的 created_at 需显式刷新加载，且在 session 内取值
        # （commit 后 session 关闭，延迟属性访问会抛 DetachedInstanceError）
        await db.refresh(attachment)
        resp_data = UploadResponse(...).model_dump()
        await db.commit()
    return success_response(data=resp_data)
```

**校验链（纵深防御）**：
1. **传输层**：`read_upload_limited`（`app/utils/file_handler.py:243-281`）先看 `UploadFile.size` 预检，再按 1MB 分块累计、超限立断——防止恶意客户端用超大文件打爆进程内存。这里上限取 50MB（两类里最大的），只防内存，不判类型。
2. **类型层**：`save_upload` 内部调 `validate_chat_attachment`（`app/utils/file_handler.py:96-156`）做**扩展名白名单 + magic bytes 双重校验**。magic bytes 表在 `app/utils/file_handler.py:51-61`：

```python
# app/utils/file_handler.py:51-61（节选）
_CHAT_EXT_SPECS = {
    ".png":  ("image", "image/png",           [[(0, b"\x89PNG\r\n\x1a\n")]]),
    ".jpg":  ("image", "image/jpeg",          [[(0, b"\xff\xd8\xff")]]),
    ".webp": ("image", "image/webp",          [[(0, b"RIFF"), (8, b"WEBP")]]),
    ".gif":  ("image", "image/gif",           [[(0, b"GIF87a")], [(0, b"GIF89a")]]),
    ".mp4":  ("video", "video/mp4",           [[(4, b"ftyp")]]),
    ".webm": ("video", "video/webm",          [[(0, b"\x1a\x45\xdf\xa3")]]),
    ".mov":  ("video", "video/quicktime",     [[(4, b"ftyp")]]),
    ".avi":  ("video", "video/x-msvideo",     [[(0, b"RIFF"), (8, b"AVI ")]]),
}
```

   **magic bytes vs 扩展名**：扩展名是客户端随便写的字符串，把 `evil.exe` 改名 `evil.png` 就能绕过；magic bytes 读文件头（PNG 的 `\x89PNG`、JPEG 的 `\xFF\xD8\xFF`、MP4 的偏移 4 处 `ftyp`、WebP 的 `RIFF....WEBP` 组合），只有"内容与扩展名一致"才放行。`gif` 两种版本、`webp`/`avi` 需要多偏移联合命中，所以用"签名组列表 + 全部命中一组即可"的 `_match_magic`（`app/utils/file_handler.py:72-93`）表达。⚠️ 注意知识库上传（5.7）**只做了扩展名校验**，没有 magic bytes——两者安全等级不同，这是刻意注释过的（"独立于 validate_upload_file……不复用、不修改现有函数，避免影响知识库上传路径"）。
3. **业务层**：单类型大小（图片 10MB / 视频 50MB，`CHAT_IMAGE_MAX_MB`/`CHAT_VIDEO_MAX_MB`）+ 用户总配额（`USER_STORAGE_QUOTA_MB` 默认 500MB，按 `chat_attachments.file_size` 求和），超限抛 `STORAGE_QUOTA_EXCEEDED`（`app/services/chat_attachment_service.py:112-127`）。

**存储路径**：`data/chat_files/{user_id}/{file_id}{ext}`（`app/services/chat_attachment_service.py:37,52-54`）——按用户分目录是"归属校验 + 级联清理"的地基；**不挂公开静态目录**（与头像相反），预览必须走鉴权端点。图片额外用 Pillow 提取宽高（失败置 None 不阻断），供 token 估算用（`_estimate_attachment_tokens`，`app/routers/chat.py:102-117`，图片按分辨率、视频按抽帧数 × 2000 估算）。

**响应结构**（`UploadResponse`，`app/schemas/chat.py:70-84`）：`{file_id, file_type, mime_type, original_name, file_size, width, height, duration_sec, created_at}`，`created_at` 用 `field_serializer` 统一转 UTC ISO（前端按本地时区展示）。

**前端行为**：`front/src/api/chat.ts:56-95` 用 XHR（不是 fetch，因为 fetch 没有上传进度事件）上传并把 `file_id` 暂存；发送消息时把 `file_id` 数组放进 `attachment_ids`。上传后、发送前删除附件走 `DELETE /chat/files/{file_id}`（已绑定消息的附件会被服务拒绝：`app/services/chat_attachment_service.py:326-330` 抛"该附件已随消息发送，不可单独删除"）。

### 5.3.13 `GET /chat/files/{file_id}`：鉴权下载 + Range 支持

```python
# app/routers/chat.py:837-850
async with async_session_factory() as db:
    attachment = await chat_attachment_service.get_owned(db, user_id, file_id)

file_path = os.path.join(os.getcwd(), attachment.stored_path)
if not os.path.isfile(file_path):
    raise BusinessError(code=ErrorCode.ATTACHMENT_NOT_FOUND, http_status=404)

return FileResponse(
    file_path,
    media_type=attachment.mime_type,
    filename=attachment.original_name,
    content_disposition_type="inline",
    headers={"Cache-Control": "private, max-age=3600"},
)
```

**在干什么**：做归属校验后把文件交给 Starlette 的 `FileResponse`。
**为什么这么写**：
- `get_owned` 把"不存在"与"不属于你"统一成 404（`app/services/chat_attachment_service.py:184-194`），**防枚举探测**——否则攻击者能用 403/404 差异确认某个 file_id 存在。
- `content_disposition_type="inline"`：图片/视频要能直接在 `<img>/<video>` 里显示而不是触发下载。
- `Cache-Control: private, max-age=3600`：只允许浏览器私有缓存，不许共享缓存（CDN）存——含隐私内容。
- **`FileResponse` 原生支持 HTTP Range**（docstring 明说）：视频拖动进度条靠它，Starlette 内部实现了 206 Partial Content。这是"用框架能力而不是自己 `StreamingResponse` 读文件"的直接收益。
- **`FileResponse` vs `StreamingResponse` 的本质区别**：前者面向"磁盘上已存在的完整文件"，自动带 `Content-Length`/`Last-Modified`/`ETag`/Range；后者面向"运行时动态产生的字节流"（长度未知）。本项目里 SSE 和未知长度的都用 `StreamingResponse`，落盘文件一律 `FileResponse`（PPT/TTS 下载同理，见 5.10）。

### 5.3.14 会话管理端点

**`GET /chat/sessions`**（`app/routers/chat.py:869-893`）——前端打开侧边栏会话列表时调用：

```python
# app/routers/chat.py:874-893（节选）
async with async_session_factory() as db:
    sessions = await session_manager.list_sessions(db, user_id)

# 兼容 ORM 对象和 Redis 缓存返回的 dict
def _to_dict(s):
    if isinstance(s, dict):
        return {"id": s.get("id"), "title": s.get("title"),
                "created_at": s.get("created_at"), "updated_at": s.get("updated_at")}
    return {"id": s.id, "title": s.title,
            "created_at": to_utc_iso(getattr(s, 'created_at', None)),
            "updated_at": to_utc_iso(getattr(s, 'updated_at', None))}

return success_response(data={"sessions": [_to_dict(s) for s in sessions]})
```

**为什么有 `_to_dict` 这个分支**：`list_sessions`（`app/services/database_session_manager.py:99-140`）优先读 Redis 缓存（`chat:sessions:{user_id}`，TTL 300s），缓存 miss 才查 MySQL 并回填。缓存里存的是 JSON dict（时间已序列化成 ISO 字符串），MySQL 路径返回 ORM 对象（时间是 datetime 需要 `to_utc_iso` 转换）——**同一个服务的返回值有两种形态**，路由层必须兼容。这是"缓存透明化"没做彻底留下的接口债，⚠️ 更好的做法是 `list_sessions` 统一返回 dict。

**`DELETE /chat/sessions/{session_id}`**（`app/routers/chat.py:896-916`）——删除会话要清三类东西，且注释明确了分层职责：

```python
# app/routers/chat.py:908-915
async with async_session_factory() as db:
    # ① 用户上传的图片/视频附件（chat_attachments 表 + 文件）
    await chat_attachment_service.cleanup_by_session(db, session_id, user_id)
    # ② 工具产出文件（PPT/TTS，仅经消息 attachments_json 引用，不落表）
    await chat_attachment_service.cleanup_session_tool_files(db, session_id, user_id)
    # ③ 删除会话/消息（ORM cascade）
    await session_manager.delete_session(db, session_id, user_id)
    await db.commit()
```

**为什么这么分**："文件清理是路由层职责，`DatabaseSessionManager.delete_session` 保持纯 DB 职责"（docstring）。PPT/TTS 文件没有独立的表记录，只能从消息的 `attachments_json` 里反查 `download_url` 再删盘——数据库层不该知道文件系统的事。
**一个事务三个动作**：最后统一 commit，保证"要么会话和文件一起消失，要么都不动"。

**`GET /chat/{session_id}/messages`**（`app/routers/chat.py:919-952`）——游标分页：

```python
# app/routers/chat.py:931-946（节选）
async with async_session_factory() as db:
    messages, has_more = await session_manager.get_messages(
        db, session_id, user_id, cursor=cursor, limit=limit)

# 兼容 tool_file 旧格式附件（缺 file_type/original_name），
# 防止历史消息校验失败（v1.6 修复：读取时清洗，不依赖存量数据已被修复）
for msg in messages:
    if msg.attachments_json:
        msg.attachments_json = [chat_service.normalize_attachment(a) for a in msg.attachments_json]

next_cursor = None
if has_more and messages:
    next_cursor = messages[0].created_at.isoformat()
```

- **游标而不是 offset**（`cursor: str = Query(None)` + `limit: int = Query(20, ge=1, le=100)`）：翻页期间有新消息写入时，`LIMIT/OFFSET` 会导致重复/漏读；以"上一页最早一条的 created_at"为游标则永远稳定（docstring 原话："使用 created_at 作为游标，避免 LIMIT/OFFSET 翻页不一致问题"）。
- **数据清洗在读路径**：`normalize_attachment`（`app/services/chat_service.py:30-48`）给缺 `file_type`/`original_name`/`file_id` 的历史附件补默认值。注释解释了 bug 根因："PPT 下载卡片持久化初版把原始 tool_file 事件直接存入 attachments_json，缺必填字段，导致 MessageListResponse 校验失败（历史对话 500）"。**修复策略是读取时清洗，而不是写迁移脚本**——新老数据都能读，代价是每次读都要过一遍清洗函数（可忽略）。
- 响应组装用 `MessageListResponse(...).model_dump()`（`app/schemas/chat.py:127-131`）：`{messages, has_more, next_cursor}`。这里 Pydantic 模型的作用是**运行时校验 + 序列化**（附件字段不合法会在这里炸），而不是 FastAPI 的 `response_model`（见 5.13.3）。

**`PUT /chat/{session_id}/title`**（`app/routers/chat.py:955-967`）——改名：`SessionTitleUpdate.title` 约束 1~200 字符；`get_session` 验证归属后直接改属性再 commit。

### 5.3.15 `POST /chat/rag`：非流式的 RAG 查询

`app/routers/chat.py:696-753`。与 `chat_query` 里内嵌的 RAG 相比：
- 等待 `stage2_complete`（向量库就绪）最多 10 秒，超时**返回 200 + "知识库服务尚未就绪"文案**而不是报错（`app/routers/chat.py:709-716`）——降级返回可用信息。
- **每次请求现建 `RagService`**（`app/routers/chat.py:728-734`），没有复用 `init_manager.rag_service`；这是与 chat_query 内 `_run_rag` 不一致的地方，⚠️ 可优化点（有重复构造开销）。
- 异常时 `raise BusinessError(code=ErrorCode.LLM_CALL_FAILED, message="RAG 查询失败，请稍后重试")`（`app/routers/chat.py:750-753`），注释标明"不再把错误吞进 200 成功响应"（审查 M3/M15）——和 `_run_rag` 的"失败即跳过"形成对照：**主链路可以降级，独立查询接口必须如实报错**。
- 返回 `{answer, sources}`，`use_hyde` 默认 True（`app/schemas/chat.py:43`）——独立检索场景质量优先，对话内嵌检索则 `use_hyde=False`（`app/routers/chat.py:300`）追求低延迟。

---

## 5.4 `user.py`：认证与用户信息

**角色**（`app/routers/user.py`，602 行）：注册/登录/登出/刷新/token 体系 + 个人资料 + 头像上传，是全站唯一"不需要登录也能打一半端点"的文件（register/login/refresh/send-code）。

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| POST | `/auth/register` | 注册（验证码 → 唯一性 → 密码强度 → 建用户 + 播种分类树） |
| POST | `/auth/send-code` | 发送邮箱验证码 |
| POST | `/auth/login` | 登录（锁定检查 → 验密 → 设备会话轮换 → 发令牌对） |
| POST | `/auth/logout` | 登出（Access 黑名单 + 撤销 Refresh/设备会话） |
| POST | `/auth/refresh` | 刷新令牌（Rotation） |
| POST | `/auth/sse-token` | 换 60 秒一次性 SSE Token |
| GET | `/auth/sessions` | 活跃设备会话列表 |
| DELETE | `/auth/sessions/{device_id}` | 撤销指定设备会话 |
| GET | `/user/me` | 当前用户信息 |
| PUT | `/user/me` | 更新资料（bio） |
| POST | `/user/me/password` | 修改密码 |
| POST | `/user/change-email` | 修改/绑定邮箱 |
| POST | `/file/avatar` | 上传头像 |

### 关键实现 1：注册的两个小设计

```python
# app/routers/user.py:92-108（节选）
user = User(
    uuid=str(uuid.uuid4()),
    username=data.username,
    email=data.email,
    email_verified=True,
    password=hash_password(data.password),
)
db.add(user)
await db.flush()

# 为新用户创建模板分类树（与存量数据迁移共用模板，见 category_service.TEMPLATE_TREE）
from app.services.category_service import seed_template_tree
await seed_template_tree(db, user.uuid)
```

**为什么 `email_verified=True` 直接写死**：因为"验证码校验"已经在这一步之前完成（`verify_code` 是一次性消费），走到这里就来路可信。**为什么 `flush` 而不是 `commit`**：flush 只发 SQL 拿主键，事务还开着——后续 `seed_template_tree` 失败时整体回滚，不会留下"有用户没分类树"的半截状态。路由**不写 commit**，由 `get_db` 的 auto-commit 兜底（这是少数依赖兜底 commit 的路由之一）。
**为什么注册要播种分类树**：新用户打开笔记页立刻要有"工作/学习/生活"这类默认结构，避免空目录；`seed_template_tree` 与存量用户迁移脚本共用同一份模板常量，保证新老一致。

### 关键实现 2：登录 = 三道闸门 + 设备会话轮换

```python
# app/routers/user.py:223-260（节选）
await check_login_attempts(data.username)          # ① 是否已被锁定（≥5 次失败 → 403）
result = await db.execute(select(User).where(User.username == data.username))
user = result.scalar_one_or_none()
if not user or not verify_password(data.password, user.password):
    await record_login_failure(data.username)      # ② 失败计数 +1（首次设置 15 分钟 TTL）
    raise BusinessError(code=ErrorCode.PASSWORD_ERROR, http_status=401)
await clear_login_attempts(data.username)          # ③ 成功清零

if data.device_id:
    existing = await get_device_session(user.uuid, data.device_id)
    if existing:
        old_jti = existing.get("jti")
        if old_jti and await verify_refresh_token(user.uuid, old_jti):
            await revoke_refresh_token(user.uuid, old_jti)   # 同设备重复登录 → 旧 Refresh 作废

access_token = create_access_token(user.uuid)
refresh_token, jti = create_refresh_token(user.uuid)
await store_refresh_token(user.uuid, jti)          # Refresh 写 Redis 白名单
if data.device_id:
    await store_device_session(user.uuid, data.device_id, jti, device_name=data.device_name, request=request)
    await enforce_session_limit(user.uuid, max_sessions=5)   # 超出 5 台设备 → 淘汰最旧
```

**安全设计的四个点**：
1. **失败计数在 Redis**（`login_attempts:{username}`，`app/utils/auth_utils.py:206-249`）：5 次失败锁 15 分钟（`MAX_LOGIN_ATTEMPTS=5`，`LOCKOUT_DURATION=900`），解锁靠 TTL 而不是定时任务。
2. **"用户不存在"与"密码错误"返回同一错误码**（`PASSWORD_ERROR` 401）——防用户名枚举。
3. **Refresh Token 白名单制**：JWT 本身无状态，但 Refresh 必须能"撤销"（改密码、登出、轮换），所以 `jti` 要存 Redis（`refresh_token:{user_id}:{jti}`）——**用有状态存储给无状态令牌打补丁**是业界标准做法。
4. **设备会话**：`session:{user_id}:{device_id}` Hash 存 jti/device_name/ip/last_used，设备集合 `user_sessions:{user_id}`；`enforce_session_limit` 淘汰最旧设备（`app/utils/auth_utils.py:645-690`）——`max_sessions=5` 意味着"免费账号最多 5 台设备在线"，产品化的多设备管理雏形。

**Access Token 与 Refresh Token 的分工**（`app/utils/auth_utils.py:123-170`）：Access 30 分钟（`ACCESS_TOKEN_EXPIRE_MINUTES`），无状态、只验签 + 查黑名单；Refresh 7 天（`REFRESH_TOKEN_EXPIRE_DAYS`），白名单校验 + **一次性 Rotation**（`/auth/refresh` 里旧 jti 立即 `revoke`，`app/routers/user.py:349-355`）——被偷走的旧 Refresh 在正主刷新一次后就作废，缩小重放窗口。

### 关键实现 3：登出的"黑名单 + 定向撤销"

```python
# app/routers/user.py:297-302（节选）
if jti:
    from datetime import datetime, timezone
    exp = payload.get("exp", 0)
    remaining = max(0, int(exp - datetime.now(timezone.utc).timestamp()))
    await blacklist_access_token(jti, remaining)
```

**为什么算 `remaining`**：黑名单记录只需活到 token 自然过期，`setex(key, remaining)` 让 Redis 自动清理，避免黑名单无限膨胀（`app/utils/auth_utils.py:352-362`）。
**device_id 从 body 里手抠**（`app/routers/user.py:304-312`）：因为前端登出可能不传 body，先查 `content-type` 再 try `request.json()`，全失败则"撤销所有会话"（向后兼容路径）。这个模式在同一文件出现三次（logout / update_user_info / revoke_session），⚠️ 属于可以抽公共函数的小重复。

### 关键实现 4：`PUT /user/me` 的"反悔检查"

```python
# app/routers/user.py:482-493
# 兜底校验：邮箱变更必须走 POST /user/change-email 验证流程
content_type = request.headers.get("content-type", "")
if "application/json" in content_type:
    try:
        body = await request.json()
    except Exception:
        body = {}
    if "email" in body:
        raise BusinessError(code=ErrorCode.INVALID_PARAMETER,
                            message="邮箱修改需通过验证码验证，请使用'修改邮箱'功能")
```

**在干什么**：`UserUpdate` schema 已经**故意不含 email 字段**（`app/schemas/auth.py:109-115` 注释说明），但 Pydantic 默认忽略未知字段，客户端仍可能传 `email` 而"静默成功"；这里直接读原始 body 兜底拦一道，明确报错。**为什么要兜底**：schema 层防不住"客户端以为改了"，给用户一个明确错误比静默忽略更友好，也更安全（防止绕过验证码的路径存在任何缝隙）。更新用 `model_dump(exclude_unset=True)`（`app/routers/user.py:501`）——只应用客户端显式传的字段，避免把未传字段覆盖成 None。

### 关键实现 5：头像上传

`app/routers/user.py:550-602`。要点：`read_upload_limited(file, max_size_mb=5)` → `validate_avatar_file`（仅扩展名白名单 PNG/JPG/WebP，⚠️ 无 magic bytes）→ 存 `data/avatars/{user_id}/avatar_{毫秒时间戳}{ext}` → 删除旧头像文件防磁盘垃圾 → 更新 `user.avatar = "/static/avatars/{user_id}/{name}"`。**用"时间戳命名 + 删旧文件"而不是覆盖同名**：浏览器缓存对同名 URL 不会失效，换名即天然破缓存（前端 `<img>` 会立刻拿到新图）。

---

## 5.5 `note_router.py`：笔记 CRUD 与回收站

**角色**（`app/routers/note_router.py`，327 行）：笔记域全部读写入口，含回收站两阶段删除与批量操作。

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| POST | `/note` | 创建（自动触发向量双写 + 异步标签生成） |
| GET | `/note` | 分页列表（page/page_size/category_id/category） |
| GET | `/note/{note_id}` | 详情 |
| PUT | `/note/{note_id}` | 更新（同步更新向量） |
| PUT | `/note/{note_id}/category` | 移动到分类 |
| DELETE | `/note/{note_id}` | 软删除 |
| POST | `/note/{note_id}/restore` | 恢复（重建向量） |
| DELETE | `/note/{note_id}/permanent` | 彻底删除（限流 30/分） |
| GET | `/note/recycle-bin` | 回收站列表 |
| POST | `/note/search` | 关键词搜索 |
| POST | `/note/batch` | 批量操作 |
| POST | `/note/autocomplete` | AI 补全（TODO 占位） |
| POST | `/note/write-assistant` | AI 写作辅助（TODO 占位） |

### 要点 1：静态路径必须注册在动态路径之前

```python
# app/routers/note_router.py:82-87
# ========== 回收站 ==========
# ⚠️ 静态路径必须注册在动态路径（/note/{note_id}）之前，
# 否则 Starlette 按注册顺序匹配，"recycle-bin" 会被 {note_id} 捕获

# 回收站自动清理阈值（天），与 scheduler 定时任务保持一致
RECYCLE_BIN_CLEANUP_DAYS = 14
```

**在干什么**：`GET /note/recycle-bin`（第 90 行注册）必须先于 `GET /note/{note_id}`（第 116 行注册）。
**为什么**：Starlette 路由是**按注册顺序线性匹配**的，不是"最具体优先"。若先注册 `{note_id}`，`recycle-bin` 会作为一条 note_id 进入详情处理函数，然后报"笔记不存在"——这是一个非常经典、只在运行时暴露的坑。**同类风险**：`POST /note/search`、`POST /note/batch` 是静态路径但注册在 `{note_id}` 之后（第 217/239 行）——它们没有冲突，因为它们与 `/note/{note_id}` 只有 GET/PUT/DELETE 方法重叠？不，POST `/note/search` 与已注册的 `POST /note/{note_id}` 不存在（没有该路由），所以安全；但**读到这里的你应该建立一个检查习惯：新增静态子路径时先看注册顺序**。

### 要点 2：写操作统一显式 commit

每个写端点都以 `await db.commit()` 收尾，且注释反复解释同一个 bug：

```python
# app/routers/note_router.py:186-214（节选）
@router.delete("/note/{note_id}/permanent", summary="彻底删除笔记")
async def permanent_delete_note(...):
    # 每用户 30 次/分钟 限流
    redis = get_redis()
    key = f"perm_delete:{user_id}"
    count = await redis.incr(key)
    if count == 1:
        await redis.expire(key, 60)
    if count > 30:
        raise BusinessError(code=ErrorCode.ENDPOINT_RATE_LIMIT,
                            message="操作过于频繁，请稍后再试", http_status=429)

    await _get_note_service().permanent_delete(db, note_id, user_id)
    # 显式 commit：前端彻底删除成功后立即重拉回收站列表，
    # 避免 auto-commit 落库晚于刷新请求（条目"删除后仍在"的竞态——本 bug 根因）
    await db.commit()
```

**为什么**：`get_db` 的 auto-commit 发生在**响应发送之后**。前端"删除成功 → 立刻重拉列表"是极常见的交互，如果 commit 还没落地，刷新请求读到旧数据，用户看到"删了还在"。注释里甚至给出了实测数据（分类路由的注释："实测可见性延迟 ~70ms"）。**这是本章最值得记住的实战经验：涉及"写后立即读"的接口，必须在响应前显式 commit**。
**换个写法会怎样**：把 commit 下沉到 service 层也是常见做法，本项目选择留在路由层——让 service 保持"纯业务、事务由调用方决定"的可组合性（同一 service 方法可以被批量操作复用，由批量端点决定何时 commit）。

### 要点 3：`permanent_delete` 的端点内限流

`rate_limit` 工厂不支持"自定义窗口"（固定 60 秒），而彻底删除希望"30 次/分钟且不占用全局限流额度"，所以手写 Redis 计数器（`perm_delete:{user_id}`，`INCR` + 首次 `EXPIRE 60`）。**为什么单独限流**：物理删除不可恢复，是"最危险的写操作"，即使有二次确认弹窗，也要在服务端兜底防误触/脚本刷。
**同类手写限流**：`/auth/send-code` 的"邮箱 60s 冷却 + IP 小时桶"（`app/routers/user.py:121-154`）——注释说明"分钟级限流由 rate_limit 装饰器兜底"，三个维度叠加（分钟/邮箱/小时/IP），这是防短信轰炸的标准配方。

### 要点 4：回收站的两阶段删除与向量生命周期

- **软删除**（`DELETE /note/{id}`）：`delete_note` 写 `deleted_at`，进回收站；
- **回收站列表**给每条笔记算剩余天数：`days_remaining = max(0, 14 - (now - deleted_at).days)`（`app/routers/note_router.py:103-109`），用 `DeletedNoteResponse`（继承 `NoteResponse` 加字段）组装；
- **恢复**（`POST .../restore`）：清 `deleted_at` **+ 重建 ChromaDB 向量**——软删除时向量被摘掉了，恢复必须补回，否则"恢复后的笔记搜不到"；注释还写明前端"恢复成功后立即重拉列表"，所以同样显式 commit。
- **彻底删除**：物理删 MySQL + 删向量 + 级联删回顾记录。

### 要点 5：`/note/search` 是关键词搜索，不是语义搜索

```python
# app/routers/note_router.py:223-236（节选）
"""基于 MySQL 的标题/正文关键词搜索（LIKE 模糊匹配）

不依赖外部 Embedding 服务，稳定零外部依赖；响应格式保持
{query, results: [{note, score}]}，score 仅作排序权重（标题命中 1.0 > 正文命中 0.5）。
语义搜索仍保留给 AI 对话的 search_notes_tool 使用（note_service.semantic_search）。
"""
results = await _get_note_service().keyword_search(db, user_id, data.query, data.top_k)
return success_response(data={
    "query": data.query,
    "results": [{"note": NoteResponse.model_validate(n).model_dump(), "score": s} for n, s in results]})
```

**为什么**：搜索框要"零外部依赖、稳定快速"——Embedding 服务不可用时语义搜索会挂，而 LIKE 永远可用。**响应格式设计**：`{note, score}` 结构与旧版语义搜索**完全一致**，前端零改动切换实现（`score` 从相似度变成排序权重）。**兼容性技巧**：换实现不换契约，是灰度替换后端算法的标准操作。

### 要点 6：批量操作的部分失败语义

`POST /note/batch`（`app/routers/note_router.py:239-307`）逐条 try/except，成功进 `success_ids`、失败进 `errors`，最后返回 `{operation, total, success_count, error_count, errors}`。**为什么不做成一个事务全有全无**：用户勾选 20 篇批量删除，其中 1 篇已不存在，不应该导致其余 19 篇也删不了——**部分成功比全量失败更符合用户预期**，把"哪些失败了"如实返回让前端提示。`BatchOperation` schema 另有安全阀（`app/schemas/note.py:122-131`）：批量彻底删除 ≤50 条、批量恢复 ≤100 条。
注意 `move` 操作双通道兼容（`target_category_id` 优先、`target_category` 旧字符串兜底），批量端点里同样分叉（`app/routers/note_router.py:265-271`）——这是"分类从字符串改 ID"迁移期的双写兼容，详见第 6 章分类服务。

### 要点 7：两个 TODO 占位端点

`/note/autocomplete` 与 `/note/write-assistant` 目前直接返回占位文案（`app/routers/note_router.py:310-327`）。**价值**：契约先行——前端 API 层（`front/src/api/notes.ts:64-69`）可以先接好，功能后补；但也要诚实标注：**当前这两个端点没有任何 AI 能力**，面试被问到时不要吹。

---

## 5.6 `category_router.py`：分类树

**角色**（`app/routers/category_router.py`，244 行）：分类树的增删改移、拖拽排序、合并、回收站。服务无外部依赖，模块级直接实例化（`app/routers/category_router.py:36` 注释："分类服务无外部依赖（无向量库/模型），直接使用模块级实例"）——与 note 的"等 init_manager"形成对照。

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| GET | `/category/tree` | 分类树（含 note_count、未分类统计） |
| POST | `/category` | 创建 |
| PUT | `/category/{category_id}` | 更新名称/图标/颜色 |
| DELETE | `/category/{category_id}` | 软删除（返回影响范围） |
| POST | `/category/{category_id}/move` | 移动父级 |
| POST | `/category/{category_id}/restore` | 恢复（级联祖先链） |
| DELETE | `/category/{category_id}/permanent` | 彻底删除 |
| POST | `/category/reorder` | 批量重排 |
| POST | `/category/batch` | 批量 delete/merge/permanent_delete/restore |
| GET | `/category/recycle-bin` | 回收站列表 |

### 要点 1：响应组装的内联构造与"不暴露 user_id"

```python
# app/routers/category_router.py:60-67（节选）
return success_response(
    data=CategoryResponse(
        id=cat.id, parent_id=cat.parent_id, name=cat.name,
        icon=cat.icon, color=cat.color, sort_order=cat.sort_order,
        created_at=cat.created_at, updated_at=cat.updated_at,
        children=[], note_count=0,
    ).model_dump(),
    message="分类创建成功",
)
```

**为什么逐个字段手写**（`CategoryResponse` 明明是 `from_attributes` 的？——实际 schema 未配 `model_config`，见 `app/schemas/category.py:62-74`，所以这里没用 `model_validate`）：创建/更新/移动返回的是"单节点"，`children` 与 `note_count` 是树形聚合才有的字段，给空值让前端统一渲染。**为什么 `user_id` 不返回**：schema 注释写明"所有分类均属于当前用户，前端无需感知"——**默认信任服务端归属过滤，响应里不携带越权可用的字段**。

### 要点 2：软删除返回"影响范围"

```python
# app/routers/category_router.py:99-105
impact = await _category_service.soft_delete_category(db, user_id, category_id)
await db.commit()  # 显式 commit（同 create_category 注释）
return success_response(
    data=impact,
    message=f"分类已删除（{impact['subcategory_count']} 个子分类、"
            f"{impact['note_count']} 篇笔记已移为未分类）",
)
```

**为什么**：删分类是"级联影响用户数据"的操作，返回影响明细让前端能提示"3 个子分类、12 篇笔记已移为未分类"，而不是干巴巴的"删除成功"。**message 直接拼给用户看**——本项目 message 字段承担了"可展示提示"的职责。

### 要点 3：合并（merge）的业务语义

`POST /category/batch` 的 merge 分支（`app/routers/category_router.py:197-205`）：把源分类下**笔记和子分类全部移到 `merge_target_id`**，再软删除源分类；schema 层校验"目标不能是待合并分类自身"（`app/schemas/category.py:52-59`）。返回 `merged_count` 并拼成 message。**为什么合并要单独成一个操作**：用户整理分类时"把'前端'并进'技术'"比"逐个移动笔记再删分类"体验好得多，且能保证原子性。

### 要点 4：restore 的"级联恢复祖先"与批量语义

`restore_category` 会级联恢复祖先链（父链完整，否则恢复出来的分类挂在不存在的父级下）。**批量恢复的坑**被注释点破（`app/routers/category_router.py:207-208`）："restore 级联恢复祖先可能导致后续条目'已恢复'报错，属预期"——所以批量循环用 `except BusinessError` 收集失败项而不是整体失败。这是"知道业务存在合法的部分失败"后对错误的精准分类处理。

### 要点 5：reorder 是"拖动后全量提交"

`CategoryReorder` 要求提交该父级下**所有**分类 ID 按新顺序（`ordered_ids`），服务端重写全部 `sort_order`。**为什么不全量提交**：拖拽排序用"相邻交换"只传两个 ID 也能实现，但容易因并发/丢包产生不一致；全量提交是幂等的，重放无害。

---

## 5.7 `knowledge_router.py`：知识库上传（SSE 进度）

**角色**（`app/routers/knowledge_router.py`，447 行）：文档上传 + 进度推送 + 文档管理。上传是**第二个 SSE 端点**，与 chat 的差异是"进度型 SSE"（有限阶段、快速结束）。

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| POST | `/knowledge/upload` | 上传 PDF/MD/TXT，SSE 推送四阶段进度 |
| GET | `/knowledge/documents` | 文档列表 |
| GET | `/knowledge/documents/{doc_id}` | 文档详情 |
| DELETE | `/knowledge/documents/{doc_id}` | 删除（文件 + 向量 + 记录） |

### 要点 1：SSE 事件构造器（知识库版的协议）

```python
# app/routers/knowledge_router.py:48-60
def _make_sse_event(data: dict) -> str:
    """
    构造一条 SSE 事件消息

    格式为 "data: {json}\n\n"，前端通过 ReadableStream 逐行解析。
    """
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
```

**与 chat 的差异**：知识库事件用 `event_type` 字段区分（`processing/completed/finish/error`），chat 用 `type`——因为两套协议是不同时期、不同人写的，前端 dispatch 里用 `'event_type' in data` 分流（`front/src/utils/sseParser.ts:102-106`）。**⚠️ 工程债**：两套字段名本可统一。`finish` 是知识库特有的"流结束"标记（chat 用 `done`）。

### 要点 2：四阶段进度管线（0→20→50→75→100）

`_process_document_with_progress`（`app/routers/knowledge_router.py:63-286`）按注释分四阶段：保存（0~20%）→ 解析（20~50%）→ 切片（50~75%）→ 向量化入库（75~100%），每个阶段节点 yield 一条 `processing` 事件。

```python
# app/routers/knowledge_router.py:91-119（节选）
safe_name = get_safe_filename(filename)
file_id = str(uuid.uuid4())[:8]
stored_name = f"{file_id}_{safe_name}"

yield _make_sse_event({"event_type": "processing", "filename": safe_name,
                       "progress": 0, "stage": "saving", "message": "正在保存文件..."})
upload_path = Path(UPLOAD_DIR) / user_id
ensure_dir(str(upload_path))
file_path = upload_path / stored_name
with open(file_path, "wb") as f:
    f.write(content)

await asyncio.sleep(0.1)  # 让前端能看到进度变化
yield _make_sse_event({... "progress": 20, "stage": "saved", ...})
```

**`asyncio.sleep(0.1/0.3)` 的用意**：本地处理太快，事件会被合并成一次网络包发出，前端进度条"唰"地跳到 100 没体验；人为让渡控制权让事件分批到达。**这是"为体验服务的假延迟"**，在 SSE 进度场景里是常见手法（代价：单次上传多 0.4 秒）。
**`stored_name = f"{file_id}_{safe_name}"`**：短 UUID 前缀防同名覆盖 + `get_safe_filename` 去掉路径分隔符防穿越（`app/utils/file_handler.py:284-298`）。

### 要点 3：DB 与向量的写入顺序（P0-8 数据一致性）

```python
# app/routers/knowledge_router.py:221-267（节选）
new_db.add(doc)
# 只 flush 生成 doc.id（未提交），向量写入成功后才 commit：
# 避免出现"DB 已提交但向量失败、文档永远不可检索"的数据不一致（审查 P0-8）
await new_db.flush()
await new_db.refresh(doc)

if chunks:
    try:
        vector_store = VectorStoreService()
        chunk_ids = [f"{doc.id}_{i}" for i in range(chunk_count)]
        ...
        await vector_store.upsert_document(documents=chunks, metadatas=metadatas,
                                           ids=chunk_ids, collection="rag")
    except Exception as ve:
        # 回滚 DB（session 关闭时自动回滚未提交事务）+ 清理已落盘文件
        Path(file_path).unlink(missing_ok=True)
        raise RuntimeError("向量化入库失败，文档未保存，请稍后重试") from ve

await new_db.commit()
```

**在干什么**：先 `flush` 拿到自增 `doc.id`（切片 ID 要 `{doc.id}_{i}`），再写 ChromaDB，**最后才 commit**；向量失败就把 DB 回滚（未提交的 flush 随 session 关闭自动回滚）+ 删掉已落盘文件。
**为什么这个顺序**：反过来的话（先 commit 再写向量）会出现"列表里能看到文档，但对话检索永远搜不到"的鬼数据；而向量库没有跨库事务，只能靠"晚提交 + 手写补偿"实现近似的原子性。**注意**：这是在 `async_session_factory()` 独立 session 里做的（`app/routers/knowledge_router.py:210-211` 注释："请求 session 在 SSE 流式响应时已关闭"）——与 chat 同样的理由：SSE 的响应生命周期长于请求级 session。
**⚠️ 一个细节**：文件已写盘，向量失败清盘；但"切片为空（`chunks` 为空）"时会直接 commit，文档入库但无向量——属于可接受的边界（空文档/纯扫描件 PDF 提不出文本）。

### 要点 4：MD5 查重与"已存在"的 SSE 响应

```python
# app/routers/knowledge_router.py:311-338（节选）
md5 = calculate_md5_bytes(content)
result = await db.execute(select(KnowledgeDocument).where(
    KnowledgeDocument.md5_hash == md5, KnowledgeDocument.user_id == user_id))
existing = result.scalar_one_or_none()
if existing:
    async def skip_generator():
        yield _make_sse_event({"event_type": "completed", "filename": ...,
                               "progress": 100, "document_id": existing.id,
                               "message": "文档已存在，已跳过上传"})
        yield _make_sse_event({"event_type": "finish"})
    return StreamingResponse(skip_generator(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
```

**为什么查重要按 `user_id` 过滤**：不同用户上传同一文件互不干扰（各有各的向量空间），MD5 只做"同一用户内去重"。
**为什么查重结果也走 SSE**：客户端只有一套解析器，若"重复文件"返回 JSON 而"新文件"返回 SSE，前端要写两条分支；统一成 SSE 后都是"收到 completed + finish"。**错误响应同理**（`app/routers/knowledge_router.py:357-363`）：处理异常时 yield error 事件而非 HTTP 500。
**响应头与 chat 的差异**：缺 `Connection: keep-alive`（HTTP/1.1 默认长连接，可有可无）；同样有 `X-Accel-Buffering: no`。
**上传校验只用扩展名**（`validate_upload_file`，`app/utils/file_handler.py:193-240`，白名单 `.pdf/.md/.txt` + 禁止可执行文件扩展名）——**没有 magic bytes**，与聊天附件的双重校验形成对比（5.3.12）。风险面不同：知识库文档只在服务端解析文本（不直接回显为可执行内容），聊天附件却可能被浏览器渲染。

### 要点 5：删除文档的三个清理

`DELETE /knowledge/documents/{doc_id}`（`app/routers/knowledge_router.py:412-447`）：先按 `id + user_id` 查（归属校验合一），删本地文件、删 ChromaDB 向量（两步都 try/except 只告警不阻断），最后 `db.delete(doc)`。**为什么文件/向量删除失败不阻断**：记录删除是主目标，残留文件是垃圾而非错误——"尽力而为 + 日志告警"，由定时清理兜底。**为什么没有显式 commit**：靠 `get_db` auto-commit（非流式端点，安全）。

---

## 5.8 `review_router.py`：间隔重复回顾

**角色**（`app/routers/review_router.py`，69 行）：艾宾浩斯间隔重复的今日列表/完成/统计，全项目最短的业务路由之一。

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| GET | `/review/today` | 今日待回顾列表 |
| POST | `/review/{review_id}/complete?quality=N` | 标记完成，计算下次回顾时间 |
| GET | `/review/stats` | 回顾统计 |

### 要点 1：`quality` 是查询参数而不是请求体

```python
# app/routers/review_router.py:38-50（节选）
@router.post("/review/{review_id}/complete", summary="标记回顾完成")
async def mark_reviewed(
    review_id: int,
    quality: int = 3,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    review = await review_service.mark_reviewed(db, review_id, user_id, quality)
```

**为什么能这么写**：FastAPI 对"非 Pydantic 模型的标量参数"默认按**查询参数**解析（`review_id` 是路径参数、`quality` 是 query）。前端确实是拼 URL 的：`` `${endpoints.review.complete(reviewId)}?quality=${quality}` ``（`front/src/api/review.ts`）。
**⚠️ 无校验**：`quality` 没有 `Query(ge=0, le=5)` 之类约束，任意整数都能进来。对比 `chat.py` 的 `limit: int = Query(20, ge=1, le=100)`——**同一个代码库里参数校验的严谨度并不一致**，读代码时要就事论事，不要假设"项目有统一规范"。

### 要点 2：catch-all 的降级返回

```python
# app/routers/review_router.py:30-35
try:
    reviews = await review_service.get_today_reviews(db, user_id)
    return success_response(data={"reviews": reviews, "count": len(reviews)})
except Exception as e:
    logger.error(f"获取今日回顾失败: user_id={user_id}, error={e}")
    return success_response(data={"reviews": [], "count": 0})
```

**在干什么**：查询失败时返回"空列表 + 200"而不是错误。
**为什么**：回顾是**弱功能**（不完成也不影响核心使用），首页/侧边栏可能无条件拉取；如果 500 会让整个页面报错。**代价**：错误被静默，监控上只能靠日志发现；**与 `/chat/rag` 的"如实报错"形成对照**——降级策略要按"功能重要性"逐个决策，不存在全局正确解。同类还有 `/review/stats`（失败返回全 0 的统计）。

---

## 5.9 模板类：`note_template_router.py` 与 `ppt_template_router.py`

**角色**：两个"模板"资源的 CRUD。命名风格刻意对齐（`ppt_template_router.py:4` 注释："路径与响应风格对齐 note_template_router 先例：单数 /ppt-template + success_response"）。

**`note_template_router.py`（82 行）**

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| POST | `/note-template` | 创建 |
| GET | `/note-template` | 列表 |
| GET | `/note-template/{template_id}` | 详情 |
| PUT | `/note-template/{template_id}` | 更新 |
| DELETE | `/note-template/{template_id}` | 删除 |

实现是标准三行式：调 service → `Model.model_validate(...).model_dump()` → `success_response`。**`template_id: int`**：模板主键是自增整数，与 note 的 UUID 字符串不同——**ID 类型在本项目里不统一**（note/session/category 用 UUID 字符串，note_template/ppt/knowledge 用自增 int），前端类型定义（`front/src/types/api.ts`）必须跟着分野。⚠️ 这是历史设计，不是错误。

**`ppt_template_router.py`（71 行）**

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| POST | `/ppt-template/upload` | 上传 .pptx 模板（multipart: file + name） |
| GET | `/ppt-template` | 列表 |
| DELETE | `/ppt-template/{template_id}` | 删除 |

```python
# app/routers/ppt_template_router.py:24-43（节选）
@router.post("/ppt-template/upload", summary="上传 PPT 模板")
async def upload_template(
    file: UploadFile = File(...),
    name: str = Form(""),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """上传 .pptx 模板（魔数/大小/数量配额校验 → 落盘 → 写 DB）"""
    try:
        template = await template_service.create_template(db, user_id, file, name)
    except ValueError as e:
        from app.core.failed_response import BusinessError, ErrorCode
        raise BusinessError(code=ErrorCode.INVALID_PARAM, http_status=400, message=str(e))
```

**知识点：multipart 混合参数**。一个请求里同时出现文件（`UploadFile = File(...)`）与普通文本（`name: str = Form("")`）时，必须用 `Form` 声明，FastAPI 会按 `multipart/form-data` 解析。前端对应 `FormData`（`front/src/api/pptTemplates.ts`）。
**为什么这里用 `ValueError`→`BusinessError` 转换**：service 层抛的是 Python 原生 `ValueError`（服务不依赖 web 层错误码体系），路由层做一次翻译。**⚠️ 错误码笔误**：`ErrorCode.INVALID_PARAM`——`failed_response.py:30` 里定义的是 `INVALID_PARAMETER`。这行代码如果真被执行会抛 `AttributeError`（变成 500）。**这是一个可复现的潜在 bug**（仅在上传非法模板时触发），读代码时值得留意：异常处理分支本身没有测试覆盖，是会藏 bug 的地方。

---

## 5.10 `ppt_router.py` 与 `tts_router.py`：产物文件下载

**角色**：两个结构几乎一致的下载端点，安全模型由 `ppt_router.py` 的 docstring 定义并被 TTS 复用（"与 ppt_router 完全一致"）。

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| GET | `/ppt/{file_id}` | 下载生成的 PPT（JWT + 归属校验） |
| GET | `/tts/{file_id}` | 下载 TTS 音频（JWT + 归属校验） |

### 要点 1：三层安全校验

```python
# app/routers/ppt_router.py:46-69（节选）
# ① file_id 格式校验，防路径穿越
if not _FILE_ID_RE.match(file_id):
    raise HTTPException(status_code=400, detail="无效的文件 ID")

# ② 归属校验：{user_id}/{file_id}.json + .pptx 必须同时存在
user_dir = Path(PPT_FILE_ROOT) / user_id
sidecar = user_dir / f"{file_id}.json"
pptx_path = user_dir / f"{file_id}.pptx"
if not sidecar.exists() or not pptx_path.exists():
    raise HTTPException(status_code=404, detail="文件不存在或已过期")

meta = json.loads(sidecar.read_text(encoding="utf-8"))
title = meta.get("title") or "讲解PPT"
# ③ FileResponse 下载（文件名 sanitize：去除路径分隔符等危险字符）
safe_title = re.sub(r"[\\/:*?\"<>|]", "_", title)[:80] or "讲解PPT"
return FileResponse(pptx_path, filename=f"{safe_title}.pptx", media_type=PPT_MEDIA_TYPE)
```

**为什么三层都不能省**：
1. **正则白名单** `^[0-9a-f]{32}$`（`app/routers/ppt_router.py:24`）：`file_id` 来自 URL，如果直接拼路径，`../../etc/passwd` 就是目录穿越。**先否定一切不合格式的输入**，比事后过滤 `..` 可靠。
2. **按 user_id 拼目录**：目录隔离本身也是一道校验——别人的文件根本不在你的目录下；`sidecar`（json 元数据）与文件必须**同时存在**才算数，避免半成品文件被下载。
3. **文件名 sanitize**：`title` 来自 LLM 生成的标题（不可信），含 `/`、`\` 等字符会进 `Content-Disposition` 头造成注入/乱码风险，替换为 `_` 并截断 80 字符。

**为什么用 `HTTPException` 而不是 `BusinessError`**：这两个文件是**独立于统一错误码体系**的早期/特例实现，返回体是 `{"detail": "..."}`，与其他端点不一致。⚠️ 已知不一致（可统一）。

### 要点 2：sidecar 模式（元数据与文件分离）

PPT 文件旁挂同名 `.json` 存 `{title, slide_count, ...}`。**为什么**：文件系统没有 metadata；文件名带中文标题会有一堆编码/长度问题；sidecar 让"下载时取原始标题"与"文件本身"解耦。**代价**：两文件要同时维护一致性（删除时都要删），TTS 端点就不需要（音频无标题需求，`app/routers/tts_router.py:58-61` 只查 `.mp3`）。

### 要点 3：`tts_router.py` 的额外职责——文件生命周期

除了下载端点，`tts_router.py` 还导出两个清理函数（说明"路由文件不只放端点"）：
- `cleanup_user_tts_files(user_id)`（`app/routers/tts_router.py:71-124`）：按 TTL（`TTS_FILE_TTL_HOURS` 默认 24h，用 mtime 当生成时间）+ 每用户配额（`TTS_MAX_FILES_PER_USER` 默认 50）删文件，由生成工具在产出后调用。
- `cleanup_expired_tts_files()`（`app/routers/tts_router.py:127-145`）：遍历所有用户目录，供调度器每日兜底。
**为什么"生成时清理 + 定时兜底"双保险**：生成时清理覆盖正常路径；定时任务覆盖"生成中断/未写消息"的无引用残留。**为什么 PPT 没有对称的全局定时任务**：注释坦承"PPT 因生成时 `_cleanup` 已含 TTL+配额，暂无全局定时任务（后续可对称添加）"——**注释里保留这种诚实的欠账记录**比假装完备更好。

**前端对应**：这两个 URL 在前端不是直接打的，而是 `tool_file` SSE 事件把 `download_url` 推给前端（`app/routers/chat.py:606-626`），前端渲染成下载卡片；历史回放时从消息 `attachments_json` 里的 `download_url` 恢复。即**下载端点是 Agent 工具产物的出口**（工具实现见第 7 章）。

---

## 5.11 `usage.py`：用量与费用汇总

**角色**（`app/routers/usage.py`，全项目最短的路由文件，28 行）：把 `model_trace` 表按用户聚合。

```python
# app/routers/usage.py:19-28
@router.get("/usage/summary", summary="模型调用用量与费用汇总")
async def usage_summary(
    days: int = Query(30, ge=1, le=365, description="统计天数（默认 30）"),
    session_id: str | None = Query(None, description="按会话过滤（不传则汇总全部会话）"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """返回当前用户的模型调用次数 / token / 估算费用 / 平均延迟（按阶段与模型分组）"""
    data = await get_usage_summary(db, user_id, session_id=session_id, days=days)
    return success_response(data=data)
```

**查询参数校验的正面样板**：`Query(30, ge=1, le=365)` —— 默认值、下界、上界、描述四件套齐全，Swagger 里直接可见约束。**返回结构**（`app/schemas/usage.py:23-33`）：`{days, total_calls, total_prompt_tokens, total_completion_tokens, total_tokens, total_cost_cny, avg_latency_ms, by_stage[], by_model[]}`。
**数据从哪来**：每次 LLM 调用时 `set_trace_context` 落下的 request_id/user/session/stage 被写进 `model_trace` 表（5.3.4），`get_usage_summary`（`app/services/usage_service.py:57-95`）按 `user_id + created_at >= now-days`（可选 `session_id`）做 count/sum/avg 聚合。**为什么 `user_id` 是强制过滤条件**：这是用户隐私数据，条件里永远带 `user_id` 是硬约束。

---

## 5.12 `health.py`：探针与指标

**角色**（`app/routers/health.py`，117 行）：把"进程活着"与"能干活"分开表达，是部署形态（K8s/docker-compose）的契约。

| 方法 | 路径 | 作用 |
| :--- | :--- | :--- |
| GET | `/health` | 存活探针（liveness）：永远 200 |
| GET | `/ready` | 就绪探针（readiness）：不满足返回 503 |
| GET | `/metrics` | Prometheus 指标（不在 Swagger 中） |

### 要点 1：liveness 与 readiness 的区别

```python
# app/routers/health.py:24-32
@router.get("/health", summary="存活探针")
async def health_check():
    """
    存活探针（Liveness Probe）

    始终返回 200，确认应用进程正在运行。
    """
    return success_response(data={"status": "healthy"})
```

**为什么 `/health` 什么都不检查**：liveness 回答"要不要重启这个容器"——只要进程没死就不该重启。如果 liveness 去检查数据库，数据库抖动会导致 K8s 把所有容器连环杀掉重启（"健康检查雪崩"），这是经典的运维反模式。**读性问题交给 readiness**。
**`/ready` 查三件事**（`app/routers/health.py:66-104`）：`app.state.init_complete`（后台初始化是否完成）+ MySQL `SELECT 1` + Redis `PING`，各带 2 秒超时（`asyncio.timeout(2)`），任一不满足返回 **503 + 原因列表**（"MySQL 不可达"等），LB 收到 503 就不把流量路由进来。`init_complete` 由 main.py 的 lifespan 在初始化结束后写到 `app.state`（`main.py:301-302`）。**为什么就绪检查要附原因**：排障时 `curl /ready` 一眼定位，不用翻日志。

### 要点 2：`/metrics` 的 `include_in_schema=False`

```python
# app/routers/health.py:107-117
@router.get("/metrics", summary="Prometheus 指标", include_in_schema=False)
async def metrics():
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
```

**为什么排除出 Swagger**：`/metrics` 不是给人调用的 API，是 Prometheus 的机器抓取端点；混在文档里干扰阅读。`generate_latest()` 返回的是 prometheus_client 文本格式（不是 JSON），所以直接用 `Response` 而不是 `success_response` ——**统一响应格式的例外必须由"协议不同"来正当化**（Prometheus 文本协议、SSE 事件流、文件下载，都是 JSON 封装之外的合法例外）。
**指标采集在中间件**（`main.py:424` 注册 `MetricsMiddleware`，`app/core/metrics.py`）。

---

## 5.13 横切工程约定

### 5.13.1 统一成功响应：`success_response`

```python
# app/core/success_response.py:36-41
return {
    "code": code,
    "message": message,
    "data": data,
    "request_id": request_id or str(uuid.uuid4())
}
```

所有 JSON 端点的成功响应都长这样（`code=0`）。**为什么不用 HTTP 状态码表达业务语义**：`code` 是给前端做分支的业务码（0 成功），HTTP 状态码留给传输/语义层；`request_id` 便于用户报障时后端按 ID 捞日志。**代价**：Swagger 里所有响应都显示为 `{}`（没有 `response_model`，见 5.13.3），文档质量有损失。

### 5.13.2 统一失败：`BusinessError` + 全局处理器

错误码分段定义在 `app/core/failed_response.py:21-69`：400xx 参数、401xx 认证、403xx 权限、404xx 不存在、409xx 冲突、429xx 限流、500xx 服务端；`ErrorCode` 是常量类，`BusinessError` 携带 `code/message/detail/http_status` 四个字段（`app/core/failed_response.py:107-131`），message 缺省时从 `_ERROR_MESSAGES` 查表（一份文案集中维护）。

路由层只需 `raise BusinessError(code=ErrorCode.NOTE_NOT_FOUND, http_status=404)`，剩下的交给全局处理器（`app/core/failed_response_register.py:29-48`）：转成 `failed_response(...)` 的 JSON，状态码取 `exc.http_status`，并记 warning 日志。另外两个处理器分别兜 Pydantic 校验失败（422 + `FORMAT_VALIDATION_FAILED`）与未知异常（500 + `INTERNAL_ERROR`，带完整 traceback 进日志）。
**设计收益**：路由层**不需要 try/except 包裹业务调用**，代码干净；错误响应格式全站一致（除 5.2.4 / 5.10 标注的两处例外）。
**HTTP 状态码约定速查**：

| 状态码 | 何时用 | 例子 |
| :--- | :--- | :--- |
| 200 | 所有成功（含"降级成功"） | `/review/today` 失败时返回空列表 |
| 400 | 参数值非法、文件校验失败、已绑定附件删除 | `UNSUPPORTED_FILE_TYPE`、`FILE_TOO_LARGE` |
| 401 | 缺 token / token 无效 / 过期 / 被撤销 / 密码错 | `TOKEN_EXPIRED`、`PASSWORD_ERROR` |
| 403 | 无权限（旧密码错、账户锁定） | `ACCOUNT_LOCKED` |
| 404 | 资源不存在**或不属于你**（统一，防枚举） | `ATTACHMENT_NOT_FOUND` |
| 409 | 冲突：用户名/邮箱占用、幂等重复 | `IDEMPOTENCY_DUPLICATE` |
| 422 | Pydantic 请求体校验失败（框架行为） | message 超长 |
| 429 | 限流 | `ENDPOINT_RATE_LIMIT` |
| 500/502/503 | 内部错误 / 邮件服务失败 / SMTP 未配置、就绪探针未就绪 | `EMAIL_SEND_FAILED`、`/ready` |
| SSE 200 + `error` 事件 | 流式接口的业务失败 | `/chat/query` 初始化失败 |

### 5.13.3 响应模型：`response_model` 为什么基本缺席

全仓库 grep `response_model` **零命中**。这是有意的架构选择：
- 统一响应是 `{code, message, data}` 信封，如果写 `response_model=NoteResponse`，FastAPI 会按 `NoteResponse` 的形状**过滤/校验整个响应体**，把 `code/message/request_id` 全部裁掉——语义不符。
- 项目改用**运行时显式校验**：`NoteResponse.model_validate(note).model_dump()`（如 `app/routers/note_router.py:60`），同样获得"契约不符立即报错"的收益，且完全掌控输出字段。
**`response_model` 正常情况下能带来什么**（应当知道）：① OpenAPI 文档自动展示响应结构；② 返回前按模型序列化（过滤多余字段、统一时间格式）；③ 校验失败在开发期就暴露。本项目用 `field_serializer`（`app/schemas/chat.py:82-84`）替代了第②点的时间格式化。
**代价与改进方向**：Swagger 响应全是空 schema；若想两全，可以定义 `ApiResponse[Note]` 泛型模型并挂 `response_model`（FastAPI + Pydantic v2 支持泛型响应模型），是很好的改进项。

### 5.13.4 路径参数与查询参数校验

- **路径参数**：全部是裸类型标注（`note_id: str`、`doc_id: int`、`template_id: int`、`review_id: int`），**没有用 `fastapi.Path`** 加约束。UUID/整数的类型转换由 FastAPI 自动做（不匹配返回 422）。
- **查询参数**：用 `Query` 的地方都有默认值+约束，如 `limit: int = Query(20, ge=1, le=100)`（`app/routers/chat.py:923`）、`page/page_size`（`app/routers/note_router.py:65-66`）、`days: int = Query(30, ge=1, le=365)`（`app/routers/usage.py:21`）。`Optional[...] = Query(None, description=...)` 表达可选项。
- ⚠️ 不一致点：`review.quality`、`knowledge` 无校验（前述），`/chat/{session_id}/messages` 的 `cursor: str = Query(None)` 没有做 ISO 格式校验——格式错误会在 service 层解析时抛异常（500 而非 400）。

### 5.13.5 分页与筛选约定

| 风格 | 端点 | 参数 | 返回 |
| :--- | :--- | :--- | :--- |
| 页码分页 | `GET /note`、`/note/recycle-bin` | `page≥1`、`page_size∈[1,100]` | `{notes, total, page, page_size}` |
| 游标分页 | `GET /chat/{id}/messages` | `cursor`(ISO 时间)、`limit∈[1,100]` | `{messages, has_more, next_cursor}` |
| 无分页 | `GET /knowledge/documents`、`/category/tree`、`/chat/sessions` | — | 全量（数据量天然有限） |

**选型逻辑**：数据会持续追加且"翻页时会变"的（消息流）用游标；用户主动整理的资产（笔记）用页码（能显示总数、跳页）；天然有界的（分类树、会话列表、文档列表）不分页。**筛选约定**：`category_id` 优先、`category` 字符串向后兼容（双写迁移期），`__uncategorized__` 魔法值表示未分类（`app/routers/note_router.py:67`）。

### 5.13.6 三种"非 JSON"响应的选择

| 响应类型 | 用在哪 | 为什么 |
| :--- | :--- | :--- |
| `StreamingResponse` | SSE：`/chat/query`、`/knowledge/upload` | 长度未知、需要边算边发 |
| `FileResponse` | 下载：`/chat/files/{id}`、`/ppt/{id}`、`/tts/{id}` | 磁盘已存在完整文件；自动 Range/ETag/Content-Length |
| `Response` | `/metrics` | 第三方协议（Prometheus 文本），非 JSON 封装 |
| `JSONResponse` | `/ready` 的 503 | 需要自定义 HTTP 状态码又保持统一 JSON 体 |

### 5.13.7 `UploadFile` 的使用要点

- `UploadFile = File(...)` 声明 multipart 文件字段；Starlette 会把大文件 spool 到临时文件（不是全量进内存），`file.size` 可直接读。
- 本项目统一用 `read_upload_limited` 分块读（`app/utils/file_handler.py:243-281`），而不是 `await file.read()`——**永远不要信任客户端声明的大小**，预检 + 分块累计双保险防内存 DoS。
- 文件名一律过 `get_safe_filename`（去 `/`、`\`、`\x00`）后才落盘。
- 三处上传的校验强度：聊天附件（扩展名 + magic bytes + 大小 + 配额）> 头像（扩展名 + 大小）≈ 知识库（扩展名 + 大小）。

### 5.13.8 后台任务与生命周期

- 所有 fire-and-forget 一律走 `spawn_background_task(coro, name)`（`app/core/task_runner.py`）：持引用、限并发（50）、统一异常日志。`chat.py` 有两处：保存回复 `chat_save_reply`（`app/routers/chat.py:654`）、标题生成 `chat_title_generate`（`app/routers/chat.py:668`），另有记忆摘要检查 `chat_summary_check`（`app/routers/chat.py:382-390`）。
- **SSE 端点的 session 生命周期与请求解耦**是本项目最重要的隐性约定：`chat.py` 全文件只用 `async_session_factory()`，`get_db` 只出现在鉴权依赖内部；`knowledge_router` 的流式管线同样如此。

---

## 本章知识点速查表

| 知识点 | 在本章的落点 | 要点 |
| :--- | :--- | :--- |
| `APIRouter` | `app/routers/chat.py:42`、`main.py:453-463` | 文件内建 router，`include_router` 时统一加前缀/tags |
| `/api/v1` 版本前缀 | `main.py:451` | 前端 `endpoints.ts` 同步维护，健康检查例外 |
| Swagger tags / summary | `main.py:453-463`、各端点装饰器 | tags 分组、summary 是接口名、docstring 是详情；无 `openapi_tags` 元数据 |
| `Depends` 参数级/装饰器级/依赖树 | `app/routers/chat.py:120-124`、`app/core/rate_limit.py:142` | 装饰器级只做副作用；依赖树同请求内缓存 |
| `get_db` 生成器依赖 | `app/db/database.py:79-109` | yield 前准备、后清理；auto-commit 兜底但响应后才落库 |
| JWT 鉴权依赖 | `app/utils/auth_utils.py:381-449` | Header 解析 → `decode_token` → type 校验 → 黑名单 → 返回 sub |
| 依赖工厂 | `app/core/rate_limit.py:120-181` | `rate_limit(endpoint_limit=N)` 返回 dependency |
| 固定窗口限流 | `app/core/rate_limit.py:40-93` | Redis `INCR`+`EXPIRE`，键含分钟桶；最长前缀匹配配置 |
| Pydantic `model_validator(mode="after")` | `app/schemas/chat.py:31-36` | 跨字段或关系校验（message 或附件至少一个） |
| `UploadFile` + `File()` / `Form()` | `app/routers/chat.py:762`、`app/routers/ppt_template_router.py:26-27` | multipart；分块限流读取防内存 DoS |
| magic bytes 校验 | `app/utils/file_handler.py:51-156` | 读文件头，拒绝伪装扩展名 |
| `StreamingResponse` + SSE | `app/routers/chat.py:685-693` | `text/event-stream`、`no-cache`、`X-Accel-Buffering: no` |
| SSE 协议格式 | `app/routers/knowledge_router.py:48-60` | `data: {json}\n\n`，双换行分帧，业务类型放 JSON 字段 |
| `FileResponse` | `app/routers/ppt_router.py:65-69` | 磁盘文件、自动 Range/ETag、`content_disposition_type` |
| 游标分页 | `app/routers/chat.py:919-952` | created_at 游标 > LIMIT/OFFSET |
| 显式 commit | `app/routers/note_router.py:57-59` | 写后立即读的场景必须响应前 commit |
| 全局异常处理器 | `app/core/failed_response_register.py` | BusinessError / RequestValidationError / Exception 三层 |
| 统一响应封装 | `app/core/success_response.py`、`failed_response.py` | `{code, message, data, request_id}`；404 统一防枚举 |
| Path 参数注册顺序 | `app/routers/note_router.py:82-85` | Starlette 按注册顺序匹配，静态路径要先注册 |
| 幂等键 | `app/services/database_session_manager.py:201-210` | 唯一性查询 + 409；注意本路由会吞掉该异常 |
| 后台任务治理 | `app/core/task_runner.py` | 持引用、限并发、统一异常日志 |
| 探针语义 | `app/routers/health.py:24-104` | liveness 永远 200；readiness 检查依赖 + 503 |
| `include_in_schema=False` | `app/routers/health.py:107` | `/metrics` 不进 Swagger |

---

## 自测题

**Q1. 为什么所有业务路由统一加 `/api/v1` 前缀，而 `/health`、`/ready`、`/metrics` 不加？前缀定义在哪里？**

<details><summary>答案要点</summary>

- 业务前缀集中定义在 `main.py:451`（`API_PREFIX = "/api/v1"`），由 `include_router(prefix=...)` 统一施加，路由文件内不写。
- 理由：① 网关/Nginx 按前缀分流；② 版本演进（v2 可并行）；③ 前端 `endpoints.ts` 一处对齐。
- 探针/指标不加前缀：K8s probe 与 Prometheus 抓取按根路径约定，且 `/health` 在 `main.py:448` 单独挂载（"不需要认证"）；`/metrics` 还 `include_in_schema=False`。

</details>

**Q2. `Depends` 在项目里有哪三种用法？`get_current_user_id` 依赖链上发生了什么？JWT 在哪里解码？**

<details><summary>答案要点</summary>

- 三种：参数级（`user_id = Depends(get_current_user_id)`）、装饰器级（`dependencies=[Depends(rate_limit(...))]`）、依赖的依赖（`get_current_user_id` 内 `Depends(get_db)`）。
- 链路：取 `Authorization` Header → 校验 `Bearer` 格式 → `decode_token`（`app/utils/auth_utils.py:173-201`，jose 验签 + exp）→ 校验 `type=="access"` → 查 Redis 黑名单（jti）→ 返回 `sub`（user_id）。
- 失败区分 `TOKEN_EXPIRED`(40101)/`TOKEN_INVALID`(40102)，走全局处理器成统一错误体。
- 端点函数只拿到 user_id，不接触 token 原文。

</details>

**Q3. `POST /chat/query` 为什么不用 `Depends(get_db)`？不这样做会出什么问题？**

<details><summary>答案要点</summary>

- 源码注释（`app/routers/chat.py:131-134`）：`StreamingResponse` 返回后请求上下文关闭 db，后续异步任务里 `db.execute()` 报 NoneType。
- SSE 生命周期（数十秒）远长于请求级 session；期间还要写库（保存回复/绑附件/后台标题）且并发写。
- 方案：全用 `async_session_factory()` 独立短事务（`chat.py:147/185/323/644`）。
- 替代方案的代价：长事务占连接池、异常留悬挂事务。

</details>

**Q4. 用户在前端点"发送"后，`/chat/query` 在返回响应之前（进入流之前）做了哪些事？按顺序说。**

<details><summary>答案要点</summary>

1. 限流（装饰器级 `rate_limit(endpoint_limit=10)`）+ 鉴权（`get_current_user_id`）。
2. Pydantic 校验 `QueryRequest`（message≤50000；message 与 attachment_ids 至少一个非空）。
3. 开独立 session：`get_or_create_session`（复用/新建）→ `set_trace_context` → 附件归属校验 `get_owned_list` + `bind_session` → commit。
4. 组装附件元数据 JSON（冗余进消息）、空消息占位（`[图片]/[视频]`）。
5. 保存用户消息（独立 session + commit，带 `idempotency_key` 幂等检查）。
6. 等 `stage1_complete`（≤30s），按附件/思考开关选 `agent_model`。
7. 获取 SSE 并发槽位（Redis 计数 ≤3）。
8. 并行 `_run_rag()` + `_run_memory_compression()`（`asyncio.gather`）。
9. 解析 `<referenced_notes>` / `<ppt_template>`，组装 system_prompt。
10. 返回 `StreamingResponse(generate_stream(), media_type="text/event-stream", headers=...)`。

</details>

**Q5. SSE 响应头里 `X-Accel-Buffering: no` 是干什么的？不写会怎样？SSE 一条消息的格式是什么？**

<details><summary>答案要点</summary>

- 关闭 Nginx `proxy_buffering` 对**本响应**的缓冲，否则事件被攒块转发，"打字机"变"憋大招"。
- 另有 `Cache-Control: no-cache`（禁缓存）、`Connection: keep-alive`。
- SSE 帧格式：`data: <json>\n\n`（双换行结束一帧）；本项目不用 `event:`/`id:` 字段，事件类型放在 JSON 的 `type`（chat）或 `event_type`（knowledge）里。
- 前端用 fetch + ReadableStream + 自写解析器（`front/src/utils/sseParser.ts`），不用原生 `EventSource`（它不支持 Header/POST）。

</details>

**Q6. 客户端在流式生成中途断开连接，服务端会发生什么？已生成的部分回答会落库吗？**

<details><summary>答案要点</summary>

- Starlette 感知断连后取消响应任务 → 生成器 `aclose` → 触发 `finally`：`_release_sse_slot` 释放 Redis 计数（`app/routers/chat.py:680-683`）。
- Redis 计数即使没释放也有 120s TTL 兜底。
- 若断连发生在 `spawn_background_task(_save_reply_and_bind())` 之前（即 done 之前），已生成的内容**不会落库**、附件不会绑定，退回孤儿态等 24h 清理（按代码结构的推断，⚠️ 未实测）。
- 代码没有 `request.is_disconnected()` 轮询——因为持续有产出，取消机制本身够用。

</details>

**Q7. 聊天附件上传做了哪些校验？magic bytes 校验解决了什么问题？和知识库上传的校验有何不同？**

<details><summary>答案要点</summary>

- 三层：分块限流读取（≤50MB，防内存 DoS）→ 扩展名白名单 + magic bytes 双重校验（`app/utils/file_handler.py:96-156`）→ 单类型大小（图片 10MB/视频 50MB）+ 用户总配额（500MB）。
- magic bytes 读文件头（PNG `\x89PNG`、JPEG `\xFF\xD8\xFF`、MP4 偏移 4 的 `ftyp` 等），防止 `evil.exe` 改名 `.png` 绕过扩展名检查。
- 知识库上传只有扩展名白名单（`.pdf/.md/.txt`），无 magic bytes——因为文档只在服务端解析文本，风险面小；聊天附件会被浏览器直接渲染。
- 存储路径 `data/chat_files/{user_id}/{file_id}{ext}`，不走公开静态目录，预览走鉴权端点（`GET /chat/files/{id}`，Header 或 `?token=`）。

</details>

**Q8. `FileResponse` 和 `StreamingResponse` 有什么区别？项目里各自用在哪？为什么下载端点不用 `StreamingResponse` 读文件？**

<details><summary>答案要点</summary>

- `FileResponse`：面向磁盘已存在的完整文件，自动 `Content-Length`、支持 HTTP Range（206）、`content_disposition_type` 控制 inline/attachment。用于 `/chat/files/{id}`、`/ppt/{id}`、`/tts/{id}`。
- `StreamingResponse`：面向运行时产生的字节流，长度未知，逐个 chunk 发送。用于两个 SSE 端点。
- 若用 `StreamingResponse` 手读文件：要自己实现 Range/ETag/断点续传（视频拖动进度条就废了），且大文件内存/IO 管理更麻烦——**能用框架的 `FileResponse` 就不要手写**。
- 鉴权差异：两个下载端点必须先做 JWT + 归属校验（404 统一防枚举），PPT 还要 `^[0-9a-f]{32}$` 正则防路径穿越。

</details>

**Q9.（进阶）统一响应格式是 `{code, message, data, request_id}`，为什么项目里几乎不用 FastAPI 的 `response_model`？这样做丢失了什么？**

<details><summary>答案要点</summary>

- 因为响应是"信封 + data"两层结构，挂 `response_model=NoteResponse` 会把信封字段裁掉。
- 项目改用 `XxxResponse.model_validate(obj).model_dump()` 做运行时校验与序列化（如 `app/routers/note_router.py:60`、`app/routers/chat.py:948-952`），并配 `field_serializer` 统一时间格式。
- 丢失：Swagger 里响应结构显示为空、无自动文档；`response_model` 本该提供的"文档 + 序列化 + 校验"三件事只保留了后两件。
- 可改进：定义泛型 `ApiResponse[T]` 模型挂到 `response_model`，兼顾信封与文档。

</details>

**Q10.（进阶）`note_router.py` 里为什么强调"静态路径必须注册在动态路径之前"，而 `chat.py` 也存在同类路径（`/chat/sessions` vs `/chat/{session_id}/messages`）却没有这个隐患？**

<details><summary>答案要点</summary>

- Starlette 按**注册顺序**逐个匹配（不是最长/最具体优先），`/note/recycle-bin` 若在 `/note/{note_id}` 之后注册会被当作 `note_id="recycle-bin"` 吞掉（源码注释 `app/routers/note_router.py:82-85`）。
- chat 的路径段数不同：`/chat/sessions` 是两段，`/chat/{session_id}/messages` 是三段，`/chat/sessions/{id}`（DELETE）与 `/chat/{session_id}/title`（PUT）方法也不同——所以没有歧义（但仍要看注册顺序：`DELETE /chat/sessions/{session_id}` 在 `GET /chat/sessions` 之后，两者段数不同不冲突）。
- 结论：新增路由时先自查"静态段是否会被同段数的动态路由先匹配"。

</details>

---

> **本章与后续章节的衔接**：路由层只是"入口"，它调用的 `NoteService`/`ChatService`/`CategoryService` 等业务实现见第 6 章；`stream_chat_graph` 内部的双 Agent 编排（分类器、ReAct / Plan-and-Execute、Reflection、工具系统）见第 7 章；RAG 检索管线（HyDE、双源检索、重排）见第 8 章。

---

➡️ 上一章：**[第 4 章 数据模型与数据库层](04-数据模型与数据库层.md)** ｜ 下一章：**[第 6 章 业务服务层](06-业务服务层.md)**
