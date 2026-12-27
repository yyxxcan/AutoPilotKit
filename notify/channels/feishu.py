# -*- coding: utf-8 -*-
"""飞书 / Lark 自定义机器人渠道。

接口：POST https://open.feishu.cn/open-apis/bot/v2/hook/{TOKEN}
body：{"msg_type":"text","content":{"text":"..."}}
若机器人开启了「签名校验」，额外带 timestamp + sign：
  sign = base64(HmacSHA256(key = timestamp + "\\n" + secret, msg = ""))
注意飞书与钉钉的加签口径不同：飞书是「密钥作 key、空串作消息」，
钉钉是「密钥既作 key 又拼进消息」，不要互相抄。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from urllib.parse import parse_qs, urlsplit

from ..base import Channel, Field, SendResult, register
from . import _http

_API = "https://open.feishu.cn/open-apis/bot/v2/hook"

_DEFAULT_DOMAIN = "open.feishu.cn"


def _clean(raw):
    """去掉首尾空白，以及从文档里连尖括号/引号一起复制过来的包裹字符。"""
    return str(raw or "").strip().strip("<>\"'“”‘’").strip()


def extract_token(raw):
    """用户常把整条 Webhook 地址粘进来，这里只取地址最后一段 token。

    兼容：整条 URL、带 ?query / #hash、末尾带斜杠、带尖括号或引号、
    只粘了 `hook/xxx` 片段、以及本来就是纯 token 的情况。
    """
    s = _clean(raw)
    if not s:
        return ""
    if s.lower().startswith("http"):
        parts = urlsplit(s)
        segs = [x for x in parts.path.split("/") if x]
        s = segs[-1] if segs else (parse_qs(parts.query).get("token") or [""])[0]
    elif "/" in s or "\\" in s:
        segs = [x for x in s.replace("\\", "/").split("/") if x]
        s = segs[-1] if segs else s
    return s.split("?")[0].split("#")[0].strip()


def extract_domain(raw, current=""):
    """从整条地址里识别域名：用户填了默认/空域名时，跟着地址走（区分 Lark）。"""
    s = _clean(raw)
    if not s.lower().startswith("http"):
        return ""
    host = (urlsplit(s).hostname or "").strip()
    cur = str(current or "").strip().strip("/")
    if "//" in cur:
        cur = (urlsplit(cur).hostname or "").strip()
    if host and cur in ("", _DEFAULT_DOMAIN) and host != _DEFAULT_DOMAIN:
        return host
    return ""


def sign_params(secret, ts=None):
    ts = str(int(ts if ts is not None else time.time()))
    string_to_sign = "{}\n{}".format(ts, secret)
    digest = hmac.new(string_to_sign.encode("utf-8"), b"", hashlib.sha256).digest()
    return ts, base64.b64encode(digest).decode("utf-8")


@register
class FeishuChannel(Channel):
    kind = "feishu"
    ID_FIELDS = ("token",)
    name = "飞书 · 自定义机器人"
    vendor = "飞书"
    desc = "发到飞书群；开了签名校验就填密钥"
    rate_per_min = 20
    FIELDS = [
        Field("token", "Webhook 地址 / Token", secret=True,
              hint="整条 Webhook 地址直接粘进来即可，会自动取最后一段"),
        Field("secret", "签名校验密钥", secret=True, required=False,
              hint="开启「签名校验」时才有，可留空"),
        Field("domain", "域名", required=False, default="open.feishu.cn",
              hint="飞书填 open.feishu.cn，Lark 填 open.larksuite.com"),
    ]

    def normalize(self, cfg):
        out = dict(cfg or {})
        raw = out.get("token")
        out["token"] = extract_token(raw)
        dom = extract_domain(raw, out.get("domain"))
        if dom:
            out["domain"] = dom
        return out

    def send(self, text, cfg):
        cfg = self.normalize(cfg)
        token = str(cfg.get("token", "") or "").strip()
        if not token:
            return SendResult(False, 0, "未填写 Webhook Token")
        domain = str(cfg.get("domain", "") or "").strip().strip("/")
        if "//" in domain:
            domain = (urlsplit(domain).hostname or "").strip()
        domain = domain or _DEFAULT_DOMAIN
        url = "https://{}/open-apis/bot/v2/hook/{}".format(domain, _http.quote(token))
        payload = {"msg_type": "text", "content": {"text": text}}
        secret = str(cfg.get("secret", "") or "").strip()
        if secret:
            ts, sign = sign_params(secret)
            payload["timestamp"] = ts
            payload["sign"] = sign
        status, body, obj = _http.request(url, payload=payload)
        if not isinstance(obj, dict):
            return SendResult(False, status,
                              "飞书返回非 JSON（HTTP {}）：{}".format(status, body[:120]))
        code = obj.get("code", obj.get("StatusCode", 0))
        try:
            code = int(code or 0)
        except (TypeError, ValueError):
            code = 0
        if code == 0:
            return SendResult(True, status, "ok")
        msg = str(obj.get("msg") or obj.get("StatusMessage") or body[:100])
        hint = ""
        if "sign" in msg.lower():
            hint = "（签名校验失败，检查密钥与系统时间）"
        return SendResult(False, code or status,
                          "飞书错误 {}：{}{}".format(code, msg, hint))
