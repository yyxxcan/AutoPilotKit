# -*- coding: utf-8 -*-
"""渠道子包：导入即完成注册。

新增渠道三步：在本目录加模块 → 用 @register 装饰 Channel 子类 → 在 load_all()
里 import 一行。通知页表单由 Channel.FIELDS 自动生成，页面代码不需要改。
"""

from __future__ import annotations

_LOADED = False


def load_all(force=False):
    """导入全部内置渠道。单个渠道导入失败不影响其它渠道。"""
    global _LOADED
    if _LOADED and not force:
        return
    for mod in ("wecom", "dingtalk", "feishu", "qmsg", "qqbot", "pushplus"):
        try:
            __import__("{}.{}".format(__name__, mod), fromlist=["_"])
        except Exception:
            # 缺库或语法问题：跳过该渠道，其余渠道照常可用
            continue
    _LOADED = True
