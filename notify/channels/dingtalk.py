# -*- coding: utf-8 -*-
"""钉钉群机器人渠道。

安全设置只支持「加签」一种：用户在钉钉后台勾选加签并复制密钥，
本渠道按钉钉文档拼 sign = urlencode(base64(HmacSHA256(timestamp+"\\n"+secret, secret)))。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time

from ..base import Channel, Field, SendResult, register
from . import _http

_API = "https://oapi.dingtalk.com/robot/send"


_TOKEN_RE = re.compile(r"access_token=([A-Za-z0-9\-_]+)")
_SEC_RE = re.compile(r"SEC[0-9A-Za-z]+")


def extract_token(raw):
    """用户常把整条 webhook 地址粘进来，这里只取 access_token 的值。"""
    s = str(raw or "").strip()
    if not s or not s.lower().startswith("http"):
        return s
    m = _TOKEN_RE.search(s)
    return m.group(1) if m else s


def sign_params(secret, ts=None):
    """返回 (timestamp, sign) 字符串对。"""
    ts = str(int((ts if ts is not None else time.time()) * 1000))
    string_to_sign = "{}\n{}".format(ts, secret)
    digest = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"),
                      hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("utf-8")
    return ts, _http.quote(sign)


@register
class DingTalkChannel(Channel):
    kind = "dingtalk"
    ID_FIELDS = ("access_token",)
    name = "钉钉 · 群机器人"
    vendor = "钉钉"
    desc = "发到钉钉群；安全设置请选「加签」"
    rate_per_min = 20
    FIELDS = [
        Field("access_token", "Webhook access_token", secret=True,
              hint="机器人 Webhook 地址里 access_token= 后面那串"),
        Field("secret", "加签密钥（SEC 开头）", secret=True, required=False,
              hint="安全设置选「加签」时生成，不填则只按关键词放行"),
        Field("at_mobiles", "额外 @ 手机号", required=False,
              hint="多个用逗号分隔，可留空"),
    ]

    def normalize(self, cfg):
        out = dict(cfg or {})
        out["access_token"] = extract_token(out.get("access_token"))
        sec = str(out.get("secret") or "").strip()
        if sec:
            m = _SEC_RE.search(sec)
            out["secret"] = m.group(0) if m else sec
        return out

    def send(self, text, cfg):
        cfg = self.normalize(cfg)
        token = str(cfg.get("access_token", "") or "").strip()
        if not token:
            return SendResult(False, 0, "未填写 access_token")
        url = "{}?access_token={}".format(_API, _http.quote(token))
        secret = str(cfg.get("secret", "") or "").strip()
        if secret:
            ts, sign = sign_params(secret)
            url += "&timestamp={}&sign={}".format(ts, sign)
        mobiles = [m.strip() for m in str(cfg.get("at_mobiles", "") or "").split(",")
                   if m.strip()]
        payload = {
            "msgtype": "text",
            "text": {"content": text},
            "at": {"atMobiles": mobiles, "isAtAll": False},
        }
        status, body, obj = _http.request(url, payload=payload)
        if not isinstance(obj, dict):
            return SendResult(False, status,
                              "钉钉返回非 JSON（HTTP {}）：{}".format(status, body[:120]))
        code = int(obj.get("errcode") or 0)
        if code == 0:
            return SendResult(True, status, "ok")
        err = str(obj.get("errmsg") or "")
        hint = ""
        if "sign" in err.lower():
            hint = "（加签密钥或时间戳不匹配，检查 SEC 密钥）"
        elif "keywords" in err.lower():
            hint = "（安全设置选关键词时，消息需含该关键词）"
        return SendResult(False, code or status,
                          "钉钉错误 {}：{}{}".format(code, err or body[:100], hint))
