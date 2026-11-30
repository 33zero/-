"""
消息持久化的异常穿透测试（P1: CI 可跑，无 DB / Redis / LLM 外部依赖）

覆盖 app/services/chat_service.py 的 save_message_with_commit()。

背景（修复的缺陷）：
    会话管理器在幂等键重复时抛 BusinessError(IDEMPOTENCY_DUPLICATE, 409)，
    但 save_message_with_commit 的 `except Exception` 把它一并吞掉并返回 None。
    调用方（routers/chat.py）看不出任何异常，照常继续生成回答，
    用户拿到的是一个完全正常的 HTTP 200 SSE 流——重复提交悄无声息。

修复方式：BusinessError 单独放行（raise），只有真正的意外异常才降级为 None。

运行: python -m pytest tests/test_chat_service_error_passthrough.py -v
"""

import pytest

from app.core.failed_response import BusinessError, ErrorCode
from app.services.chat_service import ChatService


class _FakeSession:
    """最小异步会话桩：save_message_with_commit 只用到 commit()"""

    async def commit(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeSessionManager:
    """按需在 add_message 里抛出指定异常"""

    def __init__(self, exc: Exception = None):
        self.exc = exc
        self.calls = 0

    async def add_message(self, db, session_id, user_id, role, content,
                          idempotency_key=None, attachments_json=None):
        self.calls += 1
        if self.exc:
            raise self.exc
        from types import SimpleNamespace
        return SimpleNamespace(id=42)


@pytest.fixture
def patched_factory(monkeypatch):
    """把 chat_service 里的 async_session_factory 换成返回 _FakeSession 的工厂"""
    import app.services.chat_service as cs
    monkeypatch.setattr(cs, "async_session_factory", lambda: _FakeSession())


# ========== 业务异常必须上抛 ==========

class TestBusinessErrorPropagates:
    """幂等冲突等业务异常必须穿透，交由全局处理器返回 409"""

    @pytest.mark.asyncio
    async def test_idempotency_duplicate_is_reraised(self, patched_factory):
        exc = BusinessError(
            code=ErrorCode.IDEMPOTENCY_DUPLICATE,
            message="请求重复提交",
            http_status=409,
        )
        service = ChatService(session_manager=_FakeSessionManager(exc))

        with pytest.raises(BusinessError) as ei:
            await service.save_message_with_commit(
                "session-1", "user-1", "user", "hi", "idem-key-1"
            )
        assert ei.value.code == ErrorCode.IDEMPOTENCY_DUPLICATE
        assert ei.value.http_status == 409

    @pytest.mark.asyncio
    async def test_any_business_error_is_reraised(self, patched_factory):
        """不针对单一错误码——所有 BusinessError 都应放行"""
        exc = BusinessError(code=ErrorCode.SESSION_NOT_FOUND, http_status=404)
        service = ChatService(session_manager=_FakeSessionManager(exc))

        with pytest.raises(BusinessError):
            await service.save_message_with_commit(
                "session-2", "user-1", "user", "hi"
            )


# ========== 意外异常仍然降级为 None（保持原有容错语义）==========

class TestUnexpectedErrorStillSwallowed:
    """真正的意外异常不应让整轮对话失败，仍返回 None"""

    @pytest.mark.asyncio
    async def test_generic_exception_returns_none(self, patched_factory):
        service = ChatService(session_manager=_FakeSessionManager(RuntimeError("db 连接断了")))
        result = await service.save_message_with_commit(
            "session-3", "user-1", "user", "hi"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_success_returns_message_id(self, patched_factory):
        service = ChatService(session_manager=_FakeSessionManager())
        result = await service.save_message_with_commit(
            "session-4", "user-1", "user", "hi"
        )
        assert result == 42
