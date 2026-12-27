# -*- coding: utf-8 -*-
"""AutoPilotKit 通知模块对外唯一入口。

业务代码只认两个函数：

    from notify import emit
    emit("checkin.ok", account="夜雨l星辰", account_key="123456789",
         result="签到成功")

    from notify import emit_test
    emit_test()                       # 通知页「测试」按钮

设计约束（很重要，改代码前先读）：
  * **绝不阻塞调用方**：emit 只做「拼文案 + 入队」就返回，网络全在后台单线程；
    签到 / 一条龙都在工作线程或 UI 回调里 emit，这里卡一秒都要出事；
  * **绝不抛异常**：emit 内部全 try 包住，通知坏了不能影响签到和游戏自动化；
  * **没配置就等于没开**：未配置渠道时 emit 直接返回 False，不报错、不提示。

账号口径：account 是**展示名**（进文案），account_key 是**绑定键**（查 Profile）。
签到场景展示名是昵称、绑定键是 ltuid；两者相同就只传 account 即可。
"""

from __future__ import annotations

import time

from . import base as _base
from . import events as _events
from . import store as _store
from .dispatcher import get_dispatcher
from .message import NotifyMessage

__all__ = ["emit", "emit_test", "get_dispatcher", "events", "store", "base",
           "NotifyMessage", "SUMMARY", "set_task_context", "clear_task_context",
           "current_task"]


# 当前正在执行的自动化任务（任务绑定卡的 key，形如 "ck:<id>" / "sched:<id>"）
# 引擎一次只跑一个任务（_enqueue_launch 串行排队），故用模块级变量即可跨线程可见；
# TTL 兜底防止任务异常结束没清上下文时污染后续推送。
_TASK_CTX = {"key": "", "label": "", "ts": 0.0}
_TASK_CTX_TTL = 6 * 3600


def set_task_context(key, label=""):
    """任务开始执行时登记任务 key（顺带记可读任务名），供 emit 缺省 task 时使用。"""
    import time as _time
    _TASK_CTX["key"] = str(key or "").strip()
    _TASK_CTX["label"] = str(label or "").strip()
    _TASK_CTX["ts"] = _time.time()


def clear_task_context():
    _TASK_CTX["key"] = ""
    _TASK_CTX["label"] = ""
    _TASK_CTX["ts"] = 0.0


def current_task_label():
    """当前任务的可读名字（"米游社签到" / "定时任务 20:30"）；没有上下文时返回空。"""
    import time as _time
    if not str(_TASK_CTX.get("key") or ""):
        return ""
    if _time.time() - float(_TASK_CTX.get("ts") or 0.0) > _TASK_CTX_TTL:
        return ""
    return str(_TASK_CTX.get("label") or "").strip()


def current_task():
    import time as _time
    key = str(_TASK_CTX.get("key") or "")
    if not key:
        return ""
    if _time.time() - float(_TASK_CTX.get("ts") or 0.0) > _TASK_CTX_TTL:
        return ""
    return key


def emit(event, account="", result="", detail="", account_key=None,
         text=None, urgent=None, task=None):
    """发一条通知。返回 True 表示已入队，False 表示没发（未配置/被关掉/异常）。

    参数：
      event        事件 key，见 notify.events.EVENTS
      account      账号展示名（进文案）
      result       结果短语（"成功" / "已签到" / "完成 3/5"）
      detail       补充说明（失败原因、任务名等），会截断到 120 字
      account_key  账号绑定键（ltuid / 账号名），缺省同 account
      text         直接给完整文案时传它，跳过模板
      urgent       是否加急；缺省按事件分级自动判定（checkin.verify 为加急）
      task         所属任务名；缺省按事件所属域（签到 / 任务 / 桌面分身 …）
    """
    try:
        key = str(event or "").strip()
        if not key:
            return False
        # 未定义的事件直接拒发：事件表里删掉的事件（如桌面分身启动/关闭）
        # 即便还有老代码在 emit，也不会再生成一条通知
        if _events.get_event(key) is None:
            return False
        body = text if text else _events.format_message(
            key, account=account, result=result, detail=detail)
        if not str(body or "").strip():
            return False
        bind_key = account_key if account_key is not None else account
        name = str(task or "").strip() or current_task() \
            or _store.task_of_event(key)
        # 可读任务名单独放一个字段：task 那个 key 还担着「按任务绑定渠道」的路由用途，
        # 不能换成中文名，否则绑定关系会失配
        label = current_task_label()
        msg = NotifyMessage(key, body, account=str(bind_key or ""),
                            urgent=urgent,
                            extra={"display": str(account or ""), "task": name,
                                   "task_label": label})
        # 展示名替换进文案：模板里用的是 account 参数，这里不必再动
        return get_dispatcher().post(msg)
    except Exception:
        return False


def emit_test(profile_id=None, channel_kind=None, cfg=None):
    """测试通知。

    - 页面「测试渠道」：传 channel_kind + cfg，同步发一条，返回 SendResult；
    - 页面「测试配置」：传 profile_id，按该 Profile 走完整链路（异步）。
    """
    disp = get_dispatcher()
    if channel_kind:
        _ch = _base.get_channel(channel_kind)
        _cname = getattr(_ch, "name", "") or str(channel_kind)
        return disp.send_now(channel_kind, cfg or {},
                             "[测试] {} 连通正常".format(_cname))
    pid = str(profile_id or "").strip()
    if pid:
        cfg_all = _store.load()
        profile = (cfg_all.get("profiles") or {}).get(pid)
        if profile is None:
            return _base.SendResult(False, 0, "配置不存在：{}".format(pid))
        msg = NotifyMessage("notify.test",
                            _events.format_message("notify.test",
                                                   detail="配置「{}」".format(
                                                       profile.get("name") or pid)),
                            account="", profile_id=pid, extra={"force_profile": pid})
        # 指定 Profile 由 dispatcher 按 force_profile 直接取，不再临时改默认配置
        disp.post(msg)
        return _base.SendResult(True, 0, "已入队")
    return disp.send_now("wecom_bot", {}, "[测试] 通知渠道连通正常")


# 供页面一处读取的摘要（渠道种类 + 事件表），避免页面各处重复 import
def SUMMARY():  # noqa: N802 - 保持与常量风格一致
    _base.load_channels()
    return {
        "channels": [c.meta() for c in _base.all_channels()],
        "events": [d.as_dict() for d in _events.EVENT_DEFS],
        "groups": list(_events.GROUPS),
    }

def flush_pending():
    """把攒着等合并的通知立刻发出去（退出程序、手动刷新时用）。"""
    try:
        get_dispatcher().flush_digest()
        return True
    except Exception:
        return False
