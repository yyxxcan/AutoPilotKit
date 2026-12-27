# -*- coding: utf-8 -*-
"""企业微信渠道：自建应用（精准发个人）+ 群机器人（发群）。

自建应用是主通道：能按 UserID 直接发到某个人，适合「只发我自己」。
群机器人是备选：一个 key 发一个群，配置成本最低。
"""

from __future__ import annotations

import threading
import time

from ..base import Channel, Field, SendResult, register
from . import _http

_API = "https://qyapi.weixin.qq.com"


# ---------------------------------------------------------------- token 缓存
class _TokenCache(object):
    """corpid+secret → (token, expire_at)。进程内共享，多 Profile 不重复取 token。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._d = {}

    def get(self, corpid, secret):
        key = (corpid, secret)
        now = time.time()
        with self._lock:
            hit = self._d.get(key)
            if hit and hit[1] > now + 60:
                return hit[0], ""
        url = "{}/cgi-bin/gettoken?corpid={}&corpsecret={}".format(
            _API, _http.quote(corpid), _http.quote(secret))
        status, text, obj = _http.request(url, method="GET")
        if not isinstance(obj, dict):
            return "", "取 token 失败（HTTP {}）：{}".format(status, text[:160])
        if int(obj.get("errcode") or 0) != 0:
            return "", "取 token 失败：{} (errcode={})".format(
                obj.get("errmsg") or "未知错误", obj.get("errcode"))
        token = str(obj.get("access_token") or "")
        if not token:
            return "", "取 token 返回空 access_token"
        try:
            ttl = int(obj.get("expires_in") or 7200)
        except (TypeError, ValueError):
            ttl = 7200
        with self._lock:
            # 提前 300 秒过期，避免边界上正好失效
            self._d[key] = (token, now + max(60, ttl - 300))
        return token, ""

    def drop(self, corpid, secret):
        with self._lock:
            self._d.pop((corpid, secret), None)


_TOKENS = _TokenCache()


def _send_text(token, payload):
    url = "{}/cgi-bin/message/send?access_token={}".format(_API, _http.quote(token))
    status, text, obj = _http.request(url, payload=payload)
    if not isinstance(obj, dict):
        return SendResult(False, status, "企业微信返回非 JSON（HTTP {}）：{}".format(
            status, text[:120]))
    code = int(obj.get("errcode") or 0)
    if code == 0:
        return SendResult(True, status, "ok")
    msg = str(obj.get("errmsg") or "")
    return SendResult(False, code or status,
                      "企业微信错误 {}：{}".format(code, msg or text[:120]))


@register
class WeComAppChannel(Channel):
    kind = "wecom_app"
    ID_FIELDS = ("corpid", "agentid")
    name = "企业微信 · 自建应用"
    vendor = "企业微信"
    desc = "按 UserID 精准发给指定成员，可「只发我自己」"
    rate_per_min = 20
    FIELDS = [
        Field("corpid", "企业 ID（corpid）", hint="我的企业 → 企业信息"),
        Field("agentid", "应用 AgentId", hint="自建应用详情页"),
        Field("secret", "应用 Secret", secret=True, hint="自建应用详情页，仅显示一次"),
        Field("touser", "接收人 UserID", hint="多个用 | 分隔；填 @all 发全员"),
    ]

    def validate(self, cfg):
        ok, msg = super().validate(cfg)
        if not ok:
            return ok, msg
        agentid = str(cfg.get("agentid", "") or "").strip()
        if not agentid.isdigit():
            return False, "AgentId 应为数字"
        return True, ""

    def _payload(self, text, cfg):
        return {
            "touser": str(cfg.get("touser", "") or "").strip(),
            "msgtype": "text",
            "agentid": int(str(cfg.get("agentid", "0") or "0").strip() or 0),
            "text": {"content": text},
            "safe": 0,
        }

    def send(self, text, cfg):
        cfg = cfg or {}
        corpid = str(cfg.get("corpid", "") or "").strip()
        secret = str(cfg.get("secret", "") or "").strip()
        token, err = _TOKENS.get(corpid, secret)
        if not token:
            return SendResult(False, 0, err or "取 token 失败")
        res = _send_text(token, self._payload(text, cfg))
        # 42001 token 过期 / 40014 非法 token / 40001 secret 错：丢缓存重取一次
        if not res.ok and res.code in (42001, 40014, 40001):
            _TOKENS.drop(corpid, secret)
            token, err = _TOKENS.get(corpid, secret)
            if not token:
                return SendResult(False, 0, err or "token 失效后重取失败")
            res = _send_text(token, self._payload(text, cfg))
        return res


def _parse_bot_key(raw):
    """从用户粘贴内容里取出纯 Webhook Key。

    兼容三种粘法：
      1) 整条 webhook 地址 https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
      2) 只粘查询串 key=xxx
      3) 只粘 key 本身
    整条地址直接当 key 拼接会导致 93000 invalid webhook url。
    """
    s = str(raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    if "key=" in s:
        s = s.split("key=", 1)[1]
        # 地址里 key 之后可能还有 &a=1 之类参数
        s = s.split("&", 1)[0]
        s = s.split("#", 1)[0]
    elif "?" in s:
        s = s.split("?", 1)[1]
    return s.strip().strip("/").strip()


@register
class WeComBotChannel(Channel):
    kind = "wecom_bot"
    ID_FIELDS = ("key",)
    name = "企业微信 · 群机器人"
    vendor = "企业微信"
    desc = "发到群聊，只需一个 Webhook Key"
    rate_per_min = 20
    FIELDS = [
        Field("key", "Webhook Key", secret=True,
              hint="群设置 → 群机器人 → 添加后复制的 key= 后面那串"),
    ]

    def normalize(self, cfg):
        cfg = dict(cfg or {})
        if cfg.get("key"):
            cfg["key"] = _parse_bot_key(cfg.get("key"))
        return cfg

    def send(self, text, cfg):
        key = _parse_bot_key((cfg or {}).get("key", ""))
        if not key:
            return SendResult(False, 0, "未填写 Webhook Key")
        url = "{}/cgi-bin/webhook/send?key={}".format(_API, _http.quote(key))
        status, body, obj = _http.request(
            url, payload={"msgtype": "text", "text": {"content": text}})
        if not isinstance(obj, dict):
            return SendResult(False, status,
                              "企业微信返回非 JSON（HTTP {}）：{}".format(status, body[:120]))
        code = int(obj.get("errcode") or 0)
        if code == 0:
            return SendResult(True, status, "ok")
        return SendResult(False, code or status,
                          "企业微信错误 {}：{}".format(code, obj.get("errmsg") or ""))
