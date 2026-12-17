"""
认证模块

提供 JWT-like 令牌生成和验证（使用 HMAC-SHA256，无外部依赖）。
"""

import hmac
import hashlib
import json
import time
import secrets
import logging
import asyncio
from datetime import datetime
from typing import Optional, Dict, Any

from fastapi import HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

# 服务器启动时生成的随机密钥
_secret_key = secrets.token_hex(32)

# 密码哈希 — 使用 hashlib.pbkdf2_hmac (SHA-256 + 随机盐)
_PWHASH_ALGO = "sha256"
_PWHASH_ITER = 600000
_PWHASH_SALT_LEN = 16


def hash_password(password: str) -> str:
    """返回 salt$digest （十六进制）"""
    salt = secrets.token_hex(_PWHASH_SALT_LEN)
    dk = hashlib.pbkdf2_hmac(
        _PWHASH_ALGO, password.encode(), salt.encode(), _PWHASH_ITER
    )
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """验证密码是否与存储的 salt$digest 匹配"""
    try:
        salt, digest = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac(
            _PWHASH_ALGO, password.encode(), salt.encode(), _PWHASH_ITER
        )
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, AttributeError):
        return False


# 不受认证保护的路径前缀（只放真正需要匿名访问的路径）
# 注意：不能把整个 /api/auth/ 放进来，否则 /api/auth/users 等用户管理接口
# 会在未认证的情况下暴露，攻击者可自行创建管理员账号。
PUBLIC_PATHS = [
    "/static/",
    "/api/health",
]

# 需要匿名访问的精确路径（登录、首次运行凭证）
PUBLIC_EXACT_PATHS = {
    "/api/auth/login",
    "/api/auth/first-run-credentials",
}

# 令牌过期时间（天数）
TOKEN_EXPIRE_DAYS = 7


def create_token(username: str) -> str:
    """创建认证令牌"""
    payload = {
        "username": username,
        "exp": int(time.time()) + 86400 * TOKEN_EXPIRE_DAYS,
        "iat": int(time.time()),
    }
    payload_hex = json.dumps(payload, separators=(",", ":")).encode().hex()
    sig = hmac.new(
        _secret_key.encode(), payload_hex.encode(), hashlib.sha256
    ).hexdigest()
    return f"{payload_hex}.{sig}"


def verify_token(token: str) -> Optional[Dict[str, Any]]:
    """验证令牌，成功返回 payload，失败返回 None"""
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_hex, sig = parts
        expected = hmac.new(
            _secret_key.encode(), payload_hex.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(bytes.fromhex(payload_hex))
        if payload["exp"] < time.time():
            return None
        return payload
    except Exception as e:
        logger.debug(f"令牌验证失败: {e}")
        return None


# API Key 哈希算法标识
_APIKEY_ALGO = "sha256"


def hash_api_key(api_key: str) -> str:
    """返回 API Key 的哈希（sha256$<hex>），数据库中不存明文"""
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    return f"{_APIKEY_ALGO}${digest}"


def verify_api_key(api_key: str) -> bool:
    """验证 API Key 是否存在于数据库中（enabled=True）"""
    if not api_key:
        return False
    try:
        from ..database.models import AuthApiKey
        from ..database.session import get_session_local

        with get_session_local()() as db:
            stored = (
                db.query(AuthApiKey)
                .filter(
                    AuthApiKey.enabled == True,  # noqa: E712
                )
                .all()
            )
            target = hash_api_key(api_key)
            for item in stored:
                if hmac.compare_digest(item.api_key_hash, target):
                    item.last_used_at = datetime.now()
                    db.commit()
                    return True
    except Exception as e:
        logger.debug(f"API Key 校验失败: {e}")
    return False


def is_public_path(path: str) -> bool:
    """判断路径是否允许匿名访问"""
    if path in PUBLIC_EXACT_PATHS:
        return True
    for prefix in PUBLIC_PATHS:
        if path.startswith(prefix):
            return True
    return False


def _is_user_enabled(username: str, require_admin_role: bool = False) -> bool:
    """确认令牌对应的用户仍存在且启用；可选要求管理员角色。"""
    if not username:
        return False
    try:
        from ..database.models import AuthUser
        from ..database.session import get_session_local

        with get_session_local()() as db:
            user = (
                db.query(AuthUser)
                .filter(
                    AuthUser.username == username,
                    AuthUser.enabled == True,  # noqa: E712
                )
                .first()
            )
            if user is None:
                return False
            if require_admin_role and user.role != "admin":
                return False
            return True
    except Exception as e:
        logger.debug(f"校验用户状态失败: {e}")
        return False


async def authenticate_websocket(
    websocket: WebSocket, require_admin_role: bool = False
) -> bool:
    """WebSocket 认证：连接后第一条消息必须是 {type:'auth', token}。"""
    await websocket.accept()
    try:
        message = await asyncio.wait_for(websocket.receive_json(), timeout=10)
    except Exception:
        message = None

    token = ""
    if isinstance(message, dict) and message.get("type") == "auth":
        token = str(message.get("token") or "")
    if not token:
        token = str(
            websocket.query_params.get("token")
            or websocket.query_params.get("api_key")
            or ""
        )

    if token:
        payload = verify_token(token)
        if payload is not None and _is_user_enabled(
            str(payload.get("username", "")), require_admin_role
        ):
            return True
        if verify_api_key(token):
            return True

    try:
        await websocket.close(code=1008)
    except Exception:
        pass
    return False


def require_admin(request: Request) -> None:
    """要求当前请求具备管理员权限（API Key 视为完全信任）。"""
    if getattr(request.state, "auth_method", "") == "apikey":
        return

    username = getattr(request.state, "user", "")
    if not username:
        raise HTTPException(status_code=401, detail="未授权")

    # 延迟导入，避免 auth.py 与 database 模块之间形成循环依赖
    from ..database.models import AuthUser
    from ..database.session import get_session_local

    with get_session_local()() as db:
        user = (
            db.query(AuthUser)
            .filter(
                AuthUser.username == username, AuthUser.enabled == True
            )  # noqa: E712
            .first()
        )
        if user is None:
            raise HTTPException(status_code=401, detail="用户不存在或已被禁用")
        if user.role != "admin":
            raise HTTPException(status_code=403, detail="需要管理员权限")


async def auth_middleware(request: Request, call_next):
    """
    FastAPI 中间件：对 API 请求进行认证检查
    跳过公开路径和静态文件。

    支持两种认证方式：
      1. Authorization: Bearer <token>（登录令牌）
      2. X-API-Key: <api_key>（API Key，Bearer 令牌验证失败时也回退尝试）
    """
    path = request.url.path

    # 非 API 路径或公开路径跳过
    if not path.startswith("/api/") or is_public_path(path):
        return await call_next(request)

    # 方式一：X-API-Key 请求头
    api_key = request.headers.get("X-API-Key", "")
    if api_key and verify_api_key(api_key):
        request.state.user = "apikey"
        request.state.auth_method = "apikey"
        return await call_next(request)

    # 方式二：Authorization: Bearer <token>
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]  # 去掉 "Bearer "
        payload = verify_token(token)
        if payload is not None and _is_user_enabled(payload.get("username", "")):
            # 将用户信息存入 request.state
            request.state.user = payload["username"]
            request.state.auth_method = "token"
            return await call_next(request)

        # Bearer 令牌无效时，回退尝试当作 API Key
        if payload is None and verify_api_key(token):
            request.state.user = "apikey"
            request.state.auth_method = "apikey"
            return await call_next(request)

    return JSONResponse(
        status_code=401,
        content={"detail": "未授权，请提供有效的登录令牌或 API Key"},
    )
