"""认证中间件公开路径测试。

回归背景：曾经把整个 ``/api/auth/`` 前缀设为公开，导致
``POST /api/auth/users`` 可以在未登录时创建管理员账号。
"""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from video_organizer.web import auth
from video_organizer.web.auth import is_public_path
from video_organizer.utils.llm_translator import is_safe_provider_url


def test_login_is_public():
    assert is_public_path("/api/auth/login")


def test_user_management_requires_auth():
    assert not is_public_path("/api/auth/users")
    assert not is_public_path("/api/auth/users/1")
    assert not is_public_path("/api/auth/users/1/password")
    assert not is_public_path("/api/auth/me")


def test_other_api_requires_auth():
    assert not is_public_path("/api/config")
    assert not is_public_path("/api/manual/validate")
    assert not is_public_path("/api/logs/files")


def test_static_and_health_stay_public():
    assert is_public_path("/api/health")
    assert is_public_path("/static/app.js")


def test_websockets_are_not_public_http_paths():
    assert not is_public_path("/api/tasks/ws/progress")
    assert not is_public_path("/api/tasks/ws/dashboard")
    assert not is_public_path("/api/logs/ws/video-organizer.log")


def test_provider_url_blocks_metadata_targets():
    assert is_safe_provider_url("https://api.openai.com/v1/chat/completions")
    assert is_safe_provider_url("http://192.168.2.3:8082/v1/chat/completions")
    assert not is_safe_provider_url("http://100.100.200.200/latest/meta-data/")
    assert not is_safe_provider_url("http://169.254.169.254/latest/meta-data/")
    assert not is_safe_provider_url("file:///etc/passwd")
    assert not is_safe_provider_url("ftp://example.com/x")


def test_require_admin_resolves_database_module(monkeypatch):
    """require_admin 位于 web 包，数据库相对导入必须是 ..database。"""

    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return SimpleNamespace(role="admin", enabled=True)

    class FakeDB:
        def query(self, model):
            return FakeQuery()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        "video_organizer.database.session.get_session_local",
        lambda: FakeDB,
    )
    request = SimpleNamespace(state=SimpleNamespace(auth_method="jwt", user="admin"))
    auth.require_admin(request)


def test_require_admin_rejects_non_admin(monkeypatch):
    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return SimpleNamespace(role="user", enabled=True)

    class FakeDB:
        def query(self, model):
            return FakeQuery()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        "video_organizer.database.session.get_session_local",
        lambda: FakeDB,
    )
    request = SimpleNamespace(state=SimpleNamespace(auth_method="jwt", user="bob"))
    with pytest.raises(HTTPException) as exc:
        auth.require_admin(request)
    assert exc.value.status_code == 403
