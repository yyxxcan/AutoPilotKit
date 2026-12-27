# -*- coding: utf-8 -*-
"""PushPlus（推加加）微信推送渠道。

接口：POST https://www.pushplus.plus/send
  JSON: {"token": "...", "title": "...", "content": "...",
         "template": "txt", "topic": "...", "channel": "wechat"}
返回 {"code":200,"msg":"请求成功","data":"..."}，code == 200 视为成功。

按账号归属路由：token 配在 **Profile 级别**（每个 Profile 一套 token），
dispatcher 用 store.profile_for_account(account) 取到该账号的 Profile，
再取该 Profile 的 channels，所以不同账号各推各的 token / 接收人，
不会把别人账号的结果广播到同一个微信上。

约束：个人免费 token 每日有推送条数上限，且接收方需先关注「pushplus 推送加」
公众号才能收到；多账号 + 多事件容易触顶，必要时在事件的订阅里精简。
"""

from __future__ import annotations

from ..base import Channel, Field, SendResult, register
from . import _http

_API = "https://www.pushplus.plus/send"

_TEMPLATES = "txt / html / json / markdown，默认 txt"
_CHANNELS = "wechat=公众号，webhook，cp=企业微信，mail，sms"


@register
class PushPlusChannel(Channel):
    kind = "pushplus"
    ID_FIELDS = ("token",)
    name = "PushPlus 推加加 · 微信"
    vendor = "PushPlus"
    desc = "第三方转发到微信；按 Profile 绑各自 token"
    rate_per_min = 20
    min_interval = 1.0
    FIELDS = [
        Field("token", "Token", secret=True,
              hint="pushplus.plus → 一对一推送 → token"),
        Field("topic", "群组编码", required=False,
              hint="填了则发给该群组全员，留空只发 token 所有者"),
        Field("channel", "推送通道", required=False, default="wechat",
              hint=_CHANNELS),
        Field("template", "内容模板", required=False, default="txt",
              hint=_TEMPLATES),
    ]

    @staticmethod
    def _title(text):
        """标题取正文首个非空行，截断到 24 字（微信通知栏可读长度）。"""
        for line in str(text or "").splitlines():
            s = line.strip()
            if s:
                return s[:24]
        return "AutoPilotKit 通知"

    def send(self, text, cfg):
        cfg = cfg or {}
        token = str(cfg.get("token", "") or "").strip()
        if not token:
            return SendResult(False, 0, "未填写 Token")
        payload = {
            "token": token,
            "title": self._title(text),
            "content": str(text or ""),
            "template": str(cfg.get("template", "") or "txt").strip() or "txt",
        }
        topic = str(cfg.get("topic", "") or "").strip()
        if topic:
            payload["topic"] = topic
        channel = str(cfg.get("channel", "") or "").strip()
        if channel:
            payload["channel"] = channel
        status, body, obj = _http.request(_API, payload=payload)
        if not isinstance(obj, dict):
            return SendResult(False, status,
                              "PushPlus 返回非 JSON（HTTP {}）：{}".format(
                                  status, body[:120]))
        try:
            code = int(obj.get("code"))
        except (TypeError, ValueError):
            code = int(status or 0)
        if code == 200:
            return SendResult(True, 200, "ok")
        msg = str(obj.get("msg") or obj.get("data") or body[:100])
        # 业务码失败（999 token 无效等）不重试；只有明确限流的提示才重试
        retryable = "频" in msg or "稍后" in msg or "限制" in msg
        return SendResult(False, code or status or 0,
                          "PushPlus 失败：{}".format(msg), retryable=retryable)
