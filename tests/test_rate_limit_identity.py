"""
限流身份解析测试（P1: CI 可跑，无 DB / Redis / LLM 外部依赖）

覆盖 app/core/rate_limit.py 的 _resolve_identity()。

背景（修复的缺陷）：
    限流依赖原本直接读 request.state.user_id，但全项目没有任何地方写入该属性
    ——因为 FastAPI 把**路由级依赖**插到依赖列表头部（fastapi/routing.py 的
    dependencies.insert(0)），而本项目限流统一写成路由装饰器级
    dependencies=[Depends(rate_limit(...))]，函数参数级的
    Depends(get_current_user_id) 必然后执行。

    结果：限流标识永远是 anon:{IP}，注释宣称的「100 次/分钟/用户」实际是
    「每 IP」，同一 NAT 后的多个用户共享额度、互相误伤。

修复方式：让限流层自己解析 Bearer token，与依赖执行顺序彻底解耦。

运行: python -m pytest tests/test_rate_limit_identity.py -v
"""

import importlib

import pytest
from starlette.requests import Request

from app.core.rate_limit import _resolve_identity

TEST_SECRET = "k9Xp2s5v8y1B4e7h0K3m6N9qRt2Wx5ZaCbDfGiLp"


def _make_request(headers=None, client=("1.2.3.4", 1234)) -> Request:
    """构造一个最小可用的 Starlette Request 桩（不经过 ASGI 服务器）"""
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/test",
        "query_string": b"",
        "headers": raw_headers,
        "client": client,
    }
    return Request(scope)


@pytest.fixture
def auth(monkeypatch):
    """在受控 JWT_SECRET 下重载 auth_utils，返回模块本身"""
    monkeypatch.setenv("JWT_SECRET", TEST_SECRET)
    import app.utils.auth_utils as auth_module
    importlib.reload(auth_module)
    return auth_module


# ========== 已认证：必须按 user_id 计数 ==========

class TestAuthenticatedIdentity:
    """带有效 access token 时必须返回 sub，而不是 IP"""

    def test_valid_access_token_returns_user_id(self, auth):
        token = auth.create_access_token("user-uuid-1234")
        request = _make_request({"Authorization": f"Bearer {token}"})
        assert _resolve_identity(request) == "user-uuid-1234"

    def test_bearer_scheme_is_case_insensitive(self, auth):
        token = auth.create_access_token("user-uuid-1234")
        request = _make_request({"Authorization": f"bearer {token}"})
        assert _resolve_identity(request) == "user-uuid-1234"

    def test_state_user_id_takes_priority(self, auth):
        """若将来加了中间件写入 state，应优先采信，不再重复解析 token"""
        token = auth.create_access_token("token-user")
        request = _make_request({"Authorization": f"Bearer {token}"})
        request.state.user_id = "state-user"
        assert _resolve_identity(request) == "state-user"

    def test_two_users_do_not_share_quota(self, auth):
        """同一 IP 上的两个已认证用户必须得到不同标识（修复的核心价值）"""
        req_a = _make_request({"Authorization": f"Bearer {auth.create_access_token('user-a')}"})
        req_b = _make_request({"Authorization": f"Bearer {auth.create_access_token('user-b')}"})
        assert _resolve_identity(req_a) != _resolve_identity(req_b)


# ========== 未认证 / 无效凭证：必须退化为 anon:{IP} ==========

class TestAnonymousFallback:
    """登录/注册等未认证接口仍按 IP 限流，防暴力破解语义不能丢"""

    def test_no_authorization_header(self):
        assert _resolve_identity(_make_request()) == "anon:1.2.3.4"

    def test_invalid_token_falls_back_to_ip(self, auth):
        request = _make_request({"Authorization": "Bearer not-a-real-jwt"})
        assert _resolve_identity(request) == "anon:1.2.3.4"

    def test_expired_token_falls_back_to_ip(self, auth, monkeypatch):
        token = auth.create_access_token("user-x")
        # 关闭过期校验抛错路径：直接把有效期设为负数后重签
        monkeypatch.setattr(auth, "ACCESS_TOKEN_EXPIRE_MINUTES", -1)
        expired = auth.create_access_token("user-x")
        request = _make_request({"Authorization": f"Bearer {expired}"})
        assert _resolve_identity(request) == "anon:1.2.3.4"

    def test_refresh_token_is_not_an_identity(self, auth):
        """refresh token 的类型不是 access，不得当作限流身份"""
        refresh, _jti = auth.create_refresh_token("user-y")
        request = _make_request({"Authorization": f"Bearer {refresh}"})
        assert _resolve_identity(request) == "anon:1.2.3.4"

    def test_malformed_header_without_token(self):
        assert _resolve_identity(_make_request({"Authorization": "Bearer"})) == "anon:1.2.3.4"

    def test_non_bearer_scheme(self, auth):
        token = auth.create_access_token("user-z")
        request = _make_request({"Authorization": f"Basic {token}"})
        assert _resolve_identity(request) == "anon:1.2.3.4"

    def test_missing_client_falls_back_to_unknown(self):
        assert _resolve_identity(_make_request(client=None)) == "anon:unknown"

    def test_anonymous_prefix_distinguishes_from_real_user_id(self):
        """anon: 前缀保证匿名标识不会与真实 user_id 撞键"""
        assert _resolve_identity(_make_request()).startswith("anon:")
