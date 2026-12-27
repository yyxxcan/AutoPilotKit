# -*- coding: utf-8 -*-
"""QQ 机器人渠道：腾讯 QQ 开放平台的官方机器人接口（AppID + AppSecret）。

照 BetterGI 的「绑定 QQ」通知抄的链路，两步：
  1) POST https://bots.qq.com/app/getAppAccessToken 换 access_token；
  2) 带 Authorization: QQBot <token> 往目标发消息：
       私聊  POST /v2/users/{openid}/messages
       群聊  POST /v2/groups/{group_openid}/messages
     请求体 {"content": 文本, "msg_type": 0, "msg_seq": 递增序号}。
绑定（拿 openid / group_openid）走 WebSocket 网关，见 notify/qq_bind.py。

QQ 侧两个坑，报错如实转述不吞：
  * 主动消息有额度，超额报 22009；
  * 正文含未备案域名链接会被拦，报 40054。
"""

from __future__ import annotations

import itertools
import threading
import time

from ..base import Channel, Field, SendResult, register
from . import _http

_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
_API = "https://api.sgroup.qq.com"

# 正文上限：QQ 文本消息约 2000 字，留点余量给末尾提示
_MAX_LEN = 1500

# 错误码 → 人话
_CODE_HINT = {
    22009: "主动消息额度已用完（QQ 限制，等额度重置）",
    40054: "内容含未备案域名或被安全策略拦截，去掉链接再试",
    40034: "OpenID 无效，重新绑定一次",
    11241: "AccessToken 无效",
    11242: "AccessToken 已过期",
    304003: "AppID/AppSecret 不匹配，检查开放平台应用设置",
    304004: "机器人没开通该场景（私聊/群聊），开放平台里申请",
}

# 发了相同内容会被 QQ 判重，msg_seq 自增
_SEQ = itertools.count(1)


def _norm_scope(v):
    s = str(v or "").strip().lower()
    if s in ("group", "群", "群聊", "群聊消息"):
        return "group"
    return "c2c"


class _TokenCache(object):
    """appid+secret → (token, expire_at)。进程内共享，多 Profile 不重复取 token。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._d = {}

    def get(self, appid, secret):
        key = (appid, secret)
        now = time.time()
        with self._lock:
            hit = self._d.get(key)
            if hit and hit[1] > now + 60:
                return hit[0], ""
        payload = {"appId": appid, "clientSecret": secret}
        status, text, obj = _http.request(_TOKEN_URL, payload=payload)
        if not isinstance(obj, dict):
            return "", "取 AccessToken 失败（HTTP {}）：{}".format(status, text[:160])
        token = str(obj.get("access_token") or "")
        if not token:
            return "", "取 AccessToken 失败：{} (HTTP {})".format(
                str(obj.get("message") or text[:120]), status)
        try:
            ttl = int(obj.get("expires_in") or 7200)
        except (TypeError, ValueError):
            ttl = 7200
        with self._lock:
            # 提前 300 秒过期，避免边界上正好失效
            self._d[key] = (token, now + max(60, ttl - 300))
        return token, ""

    def drop(self, appid, secret):
        with self._lock:
            self._d.pop((appid, secret), None)


_TOKENS = _TokenCache()


def _say(code, message="", body=""):
    try:
        n = int(code or 0)
    except (TypeError, ValueError):
        n = 0
    hint = _CODE_HINT.get(n) or ""
    msg = str(message or "").strip() or body[:120]
    if hint and msg:
        return "QQ 机器人错误 {}：{}（{}）".format(n, msg, hint)
    if hint:
        return "QQ 机器人错误 {}：{}".format(n, hint)
    return "QQ 机器人错误 {}：{}".format(n, msg or "未知错误")


def _post_message(token, scope, target, text):
    if scope == "group":
        url = "{}/v2/groups/{}/messages".format(_API, _http.quote(target))
    else:
        url = "{}/v2/users/{}/messages".format(_API, _http.quote(target))
    body_text = str(text or "").strip()
    if len(body_text) > _MAX_LEN:
        body_text = body_text[:_MAX_LEN] + "…"
    payload = {"content": body_text, "msg_type": 0, "msg_seq": next(_SEQ)}
    headers = {"Authorization": "QQBot {}".format(token)}
    status, text_out, obj = _http.request(url, payload=payload, headers=headers)
    if isinstance(obj, dict):
        code = obj.get("code")
        if code in (None, 0, "0"):
            if status == 200:
                return SendResult(True, status, "ok")
            return SendResult(False, status, _say(status, body=text_out))
        return SendResult(False, code, _say(code, obj.get("message"), text_out))
    if status == 200:
        return SendResult(True, status, "ok")
    return SendResult(False, status,
                      "QQ 机器人返回非 JSON（HTTP {}）：{}".format(status, text_out[:120]))


@register
class QqBotChannel(Channel):
    kind = "qqbot"
    ID_FIELDS = ("appid",)
    name = "QQ 机器人 · 官方"
    vendor = "QQ"
    desc = "腾讯官方 QQ 机器人；私聊/群聊都能发，主动推送有条数额度"
    rate_per_min = 20
    FIELDS = [
        Field("appid", "AppID", hint="QQ 开放平台 → 应用 → 机器人 → AppID"),
        Field("secret", "AppSecret", secret=True,
              hint="同上页面；只显示一次，丢了要重置"),
        Field("scope", "发给谁（c2c/group）", required=False, default="c2c",
              hint="c2c=私聊，group=群聊；点下面「一键绑定」会自动改好"),
        Field("openid", "用户 OpenID", required=False,
              hint="私聊对象；点「一键绑定」后本人给机器人发一句话即可拿到"),
        Field("group", "群 OpenID", required=False,
              hint="群聊对象；把机器人拉进群并 @ 它一次即可拿到"),
    ]

    def normalize(self, cfg):
        out = dict(cfg or {})
        out["scope"] = _norm_scope(out.get("scope"))
        for k in ("appid", "secret", "openid", "group"):
            out[k] = str(out.get(k, "") or "").strip()
        return out

    def validate(self, cfg):
        # 保存草稿只要求 AppID/AppSecret：openid 需要先拿凭证连上网关才能反查，
        # 若在此拦下，用户填完凭证一点保存就白填，重开弹窗仍是空的
        return super().validate(cfg)

    def validate_ready(self, cfg):
        ok, msg = super().validate(cfg)
        if not ok:
            return ok, msg
        c = self.normalize(cfg)
        if c["scope"] == "group" and not c["group"]:
            return False, "群聊要填「群 OpenID」，或用「一键绑定」把机器人拉进群后 @ 它"
        if c["scope"] != "group" and not c["openid"]:
            return False, "私聊要填「用户 OpenID」，或用「一键绑定」给机器人发一句话"
        return True, ""

    def send(self, text, cfg):
        c = self.normalize(cfg)
        scope = c["scope"]
        target = c["group"] if scope == "group" else c["openid"]
        if not target:
            return SendResult(False, 0, "未绑定{}".format(
                "群 OpenID" if scope == "group" else "用户 OpenID"))
        token, err = _TOKENS.get(c["appid"], c["secret"])
        if not token:
            return SendResult(False, 0, err or "取 AccessToken 失败")
        res = _post_message(token, scope, target, text)
        # token 过期/非法：丢缓存重取一次
        if not res.ok and res.code in (401, 11241, 11242):
            _TOKENS.drop(c["appid"], c["secret"])
            token, err = _TOKENS.get(c["appid"], c["secret"])
            if not token:
                return SendResult(False, 0, err or "AccessToken 失效后重取失败")
            res = _post_message(token, scope, target, text)
        return res
