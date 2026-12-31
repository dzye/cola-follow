"""User-authorized fnOS Media login. Never use the NAS login database."""

import json
import os
import re
import secrets
from urllib import error, parse, request

from cryptography.fernet import Fernet, InvalidToken

from ..clients import Problem
from .engine import media


class SignInRequired(Problem):
    """A saved login was rejected. Do not retry it on a timer."""


def cipher(folder, create=False):
    key = folder.parent / ".scraper.key"
    if create and not key.exists():
        with os.fdopen(
            os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as out:
            out.write(Fernet.generate_key())
            out.flush()
            os.fsync(out.fileno())
    if key.is_symlink() or key.stat().st_mode & 0o077:
        raise SignInRequired("影视密钥权限异常，请检查数据卷")
    return Fernet(key.read_bytes())


def seal(folder, session):
    return cipher(folder, True).encrypt(json.dumps(session).encode()).decode()


def unseal(folder, value, endpoint, host):
    try:
        session = json.loads(cipher(folder).decrypt(value.encode()))
        if session["endpoint"] == endpoint and session["host"] == host:
            return session
    except (OSError, ValueError, InvalidToken, TypeError, KeyError, AttributeError):
        pass
    raise SignInRequired("无法恢复影视授权，请重新登录")


def _compat(device, path, token="", body=None):
    header = (
        f'MediaBrowser Client="Cola", Device="Cola", DeviceId="{device}", Version="1.0"'
    )
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        header += f', Token="{token}"'
        headers["X-Emby-Token"] = token
    headers["X-Emby-Authorization"] = header
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = request.Request(media.BASE.rstrip("/") + path, data=data, headers=headers)
    try:
        with media.opener.open(req, timeout=media.TIMEOUT) as response:
            if path == "/Sessions/Logout":
                return {}
            result = json.loads(response.read(1024 * 1024))
            if isinstance(result, dict):
                return result
    except error.HTTPError as exc:
        exc.close()
        if exc.code == 401 or (body is not None and exc.code in (400, 403)):
            raise SignInRequired(
                "飞牛影视未接受授权，请核对影视账号后重新登录"
            ) from None
        raise Problem(f"飞牛影视接口返回 HTTP {exc.code}，未重复登录") from None
    except (OSError, ValueError):
        pass
    raise Problem("飞牛影视连接失败或响应无效，请稍后重试")


def _server(session):
    info = _compat(session["device"], "/System/Info/Public")
    server = info.get("Id")
    if (
        info.get("OperatingSystem") != "fnOS"
        or not isinstance(server, str)
        or not server
        or server != session.get("server", server)
    ):
        raise SignInRequired("影视服务器身份发生变化，请核对服务地址")
    return server


def _profile(session):
    profile = _compat(session["device"], "/Users/" + session["uid"], session["token"])
    if str(profile.get("Id")) != session["uid"]:
        raise Problem("无法核对影视账号身份，已中止本次任务")


def _login(session):
    result = _compat(
        session["device"],
        "/Users/AuthenticateByName",
        body={"Username": session["username"], "Pw": session["password"]},
    )
    uid = str((result.get("User") or {}).get("Id") or "")
    token = result.get("AccessToken")
    if (
        not re.fullmatch("[a-zA-Z0-9_-]{1,128}", uid)
        or uid != session.get("uid", uid)
        or not isinstance(token, str)
        or not re.fullmatch(r'[^"\\\s]{1,4096}', token)
        or not token.isascii()
        or not token.isprintable()
    ):
        raise SignInRequired("飞牛影视登录未通过，请检查账号和密码")
    new = dict(session, uid=uid, token=token)
    _profile(new)
    return new


def login(endpoint, host, username, password):
    dest = parse.urlsplit(endpoint)
    if (
        dest.scheme not in ("http", "https")
        or not dest.hostname
        or dest.username is not None
        or dest.path
        or dest.query
        or dest.fragment
        or endpoint != media.BASE.rstrip("/")
    ):
        raise Problem("请配置可信的飞牛影视服务根地址")
    if (
        not isinstance(username, str)
        or not 1 <= len(username.strip()) <= 256
        or not isinstance(password, str)
        or not 1 <= len(password) <= 2048
    ):
        raise Problem("请填写影视账号和密码")
    session = dict(
        endpoint=endpoint,
        host=host,
        username=username.strip(),
        password=password,
        device="cola-" + secrets.token_hex(16),
    )
    session["server"] = _server(session)
    return _login(session)


def ensure(session):
    _server(session)
    if session.get("token"):
        try:
            _profile(session)
            return session
        except SignInRequired:
            pass
    # Only a missing session or a confirmed 401 can cause one password submission.
    return _login(session)


def logout(session):
    if session.get("token"):
        _server(session)
        _compat(session["device"], "/Sessions/Logout", session["token"], {})
