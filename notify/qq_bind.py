# -*- coding: utf-8 -*-
"""QQ 机器人绑定：照 BetterGI 的做法，用 WebSocket 网关把 openid 抓下来。

QQ 开放平台不给「查自己的 openid」接口，只能等事件里带出来。流程：
  token → GET /gateway 拿 wss 地址 → 连上收 op10 Hello → 发 op2 Identify
  → 收 READY → 等这两类事件：
      C2C_MESSAGE_CREATE       → d.author.user_openid  （私聊，用户给机器人发一句话）
      GROUP_AT_MESSAGE_CREATE  → d.group_openid        （群聊，把机器人拉群里 @ 它一次）
  谁先来就绑谁，绑完自己关连接。

只有通知页用得到本模块，所以 PySide6 依赖写在这里，不进 notify/channels，
后台进程（gmt_backend）不会因为导入它而拖上 Qt。
"""

from __future__ import annotations

import json
import threading

from PySide6.QtCore import QObject, QTimer, QUrl, Signal
from PySide6.QtWebSockets import QWebSocket

from .channels import _http

_API = "https://api.sgroup.qq.com"
# 只订这两个：C2C 消息(1<<25) + 群 @ 机器人(1<<30)
_INTENTS = (1 << 25) | (1 << 30)


class QqBinder(QObject):
    """一次绑定会话。status 报进度，bound 给结果，failed 给原因。"""

    status = Signal(str)
    bound = Signal(str, str)      # scope("c2c"/"group"), openid
    failed = Signal(str)

    _sig_open = Signal(str)
    _sig_fail = Signal(str)

    def __init__(self, parent=None, timeout=120):
        super().__init__(parent)
        self._ws = None
        self._token = ""
        self._seq = None
        self._alive = False
        self._timeout = int(timeout)
        self._sig_open.connect(self._open)
        self._sig_fail.connect(self._fail)
        self._hb = QTimer(self)
        self._hb.timeout.connect(self._heartbeat)
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._on_timeout)

    # ------------------------------------------------------------ 对外
    def start(self, appid, secret):
        if self._alive:
            return
        self._alive = True
        self.status.emit("正在取 AccessToken…")
        threading.Thread(target=self._bootstrap, args=(str(appid or ""), str(secret or "")),
                         daemon=True).start()

    def stop(self):
        """收尾。可在信号槽里安全调用——绝不就地析构套接字。

        踩过的坑：原来这里 close() 后直接把 _ws 置 None，Python 一旦回收它，
        而 Qt 的 socket 事件还挂在事件循环上，后续派发就会访问已删除对象，
        表现是收到机器人消息那一刻整个进程 0xc0000005 闪退（Qt6Core.dll）。
        """
        self._alive = False
        for t in (self._hb, self._deadline):
            try:
                t.stop()
            except (RuntimeError, AttributeError):
                pass
        ws, self._ws = self._ws, None
        if ws is None:
            return
        # 先全部断开：abort() 会同步触发 disconnected/errorOccurred，
        # 若仍连着槽，收尾过程会重入 _fail，把「绑定成功」盖成「连接已断开」
        for sig, slot in ((ws.connected, self._on_connected),
                          (ws.textMessageReceived, self._on_text),
                          (ws.disconnected, self._on_closed),
                          (ws.errorOccurred, self._on_error)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        try:
            ws.abort()
        except RuntimeError:
            pass
        try:
            ws.deleteLater()
        except RuntimeError:
            pass

    def is_alive(self):
        return self._alive

    # ------------------------------------------------------------ 前置
    def _bootstrap(self, appid, secret):
        """子线程：换 token、取网关地址，再回主线程开 WebSocket。"""
        from .channels.qqbot import _TOKENS
        try:
            token, err = _TOKENS.get(appid, secret)
            if not token:
                self._sig_fail.emit(err or "取 AccessToken 失败")
                return
            status, text, obj = _http.request(
                _API + "/gateway", method="GET",
                headers={"Authorization": "QQBot {}".format(token)})
            url = str((obj or {}).get("url") or "") if isinstance(obj, dict) else ""
            if not url:
                self._sig_fail.emit("取网关地址失败（HTTP {}）：{}".format(status, text[:120]))
                return
            self._token = token
            self._sig_open.emit(url)
        except Exception as e:  # 网络/解析异常都折成人话
            self._sig_fail.emit("{}: {}".format(type(e).__name__, e))

    # ------------------------------------------------------------ 连接
    def _open(self, url):
        if not self._alive:
            return
        self.status.emit("已取到网关，正在连接…")
        # parent 必须挂在 binder 上：无父对象的 QWebSocket 在 Python 侧一丢引用
        # 就会被立即析构，而 Qt 内部还在派发 socket 事件（闪退根因之一）
        ws = QWebSocket(parent=self)
        ws.connected.connect(self._on_connected)
        ws.textMessageReceived.connect(self._on_text)
        ws.disconnected.connect(self._on_closed)
        ws.errorOccurred.connect(self._on_error)
        self._ws = ws
        ws.open(QUrl(url))
        self._deadline.start(self._timeout * 1000)

    def _on_connected(self):
        self.status.emit("网关已连上，等待握手…")

    def _on_closed(self):
        if self._alive:
            self._fail("网关连接已断开，重试一次")

    def _on_error(self, _err):
        if self._alive and self._seq is None:
            self._fail("连不上 QQ 网关：{}".format(
                self._ws.errorString() if self._ws is not None else "未知错误"))

    def _on_timeout(self):
        if self._alive:
            self._fail("等超时了。私聊：先在 QQ 里给机器人发一条消息；"
                       "群聊：把机器人拉进群并 @ 它一次")

    # ------------------------------------------------------------ 协议
    def _send(self, payload):
        if self._ws is None:
            return
        try:
            self._ws.sendTextMessage(json.dumps(payload, ensure_ascii=False))
        except Exception:
            pass

    def _on_text(self, raw):
        try:
            pkg = json.loads(raw)
        except Exception:
            return
        op = pkg.get("op")
        if pkg.get("s") is not None:
            self._seq = pkg.get("s")
        if op == 10:                                     # Hello
            d = pkg.get("d") or {}
            try:
                hb = int(d.get("heartbeat_interval") or 30000)
            except (TypeError, ValueError):
                hb = 30000
            self._hb.start(max(5000, hb))
            self._identify()
            return
        if op == 9:                                      # 鉴权失败
            self._fail("QQ 鉴权失败（op=9）：检查 AppID/AppSecret，"
                       "并在开放平台开通「群聊@机器人」/「私聊」事件权限")
            return
        if op == 7:                                      # 要求重连
            self.stop()
            self._fail("QQ 网关要求重连，点一次「一键绑定」重来")
            return
        if op != 0:
            return
        event = str(pkg.get("t") or "")
        d = pkg.get("d") or {}
        if event == "READY":
            self.status.emit("已连上。现在去 QQ 里发消息：私聊直接发一句；"
                             "群聊把机器人拉进群后 @ 它")
            return
        if event == "C2C_MESSAGE_CREATE":
            uid = str(((d.get("author") or {}).get("user_openid")) or "")
            if uid:
                self._done("c2c", uid)
            return
        if event in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            gid = str(d.get("group_openid") or "")
            if gid:
                self._done("group", gid)

    def _identify(self):
        self._send({"op": 2, "d": {
            "token": "QQBot {}".format(self._token),
            "intents": _INTENTS,
            "shard": [0, 1],
            "properties": {"$os": "Windows", "$browser": "AutoPilotKit",
                           "$device": "desktop"},
        }})

    def _heartbeat(self):
        self._send({"op": 1, "d": self._seq})

    # ------------------------------------------------------------ 收尾
    def _done(self, scope, target):
        self.stop()
        self.bound.emit(scope, target)

    def _fail(self, why):
        self.stop()
        self.failed.emit(str(why or "绑定失败"))
