#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 xieyin contributors
"""Cola 2026-12-29: token-only client, no DB access or library removal."""
import hashlib
import json
import os
import random
import re
import time
import urllib.parse
import urllib.request

# 官方前端硬编码的签名常量（非用户凭据）
SALT = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
APIKEY = "16CCEB3D-AB42-077D-36A1-F355324E4237"
BASE = os.environ.get("XIEYIN_FNOS_API") or "http://127.0.0.1:8005"
API = "/v/api/v1"
TIMEOUT = 10


def _md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def _pu(params: dict) -> str:
    """复刻前端 pu()：key 排序 + URLSearchParams 编码 + '+' 换 %20"""
    parts = []
    for k in sorted(params or {}):
        v = params[k]
        if v is None:
            continue
        parts.append(urllib.parse.quote_plus(str(k)) + "=" +
                     urllib.parse.quote_plus(str(v)))
    return "&".join(parts).replace("+", "%20")


def _hu(a: str) -> str:
    """复刻前端 hu()：md5(decodeURIComponent(...))"""
    t = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", a or "")
    try:
        return _md5(urllib.parse.unquote(t))
    except Exception:
        return _md5(a or "")


def _authx(path: str, params: dict, is_get: bool) -> str:
    a = _pu(params) if is_get else json.dumps(
        params or {}, separators=(",", ":"), ensure_ascii=False)
    o = _hu(a) if is_get else _md5(a)
    nonce = str(random.randint(100000, 999999))
    ts = str(int(time.time() * 1000))
    sig = _md5("_".join([SALT, path, nonce, ts, o, APIKEY]))
    return "nonce=%s&timestamp=%s&sign=%s" % (nonce, ts, sig)


def _request(method: str, path: str, token: str,
             body=None, query=None) -> dict:
    """发一个带 authx 签名的请求；body 必须与签名输入逐字节一致。"""
    q = dict(query or {})
    if method == "GET":
        ax = _authx(path, q, True)
        data = None
    else:
        payload = body if body is not None else {}
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        ax = _authx(path, payload, False)
        data = text.encode("utf-8")
    url = BASE + path + ("?" + urllib.parse.urlencode(q) if q else "")
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"User-Agent": "Mozilla/5.0",
                 "Content-Type": "application/json",
                 "authx": ax, "Authorization": token or ""})
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"code": -1, "msg": repr(e)[:160]}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


class Client:
    def __init__(self, token: str):
        self.token = token

    def list(self) -> list:
        r = _request("GET", API + "/mdb/list", self.token)
        if r.get("code") != 0:
            raise RuntimeError("mdb/list: %s %s" % (r.get("code"), r.get("msg")))
        d = r.get("data")
        libs = d.get("list") if isinstance(d, dict) else d
        return list(libs or [])

    def get_edit_detail(self, item_guid: str) -> dict:
        """读取条目编辑详情（save 时原样回传，避免覆盖其它元数据字段）"""
        r = _request("POST", API + "/item/getEditDetail", self.token,
                     body={"item_guid": item_guid})
        if r.get("code") != 0:
            raise RuntimeError("getEditDetail: %s %s" % (r.get("code"), r.get("msg")))
        return dict(r.get("data") or {})

    def save_edit_detail(self, payload: dict) -> None:
        r = _request("POST", API + "/item/saveEditDetail", self.token,
                     body=payload)
        if r.get("code") != 0:
            raise RuntimeError("saveEditDetail: %s %s" % (r.get("code"), r.get("msg")))

    def upload_image(self, file_path: str, image_type: str = "poster") -> str:
        """官方图片上传 POST /image/temp/upload（multipart）。

        飞牛会自行校验、转 webp、生成多尺寸缩略图；saveEditDetail 引用后
        自动把文件从 cache/img/temp 移到 img/ 正式目录并删除旧封面。
        返回 hash_path（形如 /7c/10/upload_poster_<md5>.webp）。

        签名与 JSON 请求不同：multipart 的 body hash 是「原始字节的 md5」。
        """
        import uuid
        with open(file_path, "rb") as f:
            data = f.read()
        if not data:
            raise RuntimeError("upload: 图片文件为空")
        boundary = uuid.uuid4().hex
        body = ("--%s\r\nContent-Disposition: form-data; name=\"image_type\""
                "\r\n\r\n%s\r\n" % (boundary, image_type)).encode()
        fname = "poster.jpg"
        body += ("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
                 "filename=\"%s\"\r\nContent-Type: application/octet-stream"
                 "\r\n\r\n" % (boundary, fname)).encode()
        body += data + b"\r\n"
        body += ("--%s--\r\n" % boundary).encode()
        path = API + "/image/temp/upload"
        nonce = str(random.randint(100000, 999999))
        ts = str(int(time.time() * 1000))
        bh = hashlib.md5(body).hexdigest()
        ax = "nonce=%s&timestamp=%s&sign=%s" % (
            nonce, ts, _md5("_".join([SALT, path, nonce, ts, bh, APIKEY])))
        req = urllib.request.Request(
            BASE + path, data=body, method="POST",
            headers={"User-Agent": "Mozilla/5.0",
                     "Content-Type": "multipart/form-data; boundary=" + boundary,
                     "authx": ax, "Authorization": self.token or ""})
        try:
            with opener.open(req, timeout=TIMEOUT) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:
            raise RuntimeError("upload: %r" % (e,)) from e
        if d.get("code") != 0:
            raise RuntimeError("upload: %s %s" % (d.get("code"), d.get("msg")))
        hp = str((d.get("data") or {}).get("hash_path") or "")
        if not hp.startswith("/"):
            raise RuntimeError("upload: 未返回 hash_path: %s" % str(d)[:120])
        return hp


    def scan(self, guid: str) -> None:
        r = _request("POST", API + "/mdb/scan/" + guid, self.token, body={})
        if r.get("code") != 0:
            raise RuntimeError("mdb/scan: %s %s" % (r.get("code"), r.get("msg")))
