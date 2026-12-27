# -*- coding: utf-8 -*-
"""渠道抽象：所有通知渠道都实现同一套接口。

约定：
  * ``FIELDS`` 声明该渠道需要用户填哪些参数，通知页据此**自动生成表单**，
    加渠道只改本包的 channels/ 目录，页面代码不动；
  * ``secret=True`` 的字段落盘前走 store.encrypt，页面展示走 mask()；
  * ``send()`` 只做一次网络投递，**不重试**——重试、限流、去重统一由
    dispatcher 管，渠道保持纯粹；
  * ``send()`` 必须返回 SendResult，不允许抛异常（dispatcher 兜底但渠道自己
    应当给出可读的失败原因）。
"""

from __future__ import annotations


class Field(object):
    """渠道参数声明。"""

    __slots__ = ("key", "label", "required", "secret", "hint", "default")

    def __init__(self, key, label, required=True, secret=False, hint="", default=""):
        self.key = key
        self.label = label
        self.required = bool(required)
        self.secret = bool(secret)
        self.hint = hint
        self.default = default

    def as_dict(self):
        return {"key": self.key, "label": self.label, "required": self.required,
                "secret": self.secret, "hint": self.hint, "default": self.default}


class SendResult(object):
    """一次投递的结果。ok 为假时 detail 必须是给人看的短句。"""

    __slots__ = ("ok", "code", "detail", "retryable")

    def __init__(self, ok, code=0, detail="", retryable=None):
        self.ok = bool(ok)
        self.code = code
        try:
            self.code = int(code or 0)
        except (TypeError, ValueError):
            self.code = 0
        self.detail = str(detail or "")
        # 未显式指定时按 HTTP 语义兜底：5xx / 网络错误可重试，4xx 不重试
        if retryable is None:
            retryable = (not self.ok) and not (400 <= self.code < 500)
        self.retryable = bool(retryable)

    def __repr__(self):  # pragma: no cover
        return "<SendResult ok={} code={} {}>".format(
            self.ok, self.code, self.detail[:60])


class Channel(object):
    """渠道基类。子类实现 kind/name/FIELDS/send()。"""

    kind = ""            # 稳定标识，配置里存这个（"wecom_app"）
    name = ""            # 展示名（"企业微信 · 自建应用"）
    vendor = ""          # 厂商分组（"企业微信" / "钉钉" / "飞书" / "QQ"）
    desc = ""            # 一句话说明，页面渠道选择处展示
    FIELDS = []
    # 平台侧的「身份」字段：值相同即平台眼里同一个发送方（同一个 webhook / 机器人），
    # 本地限流额度要按它共享，否则两条配置填同一个 webhook 会把实际速率放大一倍
    ID_FIELDS = ()
    # 限流：每分钟上限 / 两条之间最小间隔（秒）
    rate_per_min = 20
    min_interval = 0.0

    # -------------------------------------------------- 参数
    def normalize(self, cfg):
        """保存前的参数整理钩子，默认原样返回。子类可清洗用户粘贴的多余内容。"""
        return cfg or {}

    def validate(self, cfg):
        """返回 (ok, msg)。只校验必填与明显格式问题，不做网络探测。"""
        cfg = cfg or {}
        for f in self.FIELDS:
            val = str(cfg.get(f.key, "") or "").strip()
            if f.required and not val:
                return False, "请填写「{}」".format(f.label)
        return True, ""

    def validate_ready(self, cfg):
        """返回 (ok, msg)。判断「能不能发出去」，默认与 validate 相同。

        与 validate 的区别：validate 决定**能不能存草稿**（只要求必填字段齐全），
        validate_ready 决定**能不能投递**（还要求收件人/绑定关系等运行时参数）。
        子类若需要“先存后绑”，覆写本方法即可，不必阻止保存。
        """
        return self.validate(cfg)

    def mask(self, cfg):
        """脱敏：secret 字段只留首尾各 3 位，用于页面回显与日志。"""
        cfg = cfg or {}
        out = {}
        for f in self.FIELDS:
            val = str(cfg.get(f.key, "") or "")
            if f.secret and val:
                out[f.key] = mask_secret(val)
            else:
                out[f.key] = val
        return out

    # -------------------------------------------------- 投递
    def send(self, text, cfg):  # pragma: no cover - 抽象
        raise NotImplementedError

    def test(self, cfg):
        """连通性测试：发一条固定文案。"""
        return self.send("[测试] {} 连通正常".format(self.name or self.kind), cfg)

    # -------------------------------------------------- 元信息
    @classmethod
    def meta(cls):
        return {
            "kind": cls.kind, "name": cls.name, "vendor": cls.vendor,
            "desc": cls.desc, "fields": [f.as_dict() for f in cls.FIELDS],
            "rate_per_min": cls.rate_per_min,
        }


def mask_secret(val, keep=3):
    s = str(val or "")
    if not s:
        return ""
    if len(s) <= keep * 2:
        return "*" * len(s)
    return s[:keep] + "*" * min(8, len(s) - keep * 2) + s[-keep:]


# ---------------------------------------------------------------- 注册表
_REGISTRY = {}


def register(cls):
    """渠道注册装饰器。重复注册以最后一次为准（热重载友好）。"""
    _REGISTRY[cls.kind] = cls
    return cls


def get_channel(kind):
    """按 kind 取渠道实例；未知 kind 返回 None。"""
    # 首次取用时自动完成注册：调用方（通知页/测试按钮）不必先 all_channels()
    if not _REGISTRY:
        load_channels()
    cls = _REGISTRY.get(str(kind or ""))
    return cls() if cls is not None else None


def all_channels():
    """全部渠道实例，按厂商聚拢后的稳定顺序。"""
    load_channels()
    order = ("企业微信", "钉钉", "飞书", "QQ", "PushPlus")
    items = [_REGISTRY[k]() for k in _REGISTRY]
    items.sort(key=lambda c: (order.index(c.vendor) if c.vendor in order else 99,
                              c.kind))
    return items


def load_channels():
    """导入 channels 子包完成注册。失败不抛（缺网络库不该拖垮主程序）。"""
    try:
        from . import channels as _ch  # noqa: F401
        _ch.load_all()
    except Exception:
        pass
    return _REGISTRY
