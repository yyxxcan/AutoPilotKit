# -*- coding: utf-8 -*-
"""通知消息体：一条待投递的通知。

一条 NotifyMessage 只承载「投给谁、发什么、怎么去重」三件事，不含任何网络逻辑，
渠道实现从它身上只取 text。
"""

from __future__ import annotations

import hashlib
import time

from . import events as _events


class NotifyMessage(object):
    """一条通知。

    字段：
      event      事件 key（notify.events.EVENTS 中的键）
      text       最终发送文案（已含分级前缀）
      account    账号标识（ltuid 或账号名，仅用于去重与日志）
      profile_id 命中投递的 Profile（"default" 表示默认配置）
      ts         生成时间戳（秒）
      urgent     是否加急（加急不受静音与去重窗口限制）
    """

    __slots__ = ("event", "text", "account", "profile_id", "ts", "urgent", "extra")

    def __init__(self, event, text, account="", profile_id="default", ts=None,
                 urgent=None, extra=None):
        self.event = str(event or "")
        self.text = str(text or "")
        self.account = str(account or "")
        self.profile_id = str(profile_id or "default")
        self.ts = float(ts if ts is not None else time.time())
        if urgent is None:
            urgent = _events.level_of(self.event) == _events.LEVEL_URGENT
        self.urgent = bool(urgent)
        self.extra = dict(extra or {})

    # -------------------------------------------------- 去重键
    def dedup_key(self):
        """同一 Profile × 同一事件 × 同一账号，在窗口内视为同一条。

        文案本身不参与：账号名可能因昵称改动而变化，但「这个账号这条事件」在
        几十秒内重复出现就是重复推送，应当合并。
        """
        raw = "{}|{}|{}".format(self.profile_id, self.event, self.account)
        return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]

    def log_line(self):
        return "[{}] {}".format(self.event, self.text)

    def __repr__(self):  # pragma: no cover
        return "<NotifyMessage {} {} {}>".format(
            self.event, self.account, self.text[:40])
