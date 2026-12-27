# -*- coding: utf-8 -*-
"""Qmsg 酱 3.0（QQ 消息中转）渠道。

接口：POST https://qmsg.zendee.cn/v3/send/{KEY}
  私聊：带 qq
  群聊：带 group（需先在 Qmsg 后台把机器人拉进群并绑定）
返回 {"success":true,...} / {"success":false,"reason":"..."}

约束：官方限流为同一 Key 每 5 秒 1 条、每日 500 条（超过会被丢弃或报错），
所以本渠道 min_interval=5.0、rate_per_min=12 交给 dispatcher 排队节流，
不在 send 里 sleep。
第三方服务、稳定性不受控，**不作为默认通道**。
"""

from __future__ import annotations

from ..base import Channel, Field, SendResult, register
from . import _http

_API = "https://qmsg.zendee.cn/v3/send"


@register
class QmsgChannel(Channel):
    kind = "qmsg"
    ID_FIELDS = ("key",)
    name = "Qmsg 酱 3.0 · QQ"
    vendor = "QQ"
    desc = "第三方中转发 QQ 消息；不推荐当唯一通道"
    rate_per_min = 12
    min_interval = 5.0
    FIELDS = [
        Field("key", "推送 Key", secret=True, hint="Qmsg 后台 → 推送管理"),
        Field("target", "发送对象", hint="填 QQ 号发私聊，或填群号发群聊"),
        Field("mode", "对象类型", required=False, default="qq",
              hint="qq=私聊，group=群聊，默认私聊"),
    ]

    def send(self, text, cfg):
        cfg = cfg or {}
        key = str(cfg.get("key", "") or "").strip()
        target = str(cfg.get("target", "") or "").strip()
        if not key:
            return SendResult(False, 0, "未填写推送 Key")
        if not target:
            return SendResult(False, 0, "未填写发送对象")
        mode = str(cfg.get("mode", "") or "qq").strip().lower()
        field = "group" if mode in ("group", "群", "群聊") else "qq"
        if not target.isdigit():
            return SendResult(False, 0, "{} 应为纯数字".format(
                "群号" if field == "group" else "QQ 号"))
        url = "{}/{}".format(_API, _http.quote(key))
        status, body, obj = _http.request(
            url, payload={field: target, "msg": text}, form=True)
        if not isinstance(obj, dict):
            return SendResult(False, status,
                              "Qmsg 返回非 JSON（HTTP {}）：{}".format(status, body[:120]))
        if obj.get("success") is True or int(obj.get("code") or 0) == 0:
            return SendResult(True, status, "ok")
        reason = str(obj.get("reason") or obj.get("msg") or body[:100])
        retryable = "频繁" in reason or "稍后" in reason or "限制" in reason
        return SendResult(False, int(obj.get("code") or status or 0),
                          "Qmsg 失败：{}".format(reason), retryable=retryable)
