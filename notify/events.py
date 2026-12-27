# -*- coding: utf-8 -*-
"""通知事件表：事件枚举 + 分级 + 默认订阅 + 文案模板。

设计约定（与通知页方案 v2 对齐）：
  * 事件 key 用点号分段 ``域.动作``，域内动作固定，页面按域分组渲染；
  * 文案一行讲结果，形如 ``[签到] 账号名 · 成功``，不放堆栈、不放原始日志；
  * 分级 info/warn/error/urgent 只影响图标与醒目程度；urgent 不受静音与去重窗口限制。

本模块零第三方依赖，纯数据 + 纯函数，便于单测。
"""

from __future__ import annotations

# ---------------------------------------------------------------- 分级
LEVEL_INFO = "info"
LEVEL_WARN = "warn"
LEVEL_ERROR = "error"
LEVEL_URGENT = "urgent"

LEVELS = (LEVEL_INFO, LEVEL_WARN, LEVEL_ERROR, LEVEL_URGENT)
# 各分级前缀图标：纯文本渠道（企微/钉钉/飞书/QQ）都用同一个字符串，不加表情也无歧义
LEVEL_MARK = {
    LEVEL_INFO: "",
    LEVEL_WARN: "[警告] ",
    LEVEL_ERROR: "[错误] ",
    LEVEL_URGENT: "[需处理] ",
}


class EventDef(object):
    """单个事件的定义。"""

    __slots__ = ("key", "label", "level", "group", "default_on", "template")

    def __init__(self, key, label, level, group, default_on, template):
        self.key = key            # "checkin.ok"
        self.label = label        # 页面展示名："签到成功"
        self.level = level        # info / warn / error / urgent
        self.group = group        # 页面分组："签到" / "任务" / "桌面分身" / "程序" / "通用"
        self.default_on = default_on  # 默认是否订阅（新建 Profile 时写入）
        self.template = template  # format 模板，占位符见 format_message()

    def as_dict(self):
        return {
            "key": self.key, "label": self.label, "level": self.level,
            "group": self.group, "default_on": bool(self.default_on),
        }


# ---------------------------------------------------------------- 事件清单
# template 占位符：{account} 账号名 / {result} 结果短语 / {detail} 补充说明
EVENT_DEFS = [
    # ---------------- 签到
    EventDef("checkin.start", "开始签到", LEVEL_INFO, "签到", False,
             "[签到] 签到开始"),
    EventDef("checkin.ok", "签到成功", LEVEL_INFO, "签到", False,
             "[签到] {account} · {result}"),
    EventDef("checkin.fail", "签到失败", LEVEL_ERROR, "签到", True,
             "[签到] {account} · 失败{detail}"),
    EventDef("checkin.verify", "米游币打卡需人工验证", LEVEL_URGENT, "签到", True,
             "[签到] {account} · 米游币打卡需人工完成人机验证，已暂停"),
    EventDef("checkin.end", "签到批次结束", LEVEL_INFO, "签到", True,
             "[签到] {detail}"),
    EventDef("login.expired", "账号凭证失效", LEVEL_ERROR, "签到", True,
             "[账号] {account} · {detail}"),
    # ---------------- 一条龙 / 调度器
    EventDef("task.start", "任务开始", LEVEL_INFO, "任务", False,
             "[任务] {account} · 开始 {detail}"),
    EventDef("task.step", "任务执行步骤", LEVEL_INFO, "任务", True,
             "[任务] {account} · {detail}"),
    EventDef("task.end", "任务结束", LEVEL_INFO, "任务", True,
             "[任务] {account} · {result}\n{detail}"),
    EventDef("task.error", "任务出错", LEVEL_ERROR, "任务", True,
             "[任务] {account} · 出错\n{detail}"),
    # ---------------- 桌面分身 / BetterGI
    # 桌面分身整体不推送（按用户口径），默认关闭；页面可手动再勾开
    EventDef("bg.fail", "BetterGI 异常", LEVEL_WARN, "桌面分身", False,
             "[BetterGI] {account} · {detail}"),
    EventDef("bg.retry", "BetterGI 异常重试", LEVEL_WARN, "桌面分身", False,
             "[BetterGI] {account} · {detail}"),
    # 注：桌面分身启动／关闭（session.start / session.close）按用户口径不再通知，
    # 事件定义已删除——不做成默认关，而是彻底从订阅表消失，页面也就不再有勾选框。
    # 老配置里的残留键由 store._fill_profile 的「只保留已定义键」逻辑自动丢弃。
    # ---------------- 程序
    EventDef("app.error", "程序异常", LEVEL_ERROR, "程序", True,
             "[程序] 未捕获异常 · {detail}"),
    EventDef("notify.channel_fail", "推送发送失败", LEVEL_ERROR, "程序", True,
             "[程序] 推送连续失败 · {detail}"),
    EventDef("notify.dropped", "推送积压丢弃", LEVEL_ERROR, "程序", True,
             "[程序] 推送积压，已丢最旧消息 · {detail}"),
    # ---------------- 通用
    EventDef("notify.test", "测试消息", LEVEL_INFO, "通用", True,
             "[测试] 通知渠道连通正常 · {detail}"),
]

EVENTS = {d.key: d for d in EVENT_DEFS}
EVENT_KEYS = tuple(d.key for d in EVENT_DEFS)
GROUPS = ("签到", "任务", "桌面分身", "程序", "通用")


def get_event(key):
    return EVENTS.get(str(key or ""))


def level_of(key):
    d = EVENTS.get(str(key or ""))
    return d.level if d is not None else LEVEL_INFO


def default_subscription():
    """新建 Profile 时的默认订阅表：{事件key: bool}。"""
    return {d.key: bool(d.default_on) for d in EVENT_DEFS}


def all_keys_on():
    return {d.key: True for d in EVENT_DEFS}


def _clip(text, limit=120):
    s = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if len(s) > limit:
        s = s[:limit - 1] + "…"
    return s


def _clip_detail(text, limit=600, max_lines=10):
    """执行明细：保留换行（每行一条任务/调度组），只压空格、去空行、限行数。"""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    rows = []
    for line in raw.split("\n"):
        s = " ".join(str(line).split())
        if s:
            rows.append(s)
    s = "\n".join(rows[:max_lines])
    if len(s) > limit:
        s = s[:limit - 1].rstrip() + "…"
    return s


def format_message(event_key, account="", result="", detail=""):
    """按事件模板生成一行文案。缺省占位符留空，不抛异常。"""
    d = get_event(event_key)
    if d is None:
        body = _clip(detail or result or account or event_key)
        return body
    account = _clip(account) or "未知账号"
    result = _clip(result) or "完成"
    detail = _clip_detail(detail)
    try:
        body = d.template.format(account=account, result=result, detail=detail)
    except (KeyError, IndexError, ValueError):
        body = "[{}] {}".format(d.label, _clip(detail or result or account))
    # detail 直接贴在中文字后面（如「出错xxx」）时补个冒号，便于扫读
    if detail:
        for kw in ("失败", "出错"):
            body = body.replace(kw + detail, kw + "：" + detail)
    # 占位符留空拼出的双空格 / 悬空分隔符统一收掉
    body = body.replace(" · 失败 ", " · 失败").replace(" · 出错 ", " · 出错")
    while "  " in body:
        body = body.replace("  ", " ")
    body = body.replace("] · ", "] ")
    body = body.replace(" · · ", " · ").replace("· ·", "·")
    mark = LEVEL_MARK.get(d.level, "")
    return (mark + body).strip()
