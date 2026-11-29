"""Independent authentication for OMP Studio (no dependency on peanut)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Header, HTTPException
from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("OMP_STUDIO_DATA") or (ROOT / "data"))
AUTH_FILE = DATA_DIR / "auth.json"
TOKEN_FILE = ROOT / ".studio-token"
TOKEN_TTL_SECONDS = 30 * 86400


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    s = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 120_000)
    return s, dk.hex()


def _write_secret_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _load_or_init() -> dict[str, Any]:
    if AUTH_FILE.is_file():
        try:
            data = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("hmac_secret"):
                return data
        except (OSError, ValueError):
            pass

    bootstrap = os.environ.get("OMP_STUDIO_TOKEN", "").strip() or f"omp_{secrets.token_urlsafe(24)}"
    data = {
        "username": "admin",
        "hmac_secret": secrets.token_hex(32),
        "api_token_hash": _sha256_hex(bootstrap),
        "password_salt": "",
        "password_hash": "",
        "created_at": int(time.time()),
    }
    _write_secret_file(AUTH_FILE, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    _write_secret_file(TOKEN_FILE, bootstrap + "\n")
    return data


def _save(data: dict[str, Any]) -> None:
    _write_secret_file(AUTH_FILE, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _sign_session(username: str, secret: str) -> str:
    payload = {"sub": username, "adm": True, "exp": int(time.time()) + TOKEN_TTL_SECONDS}
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).digest())
    return f"omps.{body}.{sig}"


def verify_bearer(token: str) -> tuple[str, bool]:
    tok = (token or "").strip()
    if not tok:
        raise HTTPException(status_code=401, detail="missing_token")
    data = _load_or_init()

    env_tok = os.environ.get("OMP_STUDIO_TOKEN", "").strip()
    if env_tok and hmac.compare_digest(tok, env_tok):
        return data.get("username") or "admin", True

    api_hash = str(data.get("api_token_hash") or "")
    if api_hash and hmac.compare_digest(_sha256_hex(tok), api_hash):
        return data.get("username") or "admin", True

    if tok.startswith("omps."):
        parts = tok.split(".")
        if len(parts) == 3:
            _, body, sig = parts
            secret = str(data.get("hmac_secret") or "")
            expected = _b64e(hmac.new(secret.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).digest())
            if hmac.compare_digest(sig, expected):
                try:
                    payload = json.loads(_b64d(body).decode("utf-8"))
                    if int(payload.get("exp") or 0) > int(time.time()):
                        return str(payload.get("sub") or "admin"), bool(payload.get("adm", True))
                except (ValueError, KeyError):
                    pass

    raise HTTPException(status_code=401, detail="invalid_token")


def _bearer(authorization: str) -> str:
    head, _, tok = (authorization or "").strip().partition(" ")
    return tok.strip() if head.lower() == "bearer" else ""


router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.get("/status")
def auth_status() -> dict[str, Any]:
    data = _load_or_init()
    return {"ok": True, "username": data.get("username") or "admin", "has_password": bool(data.get("password_hash"))}


@router.post("/login")
def auth_login(body: dict = Body(default_factory=dict)) -> JSONResponse:
    data = _load_or_init()
    token_in = str(body.get("token") or "").strip()
    if token_in:
        try:
            user, admin = verify_bearer(token_in)
        except HTTPException:
            return JSONResponse({"error": "令牌无效或已过期", "error_code": "invalid_token"}, status_code=401)
        return JSONResponse({"ok": True, "token": token_in, "user": user, "admin": admin,
                             "has_password": bool(data.get("password_hash"))})

    username = str(body.get("username") or "admin").strip()
    password = str(body.get("password") or "")
    if not password:
        return JSONResponse({"error": "请输入密码或访问令牌", "error_code": "bad_input"}, status_code=400)
    if username != (data.get("username") or "admin"):
        return JSONResponse({"error": "用户名或密码错误", "error_code": "invalid_token"}, status_code=401)
    salt = str(data.get("password_salt") or "")
    pw_hash = str(data.get("password_hash") or "")
    if not salt or not pw_hash:
        return JSONResponse({"error": "尚未设置管理员密码，请先使用初始令牌登录后设置密码", "error_code": "invalid_token"},
                            status_code=401)
    _, calc = _hash_password(password, salt)
    if not hmac.compare_digest(calc, pw_hash):
        return JSONResponse({"error": "用户名或密码错误", "error_code": "invalid_token"}, status_code=401)
    session_tok = _sign_session(username, str(data["hmac_secret"]))
    return JSONResponse({"ok": True, "token": session_tok, "user": username, "admin": True, "has_password": True})


@router.get("/me")
def auth_me(authorization: str = Header("")) -> JSONResponse:
    tok = _bearer(authorization)
    if not tok:
        return JSONResponse({"error": "未提供令牌", "error_code": "missing_token"}, status_code=401)
    try:
        user, admin = verify_bearer(tok)
    except HTTPException:
        return JSONResponse({"error": "令牌无效或已过期", "error_code": "invalid_token"}, status_code=401)
    data = _load_or_init()
    return JSONResponse({"ok": True, "user": user, "admin": admin, "has_password": bool(data.get("password_hash"))})


@router.post("/password")
def auth_password(body: dict = Body(default_factory=dict), authorization: str = Header("")) -> JSONResponse:
    tok = _bearer(authorization)
    if not tok:
        return JSONResponse({"error": "未提供令牌", "error_code": "missing_token"}, status_code=401)
    try:
        verify_bearer(tok)
    except HTTPException:
        return JSONResponse({"error": "令牌无效或已过期", "error_code": "invalid_token"}, status_code=401)

    new_pw = str(body.get("new_password") or "")
    if len(new_pw) < 6:
        return JSONResponse({"error": "新密码至少 6 位", "error_code": "bad_input"}, status_code=400)

    data = _load_or_init()
    if data.get("password_hash"):
        cur_pw = str(body.get("current_password") or "")
        _, calc = _hash_password(cur_pw, str(data.get("password_salt") or ""))
        if not cur_pw or not hmac.compare_digest(calc, str(data["password_hash"])):
            return JSONResponse({"error": "当前密码错误", "error_code": "invalid_token"}, status_code=401)

    salt, pw_hash = _hash_password(new_pw)
    data["password_salt"] = salt
    data["password_hash"] = pw_hash
    _save(data)
    return JSONResponse({"ok": True, "has_password": True, "detail": "管理员密码已更新"})
