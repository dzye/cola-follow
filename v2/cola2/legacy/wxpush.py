"""Independent WXPush delivery. Neither the observer nor the sender controls qB."""

import json
import re
from http.client import HTTPException
from urllib import error, parse, request

from .clients import NoRedirect, Problem


def endpoint(value):
    # WXPush accepts an authorization header. No credentials, query or custom
    # redirect target belong in the saved address or in a user-visible error.
    if (
        isinstance(value, str)
        and len(value) <= 512
        and value.isascii()
        and re.fullmatch(
            r"https?://(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]{1,5})?(?:/wxsend)?/?",
            value,
        )
    ):
        try:
            parts = parse.urlsplit(value)
            if parts.hostname and parts.port != 0:
                return f"{parts.scheme}://{parts.netloc.lower()}"
        except ValueError:
            pass
    raise Problem(
        "请填写 WXPush 服务地址，例如 http://wxpush:3939，不要包含密钥或其他路径"
    )


def send_wxpush(url, token, title, content):
    payload = json.dumps(
        dict(title=title, content=content), ensure_ascii=False
    ).encode()
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,512}", token):
        raise Problem("请填写有效的 WXPush API Token")
    req = request.Request(
        endpoint(url) + "/wxsend",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
        },
    )
    opener = request.build_opener(NoRedirect(), request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=6) as response:
            result = json.loads(response.read(4096))
            if (
                response.status == 200
                and isinstance(result, dict)
                and re.fullmatch(
                    r"Successfully sent messages to [1-9][0-9]* user\(s\)\. First response: ok",
                    str(result.get("msg")),
                )
            ):
                return
    except error.HTTPError as exc:
        with exc:
            if exc.code in (401, 403):
                raise Problem("WXPush 拒绝访问，请检查 API Token") from None
            if exc.code == 500:
                try:
                    detail = exc.read(2048)
                except (OSError, HTTPException):
                    detail = b""
                if b"Failed to get access token" in detail:
                    raise Problem(
                        "WXPush 无法获取微信访问令牌，请核对测试号配置"
                    ) from None
                if b"Failed to send messages" in detail:
                    raise Problem(
                        "微信未受理，请核对关注状态、OpenID 和模板 ID"
                    ) from None
            transient = exc.code in (408, 429) or exc.code >= 500
            raise Problem(
                f"WXPush 请求失败（HTTP {exc.code}）", "retry" if transient else ""
            ) from None
    except (OSError, HTTPException):
        raise Problem("无法连接 WXPush，请检查地址和容器网络", "retry") from None
    except (ValueError, RecursionError):
        pass
    raise Problem("未收到 WXPush 的有效成功回执，请检查服务地址和版本")
