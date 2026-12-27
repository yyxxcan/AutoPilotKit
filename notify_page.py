# -*- coding: utf-8 -*-
"""通知页。

一页管完「发给谁 / 发到哪 / 发什么」：
  * 顶部：总开关；
  * 推送配置（Profile）：一套「渠道组合 + 事件订阅」，账号可以绑定到它；
  * 推送渠道：企业微信（自建应用 / 群机器人）、钉钉、飞书、Qmsg 酱、QQ 机器人、PushPlus，
    表单由 notify.base.Channel.FIELDS 自动生成，加渠道不需要改本页；
  * 事件订阅：按域分组打勾，默认订阅和「只订关键事件」一键切换；
  * 账号绑定：哪些账号接这套配置；账号没绑到任何配置时那条消息就不发，
    「默认配置」只收没有账号归属的消息（签到开始/结束汇总、程序自身告警）；
  * 发送记录：最近 200 条，带成功/失败与失败原因。

实现约束：
  * 本页只碰 notify.store 的 cfg 字典，任何改动立刻 save()，没有"应用"按钮；
  * 网络测试走 notify.emit_test ***同步*** 调用，失败原因直接回显，不静默；
  * 主题跟随主程序 ThemeManager，取不到按深色兜底（与其它页一致）。
"""

from __future__ import annotations

import datetime
import html
import math
import os
import sys
import traceback

from PySide6.QtCore import Qt, QSize, QRect, QRectF, QTimer, QEvent, Signal
from PySide6.QtGui import (QColor, QFontMetrics, QPainter, QPen, QPalette,
                           QTextDocument)
from PySide6.QtWidgets import (
    QAbstractButton, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLayout, QLineEdit, QPushButton, QScrollArea,
    QSizePolicy,
    QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------- 主题
C_COLOR_KEYS = ('C_TOP', 'C_MAIN', 'C_ACC', 'C_SIDE', 'C_LINE', 'C_LOG', 'C_TEXT',
                'C_TEXT_DIM', 'C_HINT', 'C_EDIT', 'C_ADD', 'C_DEL', 'C_INPUT',
                'C_INPUT_H', 'C_DIS_BG', 'C_DIS_T', 'C_BTN_H', 'C_ITEM_H')
C_COLOR_VALUES_dark = {
    'C_TOP': '#2C2C2C', 'C_MAIN': '#3B3B3B', 'C_ACC': '#5A5A5A', 'C_SIDE': '#2C2C2C',
    'C_LINE': '#7A7A7A', 'C_LOG': '#5A5A5A', 'C_TEXT': '#FFFFFF',
    'C_TEXT_DIM': '#B0B0B0', 'C_HINT': '#9E9E9E', 'C_EDIT': '#4299FF',
    'C_ADD': '#4299FF', 'C_DEL': '#F56C6C', 'C_INPUT': '#646464',
    'C_INPUT_H': '#727272', 'C_DIS_BG': '#444444', 'C_DIS_T': '#9E9E9E',
    'C_BTN_H': '#5A5A5A', 'C_ITEM_H': '#474747'}
C_COLOR_VALUES_light = {
    'C_TOP': '#F4F5F7', 'C_MAIN': '#FFFFFF', 'C_ACC': '#FAFBFC', 'C_SIDE': '#F4F5F7',
    'C_LINE': '#E4E7ED', 'C_LOG': '#FAFBFC', 'C_TEXT': '#303133',
    'C_TEXT_DIM': '#4D5464', 'C_HINT': '#5A6270', 'C_EDIT': '#409EFF',
    'C_ADD': '#409EFF', 'C_DEL': '#E85C5C', 'C_INPUT': '#FFFFFF',
    'C_INPUT_H': '#F2F6FC', 'C_DIS_BG': '#F2F3F5', 'C_DIS_T': '#8A92A0',
    'C_BTN_H': '#E7EAEE', 'C_ITEM_H': '#EDF0F4'}
_TK_CACHE = {'dark': None, 'tokens': None}


def _main_module():
    for name in ('main', '__main__'):
        mod = sys.modules.get(name)
        if mod is not None and getattr(mod, 'ThemeManager', None) is not None:
            return mod
    for name in ('main', '__main__'):
        mod = sys.modules.get(name)
        if isinstance(getattr(mod, '_THEME_DARK', None), bool):
            return mod
    return None


def _theme_dark():
    mod = _main_module()
    tm = getattr(mod, 'ThemeManager', None)
    if tm is not None:
        try:
            th = getattr(tm.instance(), '_theme', '')
            if th in ('dark', 'light'):
                return th == 'dark'
        except Exception:
            pass
    flag = getattr(mod, '_THEME_DARK', None)
    if isinstance(flag, bool):
        return flag
    return True


def _tk():
    dark = _theme_dark()
    if _TK_CACHE['dark'] is dark and _TK_CACHE['tokens'] is not None:
        return _TK_CACHE['tokens']
    mod = _main_module()
    base = C_COLOR_VALUES_dark if dark else C_COLOR_VALUES_light
    out = {}
    for k in C_COLOR_KEYS:
        v = getattr(mod, k, None) if mod is not None else None
        out[k] = v if isinstance(v, str) and v.startswith('#') else base.get(k, '#7A7A7A')
    out['_dark'] = dark
    _TK_CACHE['dark'] = dark
    _TK_CACHE['tokens'] = out
    return out


def _clear_layout(lay):
    """清空布局（重建用）。"""
    while lay.count():
        item = lay.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                _clear_layout(sub)


# ---------------------------------------------------------------- 基础控件
class _Label(QLabel):
    def __init__(self, text="", size=11, bold=False, color_key="C_TEXT",
                 wrap=False, parent=None):
        super().__init__(text, parent)
        self._size = size
        self._bold = bold
        self._color_key = color_key
        if wrap:
            self.setWordWrap(True)
            self.setContentsMargins(0, 0, 0, 2)
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        else:
            self.setMinimumHeight(24)
        self.apply()

    def apply(self):
        t = _tk()
        f = self.font()
        f.setPixelSize(self._size)
        f.setBold(self._bold)
        self.setFont(f)
        p = self.palette()
        col = QColor(t.get(self._color_key, t['C_TEXT']))
        p.setColor(QPalette.WindowText, col)
        p.setColor(QPalette.Text, col)
        self.setPalette(p)

    def set_color_key(self, key):
        self._color_key = key
        self.apply()

    # 主题切换统一入口：主程序 / 页面 refresh_theme 按 refresh_theme 名字遍历，
    # 本类取色在 apply()，起个别名让遍历代码不必特判类名。
    refresh_theme = apply


def _Btn(text="", kind="plain", parent=None, pad_x=12, h=26):
    """按钮：复用主程序 cbtn（_FlatButton）的圆角 4 / 11px / 描边与配色规范。"""
    factory = getattr(_main_module(), 'cbtn', None)
    if factory is not None:
        try:
            if kind == "primary":
                b = factory(text, "C_ADD", "H_ADD", color="#FFFFFF", border=None)
            elif kind == "danger":
                b = factory(text, "C_DEL", "H_DEL", color="#FFFFFF", border=None)
            else:
                b = factory(text, "C_ACC", "C_INPUT_H")
            b.setFixedHeight(h)
            if parent is not None:
                b.setParent(parent)
            return b
        except Exception:
            traceback.print_exc()
    b = QPushButton(text, parent)
    b.setFixedHeight(h)
    f = b.font()
    f.setPixelSize(11)
    b.setFont(f)
    return b


def _Switch(checked=False, parent=None):
    """开关：统一用主程序 Switch（36x18、滑动动画）；主程序缺失时退回原生勾选。"""
    cls = getattr(_main_module(), 'Switch', None)
    if cls is not None:
        return cls(parent, bool(checked))
    b = QCheckBox(parent)
    b.setChecked(bool(checked))
    return b


class _Input(QLineEdit):
    def __init__(self, text="", password=False, parent=None, placeholder=""):
        super().__init__(text, parent)
        self.setFixedHeight(26)
        f = self.font()
        f.setPixelSize(11)
        self.setFont(f)
        if password:
            self.setEchoMode(QLineEdit.Password)
        if placeholder:
            self.setPlaceholderText(placeholder)
        self.refresh_theme()

    def refresh_theme(self):
        # 只改 QPalette，不用 QSS：与桌面分身页输入框（_style_edit）同一口径，
        # 边框/圆角交给主程序全局样式，本页不另起一套。
        t = _tk()
        pal = self.palette()
        pal.setColor(QPalette.Base, QColor(t['C_INPUT']))
        pal.setColor(QPalette.Text, QColor(t['C_TEXT']))
        pal.setColor(QPalette.Window, QColor(t['C_INPUT']))
        pal.setColor(QPalette.WindowText, QColor(t['C_TEXT']))
        pal.setColor(QPalette.Highlight, QColor(t['C_EDIT']))
        pal.setColor(QPalette.HighlightedText, QColor('#FFFFFF'))
        pal.setColor(QPalette.PlaceholderText, QColor(t['C_HINT']))
        self.setPalette(pal)
        self.setAutoFillBackground(True)


_DD = {'cls': None}


def _combo_cls():
    """项目标准下拉（main._NarrowCombo）加数据列适配；主程序缺失返回 False。"""
    if _DD['cls'] is not None:
        return _DD['cls']
    base = getattr(_main_module(), '_NarrowCombo', None)
    if base is None:
        _DD['cls'] = False
        return False

    class _DataCombo(base):
        """外观与主程序下拉完全一致，额外支持 (显示文本, 业务数据) 两列。

        对外 API 对齐 QComboBox 子集：addItem/findData/currentData/
        setCurrentIndex/currentIndex；用户改选时发 indexChanged(int)。
        """

        indexChanged = Signal(int)

        def __init__(self, parent=None):
            base.__init__(self, [], None, width=None, height=22, parent=parent)
            self._keys = []
            self._datas = {}
            self.changed.connect(self._on_user_pick)

        def _key_for(self, text):
            key = str(text)
            while key == "" or key in self._datas:
                key += "\u200b"
            return key

        def addItem(self, text, data=None):
            key = self._key_for(text)
            self._keys.append(key)
            self._datas[key] = data
            base.addItem(self, key)
            if len(self._keys) == 1:
                base.setCurrentIndex(self, 0)

        def clear(self):
            self._keys = []
            self._datas = {}
            self._items = []
            self._cur = ""
            self.setText("")

        def itemData(self, i):
            if 0 <= i < len(self._keys):
                return self._datas.get(self._keys[i])
            return None

        def count(self):
            return len(self._keys)

        def findData(self, data):
            for i, key in enumerate(self._keys):
                if self._datas.get(key) == data:
                    return i
            return -1

        def currentData(self):
            return self._datas.get(self.currentText())

        def currentDisplayText(self):
            return str(self.currentText()).replace("\u200b", "")

        def setCurrentIndex(self, i):
            if 0 <= i < len(self._keys):
                base.setCurrentIndex(self, i)

        def _on_user_pick(self, _text):
            self.indexChanged.emit(self.currentIndex())

    _DD['cls'] = _DataCombo
    return _DataCombo


def _Combo(parent=None):
    """下拉框工厂：项目自绘下拉；主程序缺失时降级 QComboBox（仅离屏测试用）。"""
    cls = _combo_cls()
    if cls:
        return cls(parent)
    cb = QComboBox(parent)
    cb.setFixedHeight(22)
    f = cb.font()
    f.setPixelSize(11)
    cb.setFont(f)
    return cb


def _on_index(w, slot):
    """按控件类型挂「用户改变下拉选择」回调。"""
    if hasattr(w, 'indexChanged'):
        w.indexChanged.connect(slot)
    else:
        w.currentIndexChanged.connect(slot)


class _CheckRow(QWidget):
    """勾选行：主程序自绘勾选框 + 文本，与账号列表勾选同一外观。"""

    toggled = Signal(bool)

    def __init__(self, text="", checked=False, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setCursor(Qt.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        box_cls = getattr(_main_module(), 'CheckBox', None)
        if box_cls is not None:
            self._box = box_cls()
        else:
            self._box = QCheckBox()
            self._box.setFixedSize(15, 15)
        self._box.setChecked(bool(checked))
        self._box.toggled.connect(self.toggled)
        lay.addWidget(self._box)
        self._lb = _Label(text, size=11, color_key="C_TEXT")
        lay.addWidget(self._lb)
        lay.addStretch(1)

    def isChecked(self):
        return self._box.isChecked()

    def setChecked(self, v):
        self._box.setChecked(bool(v))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._box.setChecked(not self._box.isChecked())
            return
        super().mousePressEvent(e)

    def refresh_theme(self):
        """切主题：勾选框走主程序/本地刷新，行内文字按新色板重取。"""
        for w in (getattr(self, '_box', None), getattr(self, '_lb', None)):
            fn = getattr(w, 'refresh_theme', None) or getattr(w, 'apply_theme', None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    traceback.print_exc()
        self.update()


def _decorate_dlg(dlg, title, width=460):
    """按主程序弹窗规范造壳：无边框 + 阴影卡 + 标题栏 + 边缘拖动。

    返回内容布局；主程序辅助缺失时退回普通窗口 + 调色板（不用 QSS）。
    """
    mod = _main_module()
    style = getattr(mod, '_edit_dlg_style', None)
    shadow_cls = getattr(mod, '_WinShadowCard', None)
    if style is not None and shadow_cls is not None:
        # 透明背景必须早于原生窗口首次创建，否则 WS_EX_LAYERED 不生效，
        # 阴影透明带会被填成不透明纯黑块（弹窗四周一圈大黑边）。
        dlg.setAttribute(Qt.WA_TranslucentBackground, True)
        dlg.setObjectName("EditDlg")  # 主程序弹窗样式按该对象名生效
        dlg.setWindowTitle(title)
        dlg.setWindowFlags(dlg.windowFlags() | Qt.FramelessWindowHint)
        dlg.setAttribute(Qt.WA_StyledBackground, True)
        dlg.setMinimumWidth(width)
        try:
            mk = getattr(mod, '_make_dlg_resizable', None)
            if mk is not None:
                mk(dlg, width)
            dlg.setStyleSheet(style())
        except Exception:
            traceback.print_exc()
        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        card = shadow_cls(dlg)
        outer.addWidget(card, 1)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(0)
        head = QHBoxLayout()
        head.setContentsMargins(16, 5, 10, 5)
        head.setSpacing(6)
        lb = QLabel(title)
        lb.setObjectName("DlgTitle")
        head.addWidget(lb)
        head.addStretch(1)
        try:
            mk = getattr(mod, '_make_win_ctrl_btns', None)
            for b in (mk(dlg) if mk is not None else ()):
                head.addWidget(b)
        except Exception:
            traceback.print_exc()
        cl.addLayout(head)
        body = QVBoxLayout()
        body.setContentsMargins(16, 0, 16, 14)
        body.setSpacing(10)
        cl.addLayout(body)
        sep = QFrame()
        sep.setObjectName("DlgSep")
        sep.setFixedHeight(1)
        body.addWidget(sep)
        try:
            helper = getattr(mod, '_WinDragHelper', None)
            if helper is not None:
                helper(dlg)
            linker = getattr(mod, '_link_dlg_theme', None)
            if linker is not None:
                linker(dlg, dlg.parent().window() if dlg.parent() else None)
        except Exception:
            traceback.print_exc()
        return body
    dlg.setWindowTitle(title)
    dlg.setMinimumWidth(width)
    t = _tk()
    pal = dlg.palette()
    pal.setColor(QPalette.Window, QColor(t['C_MAIN']))
    pal.setColor(QPalette.Base, QColor(t['C_MAIN']))
    pal.setColor(QPalette.WindowText, QColor(t['C_TEXT']))
    dlg.setPalette(pal)
    dlg.setAutoFillBackground(True)
    body = QVBoxLayout(dlg)
    body.setContentsMargins(16, 14, 16, 14)
    body.setSpacing(8)
    return body



def _make_dlg(parent, title, width=460):
    """按主程序 QInputDialog2._build_dlg 造弹窗骨架，返回 (dlg, root)；取不到时本地兜底。"""
    mod = _main_module()
    build = getattr(getattr(mod, 'QInputDialog2', None), '_build_dlg', None)
    if build is not None:
        try:
            return build(parent, title, width)
        except Exception:
            traceback.print_exc()
    dlg = QDialog(parent)
    return dlg, _decorate_dlg(dlg, title, width)


def _run_dlg(dlg):
    """按主程序口径非模态运行弹窗（不屏蔽主窗口），取不到时退回 exec。"""
    # 先按内容收一次尺寸：主程序 _run 不调 adjustSize，否则首帧会以 640×480 默认尺寸打开
    try:
        dlg.adjustSize()
    except Exception:
        pass
    mod = _main_module()
    run = getattr(getattr(mod, 'QInputDialog2', None), '_run', None)
    if run is not None:
        try:
            return run(dlg)
        except Exception:
            traceback.print_exc()
    return dlg.exec()


class _Card(QWidget):
    """圆角卡片：标题行 31px + 分隔线 + 内容区。"""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._radius = 6
        self._title = title
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.head = QWidget(self)
        self.head.setAttribute(Qt.WA_TranslucentBackground, True)
        self.head.setFixedHeight(31)
        hl = QHBoxLayout(self.head)
        hl.setContentsMargins(12, 0, 12, 0)
        hl.setSpacing(6)
        self.title_lb = _Label(title, size=11, bold=True, color_key="C_TEXT")
        hl.addWidget(self.title_lb)
        hl.addStretch(1)
        self.head_layout = hl
        outer.addWidget(self.head)

        self.body = QWidget(self)
        self.body.setAttribute(Qt.WA_TranslucentBackground, True)
        self.bl = QVBoxLayout(self.body)
        self.bl.setContentsMargins(12, 8, 12, 10)
        self.bl.setSpacing(6)
        outer.addWidget(self.body, 1)
        self.body_layout = self.bl

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t['C_LOG']))
        p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()),
                          self._radius, self._radius)
        # 边框/分隔线用 C_LINE：写死的半透明灰在浅色主题（白卡压白底）下
        # 几乎看不见，卡片会连成一片。
        p.setPen(QPen(QColor(t['C_LINE']), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1),
                          self._radius, self._radius)
        p.drawLine(11, 31, self.width() - 11, 31)

    def refresh_theme(self):
        """切主题：卡片底色在 paintEvent 动态读 token，重取标题色并重绘即可。"""
        try:
            self.title_lb.apply()
        except Exception:
            traceback.print_exc()
        self.update()


# ---------------------------------------------------------------- 发送记录滚动区
class _LogScrollArea(QScrollArea):
    """发送记录区专用滚动容器：自身滚到尽头时把滚轮交给外层页面，避免卡住不动。"""

    def wheelEvent(self, e):
        bar = self.verticalScrollBar()
        dy = int(e.angleDelta().y())
        at_top = dy > 0 and bar.value() <= bar.minimum()
        at_bottom = dy < 0 and bar.value() >= bar.maximum()
        if at_top or at_bottom:
            p = self.parentWidget()
            while p is not None and not isinstance(p, QScrollArea):
                p = p.parentWidget()
            if p is not None:
                sb = p.verticalScrollBar()
                step = sb.singleStep() or 20
                sb.setValue(int(sb.value() - (dy / 120.0) * step * 3))
                e.accept()
                return
        super().wheelEvent(e)


# ---------------------------------------------------------------- 渠道配置弹窗
class _ChannelDialog:
    """按 Channel.FIELDS 自动生成表单，确定后回传明文 cfg（外壳用主程序弹窗骨架）。"""

    def __init__(self, channel, cfg=None, parent=None):
        self._ch = channel
        self._edits = {}
        self._dlg, lay = _make_dlg(parent, "配置 · {}".format(channel.name), 460)
        if channel.desc:
            lay.addWidget(_Label(channel.desc, size=11, color_key="C_TEXT_DIM", wrap=True))
        cfg = cfg or {}
        for f in channel.FIELDS:
            row = QHBoxLayout()
            row.setSpacing(8)
            lb = _Label(f.label, size=11, color_key="C_TEXT_DIM")
            lb.setFixedWidth(140)
            row.addWidget(lb)
            ed = _Input(str(cfg.get(f.key, f.default) or ""), password=f.secret)
            self._edits[f.key] = (ed, f)
            row.addWidget(ed, 1)
            if f.secret:
                eye = _Btn("显示", "plain", pad_x=8, h=26)
                eye.setCheckable(True)
                eye.toggled.connect(
                    lambda on, e=ed: e.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
                row.addWidget(eye)
            lay.addLayout(row)
            if f.hint:
                hint = _Label(f.hint, size=10, color_key="C_HINT", wrap=True)
                hint.setContentsMargins(148, 0, 0, 4)
                lay.addWidget(hint)
        if getattr(channel, "kind", "") == "qqbot":
            self._build_bind_row(lay)
        self.tip = _Label("", size=11, color_key="C_DEL", wrap=True)
        self.tip.setVisible(False)
        lay.addWidget(self.tip)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        btns.addStretch(1)
        cancel = _Btn("取消", "plain")
        cancel.clicked.connect(self._dlg.reject)
        btns.addWidget(cancel)
        okb = _Btn("保存", "primary")
        okb.clicked.connect(self._on_ok)
        btns.addWidget(okb)
        lay.addLayout(btns)

    def exec(self):
        try:
            return _run_dlg(self._dlg)
        finally:
            # 对话框关了就别让网关连接在后台挂着，并把信号全掐掉：
            # 对话框销毁后再有回调进 _bind_lb/_edits 就是野指针（Qt 直接闪退）
            b = getattr(self, "_binder", None)
            if b is not None:
                try:
                    b.stop()
                except RuntimeError:
                    pass
                for name in ("status", "bound", "failed"):
                    sig = getattr(b, name, None)
                    try:
                        sig.disconnect()
                    except (RuntimeError, TypeError, AttributeError):
                        pass
                try:
                    b.deleteLater()
                except RuntimeError:
                    pass
                self._binder = None

    def _on_ok(self):
        cfg = {}
        for key, (ed, f) in self._edits.items():
            cfg[key] = ed.text().strip()
        try:
            cfg = self._ch.normalize(cfg) or cfg
        except Exception:
            pass
        ok, why = self._ch.validate(cfg)
        if not ok:
            self.tip.setText(why)
            self.tip.setVisible(True)
            return
        self._result = cfg
        self._dlg.accept()

    def result_cfg(self):
        return getattr(self, "_result", {})

    # -------------------------------------------------------- QQ 机器人绑定
    def _build_bind_row(self, lay):
        row = QHBoxLayout()
        row.setSpacing(8)
        lb = _Label("自动填 OpenID", size=11, color_key="C_TEXT_DIM")
        lb.setFixedWidth(140)
        row.addWidget(lb)
        self._bind_btn = _Btn("一键绑定", "plain", pad_x=10, h=26)
        self._bind_btn.clicked.connect(self._on_bind_qq)
        row.addWidget(self._bind_btn)
        row.addStretch(1)
        lay.addLayout(row)
        self._bind_lb = _Label("先填 AppID / AppSecret，再点绑定", size=10,
                              color_key="C_HINT", wrap=True)
        self._bind_lb.setContentsMargins(148, 0, 0, 4)
        lay.addWidget(self._bind_lb)
        self._binder = None

    def _field_text(self, key):
        hit = self._edits.get(key)
        return hit[0].text().strip() if hit else ""

    def _on_bind_qq(self):
        if getattr(self, "_binder", None) is not None and self._binder.is_alive():
            return
        appid, secret = self._field_text("appid"), self._field_text("secret")
        if not appid or not secret:
            self._bind_lb.setText("先填好 AppID 和 AppSecret")
            return
        try:
            from notify.qq_bind import QqBinder
        except Exception as e:
            self._bind_lb.setText("绑定组件不可用：{}".format(e))
            return
        # 旧实例先停干净再换：直接覆盖引用会留下活动的定时器/套接字
        old = getattr(self, "_binder", None)
        if old is not None:
            try:
                old.stop()
                old.deleteLater()
            except RuntimeError:
                pass
        self._binder = QqBinder(self._dlg)
        self._binder.status.connect(self._bind_lb.setText)
        self._binder.bound.connect(self._on_qq_bound)
        self._binder.failed.connect(self._on_qq_failed)
        self._bind_lb.setText("正在连接 QQ 网关…（最多等 2 分钟）")
        self._binder.start(appid, secret)

    def _on_qq_bound(self, scope, target):
        is_group = scope == "group"
        self._fill("group" if is_group else "openid", target)
        self._fill("scope", "group" if is_group else "c2c")
        self._bind_lb.setText("已绑定 {}：{}".format(
            "群 OpenID" if is_group else "用户 OpenID", target))

    def _on_qq_failed(self, why):
        self._bind_lb.setText(str(why or "绑定失败"))

    def _fill(self, key, text):
        hit = self._edits.get(key)
        if hit:
            hit[0].setText(str(text or ""))


# ---------------------------------------------------------------- 页面
class NotifyPage(QWidget):
    """通知页。"""

    sig_tip = Signal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, False)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        from notify import store as _store
        self._store = _store
        self.cfg = _store.load()
        self._cur_pid = str(self.cfg.get("default_profile") or "default")
        self._notifier = None
        self._build()
        self.sig_tip.connect(self._on_tip)

    # ---------------- 绘制
    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(_tk()['C_MAIN']))

    # ---------------- 外部接口（与桌面分身页对齐）
    def set_notifier(self, fn):
        """主程序托盘通知：页面不主动发通知，保留接口以备将来使用。"""
        self._notifier = fn

    def _tip(self, text, level="info"):
        self.sig_tip.emit(str(text), str(level))

    def _on_tip(self, text, level):
        lb = getattr(self, "_tip_lb", None)
        if lb is None:
            return
        t = _tk()
        lb.setText(text)
        lb.set_color_key("C_DEL" if level == "error" else
                         ("C_HINT" if level == "dim" else "C_ADD"))
        lb.setVisible(True)
        QTimer.singleShot(4000, lambda: lb.setVisible(False))

    # ---------------- 构建
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        head = QWidget(self)
        head.setAttribute(Qt.WA_TranslucentBackground, True)
        head.setFixedHeight(52)
        hl = QHBoxLayout(head)
        hl.setContentsMargins(16, 6, 16, 6)
        hl.setSpacing(8)
        col = QVBoxLayout()
        col.setSpacing(1)
        col.addWidget(_Label("通知", size=15, bold=True, color_key="C_TEXT"))
        col.addWidget(_Label("签到、任务、异常推送", size=11, color_key="C_HINT"))
        hl.addLayout(col)
        hl.addStretch(1)
        self._tip_lb = _Label("", size=11, color_key="C_ADD")
        self._tip_lb.setVisible(False)
        hl.addWidget(self._tip_lb)
        hl.addSpacing(6)
        hl.addWidget(_Label("启用通知", size=11, color_key="C_TEXT_DIM"))
        self._sw_enabled = _Switch(bool(self.cfg.get("enabled", True)))
        self._sw_enabled.toggled.connect(self._on_enabled)
        hl.addWidget(self._sw_enabled)
        outer.addWidget(head)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setAttribute(Qt.WA_StyledBackground, False)
        cl = QVBoxLayout(content)
        cl.setContentsMargins(14, 4, 14, 16)
        cl.setSpacing(10)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        self._build_profile_card(cl)
        self._build_channel_card(cl)
        self._build_event_card(cl)
        self._build_taskbind_card(cl)
        self._build_account_card(cl)
        self._build_global_card(cl)
        self._build_log_card(cl)
        # 末尾不再加 addStretch：拉伸空白会被 QScrollArea 计入内容高度，
        # 表现为页面底部一大块空白还能滚出来。改由布局顶部对齐吸收多余空间。
        cl.setAlignment(Qt.AlignTop)

    # ============================================ Profile
    def _build_profile_card(self, parent_layout):
        card = _Card("推送配置")
        bl = card.body_layout
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(_Label("当前配置", size=11, color_key="C_TEXT_DIM"))
        self._cb_profile = _Combo()
        self._cb_profile.setMinimumWidth(180)
        _on_index(self._cb_profile, self._on_profile_changed)
        row.addWidget(self._cb_profile)
        b_new = _Btn("新建", "plain")
        b_new.clicked.connect(self._on_profile_new)
        row.addWidget(b_new)
        b_rename = _Btn("重命名", "plain")
        b_rename.clicked.connect(self._on_profile_rename)
        row.addWidget(b_rename)
        b_del = _Btn("删除", "danger")
        b_del.clicked.connect(self._on_profile_delete)
        row.addWidget(b_del)
        row.addStretch(1)
        row.addWidget(_Label("启用本配置", size=11, color_key="C_TEXT_DIM"))
        self._sw_profile = _Switch(True)
        self._sw_profile.toggled.connect(self._on_profile_enabled)
        row.addWidget(self._sw_profile)
        bl.addLayout(row)
        # 广播是「当前这套配置」自己的开关，不是全局开关
        brow = QHBoxLayout()
        brow.setSpacing(8)
        brow.addWidget(_Label("广播本配置", size=11, color_key="C_TEXT_DIM"))
        self._sw_broadcast = _Switch(False)
        self._sw_broadcast.toggled.connect(self._on_profile_broadcast)
        brow.addWidget(self._sw_broadcast)
        self._lb_broadcast = _Label("", size=11, color_key="C_HINT", wrap=True)
        brow.addWidget(self._lb_broadcast, 1)
        bl.addLayout(brow)
        self._lb_profile_info = _Label("", size=11, color_key="C_HINT", wrap=True)
        bl.addWidget(self._lb_profile_info)
        parent_layout.addWidget(card)

    def _profile(self):
        return (self.cfg.get("profiles") or {}).get(self._cur_pid) or {}

    def _refresh_profile_combo(self):
        cb = self._cb_profile
        cb.blockSignals(True)
        cb.clear()
        profiles = self.cfg.get("profiles") or {}
        for pid, p in profiles.items():
            cb.addItem(str(p.get("name") or pid), pid)
        idx = cb.findData(self._cur_pid)
        if idx < 0:
            idx = 0
            if cb.count():
                self._cur_pid = cb.itemData(0)
        cb.setCurrentIndex(idx)
        cb.blockSignals(False)

    def _on_profile_changed(self, _idx):
        pid = self._cb_profile.currentData()
        if not pid:
            return
        self._cur_pid = str(pid)
        self._refresh_profile_area()

    def _refresh_profile_area(self):
        p = self._profile()
        self._sw_profile.blockSignals(True)
        self._sw_profile.setChecked(bool(p.get("enabled", True)))
        self._sw_profile.blockSignals(False)
        self._sw_broadcast.blockSignals(True)
        self._sw_broadcast.setChecked(bool(p.get("broadcast", False)))
        self._sw_broadcast.blockSignals(False)
        if p.get("broadcast"):
            self._lb_broadcast.setText("已开：全部账号与任务都发到本配置")
        else:
            self._lb_broadcast.setText("关：只收下面绑定的账号与任务")
        self._build_channel_rows()
        self._build_event_rows()
        self._build_taskbind_rows()
        self._build_account_rows()
        is_default = str(self.cfg.get("default_profile") or "default") == self._cur_pid
        info = "{} 个账号".format(self._count_bound())
        try:
            n_task = len([c for c in (getattr(self, "_taskacc_cache", None) or [])
                          if self._acc_owner(c) == str(self._cur_pid)])
        except Exception:
            n_task = 0
        if n_task:
            info += "、{} 个任务账号".format(n_task)
        if is_default:
            info += "（默认配置，只收无归属消息）"
        self._lb_profile_info.setText(info)

    def _on_profile_enabled(self, on):
        p = self._profile()
        if p:
            p["enabled"] = bool(on)
            self._save()

    def _on_profile_broadcast(self, on):
        p = self._profile()
        if not p:
            return
        p["broadcast"] = bool(on)
        self._save()
        self._refresh_profile_area()
        name = p.get("name") or self._cur_pid
        self._tip("「{}」已开广播：所有账号的消息都会发到这里".format(name) if on
                  else "「{}」已关广播：只收绑定给它的消息".format(name), "dim")

    def _on_profile_new(self):
        n = 2
        profiles = self.cfg.get("profiles") or {}
        while "p{}".format(n) in profiles:
            n += 1
        pid = "p{}".format(n)
        from notify import events as _events
        profiles[pid] = {"id": pid, "name": "新配置 {}".format(n), "enabled": True,
                         "broadcast": False,
                         "channels": [], "events": _events.default_subscription()}
        self.cfg["profiles"] = profiles
        self._cur_pid = pid
        self._save()
        self._refresh_profile_combo()
        self._refresh_profile_area()
        self._refresh_accounts()
        self._refresh_taskbind()
        self._tip("已新建配置，接着在下面加渠道")

    def _on_profile_rename(self):
        p = self._profile()
        if not p:
            return
        dlg, lay = _make_dlg(self, "重命名配置", 380)
        lay.addWidget(_Label("配置名称", size=11, color_key="C_TEXT_DIM"))
        ed = _Input(str(p.get("name") or ""))
        lay.addWidget(ed)
        row = QHBoxLayout()
        row.addStretch(1)
        c = _Btn("取消", "plain")
        c.clicked.connect(dlg.reject)
        row.addWidget(c)
        o = _Btn("保存", "primary")
        o.clicked.connect(dlg.accept)
        row.addWidget(o)
        lay.addLayout(row)
        if _run_dlg(dlg) == QDialog.Accepted:
            name = ed.text().strip()
            if name:
                p["name"] = name
                self._save()
                self._refresh_profile_combo()
                self._refresh_accounts()
                self._refresh_taskbind()
                self._tip("已重命名")

    def _on_profile_delete(self):
        profiles = self.cfg.get("profiles") or {}
        if len(profiles) <= 1:
            self._tip("至少要留一个配置", "error")
            return
        name = self._profile().get("name") or self._cur_pid
        dlg, lay = _make_dlg(self, "删除配置", 400)
        lay.addWidget(_Label("确定删除配置「{}」？".format(name), size=11, color_key="C_TEXT"))
        lay.addWidget(_Label("绑定了该配置的账号会变成「未绑定」，之后这些账号的消息不再推送。", size=11,
                             color_key="C_HINT", wrap=True))
        row = QHBoxLayout()
        row.addStretch(1)
        c = _Btn("取消", "plain")
        c.clicked.connect(dlg.reject)
        row.addWidget(c)
        o = _Btn("删除", "danger")
        o.clicked.connect(dlg.accept)
        row.addWidget(o)
        lay.addLayout(row)
        if _run_dlg(dlg) != QDialog.Accepted:
            return
        pid = self._cur_pid
        profiles.pop(pid, None)
        self.cfg["profiles"] = profiles
        acc = self.cfg.get("accounts") or {}
        for k in list(acc.keys()):
            if str(acc[k]) == pid:
                acc.pop(k, None)
        self.cfg["accounts"] = acc
        if str(self.cfg.get("default_profile") or "") == pid:
            self.cfg["default_profile"] = next(iter(profiles.keys()), "default")
        self._cur_pid = str(self.cfg.get("default_profile") or "default")
        self._save()
        self._refresh_profile_combo()
        self._refresh_profile_area()
        self._refresh_global_area()
        self._refresh_accounts()
        self._refresh_taskbind()
        self._tip("已删除")

    # ============================================ 渠道
    def _build_channel_card(self, parent_layout):
        self._card_channel = _Card("推送渠道")
        self._card_channel.body_layout.addWidget(_Label(
            "参数点「配置」填写，可点「测试」验证。密钥 DPAPI 加密存本机。",
            size=11, color_key="C_HINT", wrap=True))
        self._channel_host = QWidget()
        self._channel_host.setAttribute(Qt.WA_TranslucentBackground, True)
        self._channel_lay = QVBoxLayout(self._channel_host)
        self._channel_lay.setContentsMargins(0, 2, 0, 0)
        self._channel_lay.setSpacing(4)
        self._card_channel.body_layout.addWidget(self._channel_host)
        parent_layout.addWidget(self._card_channel)

    def _profile_channels(self):
        p = self._profile()
        chs = p.get("channels")
        if not isinstance(chs, list):
            chs = []
            p["channels"] = chs
        return chs

    def _find_channel_entry(self, kind):
        for c in self._profile_channels():
            if str(c.get("kind")) == kind:
                return c
        return None

    def _build_channel_rows(self):
        from notify import base as _base
        _clear_layout(self._channel_lay)
        for ch in _base.all_channels():
            ent = self._find_channel_entry(ch.kind)
            row_w = QWidget()
            row_w.setAttribute(Qt.WA_TranslucentBackground, True)
            row = QHBoxLayout(row_w)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            sw = _Switch(bool(ent.get("enabled", True)) if ent else False)
            sw.toggled.connect(lambda on, k=ch.kind: self._on_channel_toggle(k, on))
            row.addWidget(sw)
            name = _Label(ch.name, size=11, color_key="C_TEXT")
            name.setMinimumWidth(150)
            row.addWidget(name)
            state, color = self._channel_state(ch, ent)
            st = _Label(state, size=11, color_key=color)
            st.setMinimumWidth(150)
            row.addWidget(st, 1)
            b_cfg = _Btn("配置")
            b_cfg.clicked.connect(lambda _c=False, k=ch.kind: self._on_channel_config(k))
            row.addWidget(b_cfg)
            b_test = _Btn("测试")
            b_test.clicked.connect(lambda _c=False, k=ch.kind: self._on_channel_test(k))
            row.addWidget(b_test)
            self._channel_lay.addWidget(row_w)

    def _channel_state(self, ch, ent):
        if ent is None:
            return "未启用", "C_HINT"
        if not ent.get("enabled", True):
            return "已配置 · 停用", "C_HINT"
        ok, why = ch.validate_ready(ent.get("cfg") or {})
        if not ok:
            short = why.replace("请填写", "").strip().split("，")[0]
            return "缺参数：{}".format(short), "C_DEL"
        return "已配置", "C_ADD"

    def _on_channel_toggle(self, kind, on):
        chs = self._profile_channels()
        ent = self._find_channel_entry(kind)
        if ent is None:
            if not on:
                return
            from notify import base as _base
            ch = _base.get_channel(kind)
            empty = {f.key: f.default for f in ch.FIELDS} if ch is not None else {}
            chs.append({"kind": kind, "enabled": True, "cfg": empty})
        else:
            ent["enabled"] = bool(on)
        self._save()
        self._build_channel_rows()

    def _on_channel_config(self, kind):
        from notify import base as _base
        ch = _base.get_channel(kind)
        if ch is None:
            return
        ent = self._find_channel_entry(kind)
        dlg = _ChannelDialog(ch, (ent or {}).get("cfg") or {}, self)
        if dlg.exec() != QDialog.Accepted:
            return
        cfg = dlg.result_cfg()
        try:
            cfg = ch.normalize(cfg)
        except Exception:
            pass
        chs = self._profile_channels()
        if ent is None:
            chs.append({"kind": kind, "enabled": True, "cfg": cfg})
        else:
            ent["cfg"] = cfg
            ent["enabled"] = True
        self._save()
        self._build_channel_rows()
        self._tip("「{}」已保存".format(ch.name))

    def _on_channel_test(self, kind):
        from notify import base as _base
        from notify import emit_test
        ch = _base.get_channel(kind)
        if ch is None:
            self._tip("渠道加载失败：{}".format(kind), "error")
            return
        ent = self._find_channel_entry(kind)
        cfg = (ent or {}).get("cfg") or {}
        try:
            cfg = ch.normalize(cfg)
        except Exception:
            pass
        ok, why = ch.validate_ready(cfg)
        if not ok:
            self._tip("{}：先点「配置」把参数填全".format(why), "error")
            return
        self._tip("正在发送测试消息…", "dim")
        QApplication_force_process()
        res = emit_test(channel_kind=kind, cfg=cfg)
        if res.ok:
            self._tip("测试消息已发出，去手机上确认一下", "info")
        else:
            self._tip("失败：{}".format(res.detail or "未知原因"), "error")

    # ============================================ 事件订阅
    def _build_event_card(self, parent_layout):
        card = _Card("事件订阅")
        bl = card.body_layout
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addStretch(1)
        b_def = _Btn("恢复默认")
        b_def.clicked.connect(lambda: self._set_events("default"))
        top.addWidget(b_def)
        b_all = _Btn("全选")
        b_all.clicked.connect(lambda: self._set_events("all"))
        top.addWidget(b_all)
        b_none = _Btn("全不选")
        b_none.clicked.connect(lambda: self._set_events("none"))
        top.addWidget(b_none)
        bl.addLayout(top)
        self._event_host = QWidget()
        self._event_host.setAttribute(Qt.WA_TranslucentBackground, True)
        self._event_lay = QVBoxLayout(self._event_host)
        self._event_lay.setContentsMargins(0, 0, 0, 0)
        self._event_lay.setSpacing(2)
        bl.addWidget(self._event_host)
        self._lb_event_hint = _Label(
            "「必发」事件不受静音与去重限制，一定发。",
            size=11, color_key="C_HINT", wrap=True)
        bl.addWidget(self._lb_event_hint)
        parent_layout.addWidget(card)

    def _build_event_rows(self):
        from notify import events as _events
        _clear_layout(self._event_lay)
        subs = self._profile().get("events") or {}
        for group in _events.GROUPS:
            defs = [d for d in _events.EVENT_DEFS if d.group == group]
            if not defs:
                continue
            gl = QGridLayout()
            gl.setContentsMargins(0, 4, 0, 0)
            gl.setHorizontalSpacing(18)
            gl.setVerticalSpacing(0)
            # 列结构全组统一：标题列固定 64，其余 3 列等分拉伸。
            # 否则事件数不足 3 个的组（如「桌面分身」只有 2 个）列数变少、
            # 列宽被均摊放大，勾选框横坐标与上下组对不上。
            gl.setColumnMinimumWidth(0, 64)
            for _c in range(1, 4):
                gl.setColumnStretch(_c, 1)
            title = _Label(group, size=11, bold=True, color_key="C_TEXT_DIM")
            title.setFixedWidth(64)
            gl.addWidget(title, 0, 0, Qt.AlignTop)
            for i, d in enumerate(defs):
                label = d.label
                if d.level == _events.LEVEL_URGENT:
                    label += "（必发）"
                elif d.level == _events.LEVEL_ERROR:
                    label += "（错误）"
                cb = _CheckRow(label, checked=bool(subs.get(d.key, d.default_on)))
                cb.toggled.connect(lambda on, k=d.key: self._on_event_toggle(k, on))
                gl.addWidget(cb, i // 3, 1 + i % 3)
            # 事件不足 3 个的组补透明占位，让空列也参与等分，
            # 否则空列被忽略、其余列吸收多余宽度，勾选框仍会错位。
            for _c in range(len(defs), 3):
                _ph = QWidget()
                _ph.setAttribute(Qt.WA_TranslucentBackground, True)
                gl.addWidget(_ph, 0, 1 + _c)
            wrap = QWidget()
            wrap.setAttribute(Qt.WA_TranslucentBackground, True)
            wrap.setLayout(gl)
            self._event_lay.addWidget(wrap)

    def _on_event_toggle(self, key, on):
        p = self._profile()
        subs = p.get("events")
        if not isinstance(subs, dict):
            from notify import events as _events
            subs = _events.default_subscription()
            p["events"] = subs
        subs[key] = bool(on)
        self._save()

    def _set_events(self, mode):
        from notify import events as _events
        p = self._profile()
        if mode == "all":
            p["events"] = _events.all_keys_on()
        elif mode == "none":
            p["events"] = {d.key: False for d in _events.EVENT_DEFS}
        else:
            p["events"] = _events.default_subscription()
        self._save()
        self._build_event_rows()

    # ============================================ 任务绑定
    def _build_taskbind_card(self, parent_layout):
        card = _Card("任务绑定")
        bl = card.body_layout
        bl.addWidget(_Label(
            "绑定 BetterGI 一条龙里的账号，它跑完的成果推这套；"
            "账号在「账号绑定」里另绑了配置的以账号为准。",
            size=11, color_key="C_HINT", wrap=True))
        self._lb_taskbind_hint = _Label("", size=11, color_key="C_TEXT_DIM", wrap=True)
        bl.addWidget(self._lb_taskbind_hint)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(_Label("选择账号", size=11, color_key="C_TEXT_DIM"))
        self._cb_taskacc = _Combo()
        self._cb_taskacc.setMinimumWidth(240)
        row.addWidget(self._cb_taskacc, 1)
        b_add = _Btn("绑定到本配置", "primary")
        b_add.clicked.connect(self._on_taskbind_selected)
        row.addWidget(b_add)
        b_ref = _Btn("刷新")
        b_ref.clicked.connect(self._refresh_taskbind)
        row.addWidget(b_ref)
        bl.addLayout(row)
        self._taskbind_host = QWidget()
        self._taskbind_host.setAttribute(Qt.WA_TranslucentBackground, True)
        self._taskbind_lay = QVBoxLayout(self._taskbind_host)
        self._taskbind_lay.setContentsMargins(0, 0, 0, 0)
        self._taskbind_lay.setSpacing(2)
        bl.addWidget(self._taskbind_host)
        parent_layout.addWidget(card)

    @staticmethod
    def _load_task_accounts():
        """自动化任务账号：[{name, tasks: [任务名...]}]。

        数据来自 gmt_backend.discover_onedragon_tasks()：它把一条龙配置拆成
        「任务 → 用它的账号」，这里反过来按账号汇总，就是一条龙里实际在跑的账号清单。
        """
        try:
            import gmt_backend as _gbs
        except Exception:
            return []
        f = getattr(_gbs, "discover_onedragon_tasks", None)
        if not callable(f):
            return []
        try:
            data = f()
        except Exception:
            return []
        if not isinstance(data, list):
            return []
        on_map, off_map = {}, {}
        for it in data:
            if not isinstance(it, dict):
                continue
            label = str(it.get("label") or "").strip()
            for nm in it.get("accounts") or []:
                nm = str(nm or "").strip()
                if not nm:
                    continue
                on_map.setdefault(nm, [])
                if label and label not in on_map[nm]:
                    on_map[nm].append(label)
            for nm in it.get("off") or []:
                nm = str(nm or "").strip()
                if nm:
                    off_map.setdefault(nm, None)
        out = []
        for nm, tasks in on_map.items():
            out.append({"name": nm, "tasks": tasks})
        for nm in off_map:
            if nm not in on_map:
                out.append({"name": nm, "tasks": []})
        return out

    def _taskbind_candidates(self):
        """候选 = 自动化任务账号；能对上游戏账号时顺带带上 ltuid / 昵称作别名。"""
        real = {}
        for it in self._load_accounts():
            real[str(it.get("name") or "").strip().lower()] = it
            real[str(it.get("key") or "").strip().lower()] = it
        out = []
        for it in self._load_task_accounts():
            nm = it["name"]
            aliases = [nm]
            r = real.get(nm.lower())
            if r:
                if r.get("key"):
                    aliases.append(r["key"])
                rn = str(r.get("name") or "").strip()
                if rn and rn.lower() != nm.lower():
                    aliases.append(rn)
            seen, uniq = set(), []
            for a in aliases:
                if a and a.lower() not in seen:
                    seen.add(a.lower())
                    uniq.append(a)
            out.append({"key": nm, "name": nm, "aliases": uniq,
                        "tasks": it.get("tasks") or []})
        return out

    @staticmethod
    def _task_brief(tasks):
        if not tasks:
            return "暂无启用任务"
        head = "、".join(tasks[:3])
        if len(tasks) > 3:
            head += " 等 {} 个任务".format(len(tasks))
        else:
            head += "（共 {} 个任务）".format(len(tasks))
        return head

    def _build_taskbind_rows(self):
        lay = getattr(self, "_taskbind_lay", None)
        if lay is None:
            return
        _clear_layout(lay)
        profiles = self.cfg.get("profiles") or {}
        pname = str((profiles.get(self._cur_pid) or {}).get("name") or self._cur_pid or "")
        cands = self._taskbind_candidates()
        self._taskacc_cache = cands
        mine, pool = [], []
        for c in cands:
            owner = self._acc_owner(c)
            if owner == str(self._cur_pid):
                mine.append(c)
            else:
                pool.append((c, owner))
        lb_hint = getattr(self, "_lb_taskbind_hint", None)
        if lb_hint is not None:
            lb_hint.setText("当前配置：{}　已接 {}/{} 个任务账号"
                            .format(pname, len(mine), len(cands)))

        if mine:
            for c in mine:
                row_w = QWidget()
                row_w.setAttribute(Qt.WA_TranslucentBackground, True)
                row = QHBoxLayout(row_w)
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(8)
                nm = _Label(c["name"], size=11, color_key="C_TEXT")
                nm.setMinimumWidth(140)
                row.addWidget(nm)
                row.addWidget(_Label(self._task_brief(c.get("tasks")), size=11,
                                     color_key="C_HINT", wrap=True), 1)
                b = _Btn("解绑", "danger", h=22, pad_x=10)
                b.clicked.connect(lambda _c=False, cc=c: self._unbind_taskacc(cc))
                row.addWidget(b)
                lay.addWidget(row_w)
        elif cands:
            lay.addWidget(_Label("还没绑账号，用上面的下拉框选一个。",
                                 size=11, color_key="C_HINT", wrap=True))
        else:
            lay.addWidget(_Label("没找到一条龙账号，先在 BetterGI 里配好一条龙。",
                                 size=11, color_key="C_HINT", wrap=True))

        cb = getattr(self, "_cb_taskacc", None)
        if cb is None:
            return
        cb.blockSignals(True)
        cb.clear()
        if pool:
            for c, owner in pool:
                cb.addItem(c["name"], c["key"])
            cb.setEnabled(True)
        else:
            cb.addItem("账号都绑完了" if cands else "没有可绑定的自动化账号", "")
            cb.setEnabled(False)
        cb.setCurrentIndex(0)
        cb.blockSignals(False)

    def _on_taskbind_selected(self):
        cb = getattr(self, "_cb_taskacc", None)
        if cb is None:
            return
        key = str(cb.currentData() or "")
        if not key:
            self._tip("没有可绑定的账号，先在下拉框里选一个", "dim")
            return
        for c in getattr(self, "_taskacc_cache", None) or []:
            if str(c["key"]) == key:
                self._bind_taskacc(c)
                return

    def _bind_taskacc(self, cand):
        # 和账号绑定同一张表：一个账号只归一套配置，路由时先查账号这一层
        self._bind_acc(cand)
        self._tip("已将自动化账号 {} 绑到这套配置".format(cand.get("name") or cand.get("key")))

    def _unbind_taskacc(self, cand):
        self._unbind_acc(cand)
        self._tip("已解绑自动化账号 {}".format(cand.get("name") or cand.get("key")))

    def _refresh_taskbind(self):
        self._taskacc_cache = None
        self._build_taskbind_rows()
        self._tip("自动化账号列表已刷新")

    # ============================================ 账号绑定
    def _build_account_card(self, parent_layout):
        card = _Card("账号绑定")
        bl = card.body_layout
        bl.addWidget(_Label(
            "一个账号只归一套配置，未绑定的账号不发消息。",
            size=11, color_key="C_HINT", wrap=True))
        self._lb_acc_hint = _Label("", size=11, color_key="C_TEXT_DIM", wrap=True)
        bl.addWidget(self._lb_acc_hint)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(_Label("选择账号", size=11, color_key="C_TEXT_DIM"))
        self._cb_acc = _Combo()
        self._cb_acc.setMinimumWidth(240)
        row.addWidget(self._cb_acc, 1)
        b_add = _Btn("绑定到本配置", "primary")
        b_add.clicked.connect(self._on_acc_bind_selected)
        row.addWidget(b_add)
        b_ref = _Btn("刷新")
        b_ref.clicked.connect(self._refresh_accounts)
        row.addWidget(b_ref)
        bl.addLayout(row)
        self._account_host = QWidget()
        self._account_host.setAttribute(Qt.WA_TranslucentBackground, True)
        self._account_lay = QVBoxLayout(self._account_host)
        self._account_lay.setContentsMargins(0, 0, 0, 0)
        self._account_lay.setSpacing(2)
        bl.addWidget(self._account_host)
        parent_layout.addWidget(card)

    @staticmethod
    def _load_accounts():
        """账号列表：[{key: ltuid, name: 昵称, region: 国服/国际服}]。

        ltuid 是通知的绑定键，昵称只作展示与旧口径兼容。
        """
        try:
            import gmt_backend as _gbs
        except Exception:
            return []
        out = []
        seen = set()
        for fn in ("list_all_accounts", "list_accounts"):
            f = getattr(_gbs, fn, None)
            if not callable(f):
                continue
            try:
                data = f()
            except TypeError:
                continue
            except Exception:
                continue
            if not isinstance(data, list):
                continue
            for it in data:
                if not isinstance(it, dict):
                    continue
                key = str(it.get("ltuid") or it.get("uid") or "").strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                rg = str(it.get("region") or "").strip().lower()
                out.append({"key": key,
                            "name": str(it.get("name") or "").strip() or key,
                            "region": "国际服" if rg in ("os", "global", "oversea") else
                                      ("国服" if rg in ("cn", "china") else "")})
            if out:
                break
        return out

    def _acc_candidates(self):
        """候选账号 = 通知真正按账号路由的那些账号（签到等账号级任务的执行主体）。

        key 用 ltuid，aliases 同时带 ltuid 与昵称：签到结果按 ltuid 投递、
        少数场景按昵称投递，两种口径都能命中。
        """
        out = []
        for it in self._load_accounts():
            key = it["key"]
            nm = it["name"]
            aliases = [key]
            if nm and nm.lower() != key.lower():
                aliases.append(nm)
            out.append({"key": key, "name": nm, "aliases": aliases,
                        "region": it.get("region") or ""})
        return out

    def _acc_owner(self, cand):
        """这个账号现在归哪套配置（空 = 没绑定）。"""
        acc = self.cfg.get("accounts") or {}
        for a in cand.get("aliases") or [cand.get("key")]:
            v = str(acc.get(a) or "").strip()
            if v:
                return v
            for k, vv in acc.items():
                if str(k).strip().lower() == str(a).strip().lower():
                    v = str(vv or "").strip()
                    if v:
                        return v
        return ""

    def _build_account_rows(self):
        lay = getattr(self, "_account_lay", None)
        if lay is None:
            return
        _clear_layout(lay)
        profiles = self.cfg.get("profiles") or {}
        pname = str((profiles.get(self._cur_pid) or {}).get("name") or self._cur_pid or "")
        cands = self._acc_candidates()
        self._acc_cache = cands
        mine, pool = [], []
        for c in cands:
            owner = self._acc_owner(c)
            if owner == str(self._cur_pid):
                mine.append(c)
            else:
                pool.append((c, owner))
        lb_hint = getattr(self, "_lb_acc_hint", None)
        if lb_hint is not None:
            lb_hint.setText("当前配置：{}　已接 {}/{} 个账号"
                            .format(pname, len(mine), len(cands)))

        if mine:
            for c in mine:
                row_w = QWidget()
                row_w.setAttribute(Qt.WA_TranslucentBackground, True)
                row = QHBoxLayout(row_w)
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(8)
                nm = _Label(c["name"], size=11, color_key="C_TEXT")
                nm.setMinimumWidth(140)
                row.addWidget(nm)
                sub = "ltuid {}".format(c["key"])
                if c.get("region"):
                    sub += "　·　" + c["region"]
                lb = _Label(sub, size=11, color_key="C_HINT")
                lb.setWordWrap(True)
                row.addWidget(lb, 1)
                b = _Btn("解绑", "danger", h=22, pad_x=10)
                b.clicked.connect(lambda _c=False, cc=c: self._unbind_acc(cc))
                row.addWidget(b)
                lay.addWidget(row_w)
        else:
            lay.addWidget(_Label("还没绑账号，用上面的下拉框选一个。",
                                 size=11, color_key="C_HINT", wrap=True))

        cb = getattr(self, "_cb_acc", None)
        if cb is None:
            return
        cb.blockSignals(True)
        cb.clear()
        if pool:
            for c, owner in pool:
                cb.addItem(c["name"], c["key"])
            cb.setEnabled(True)
        else:
            cb.addItem("没有可绑定的账号" if not cands else "账号都绑完了",
                       "")
            cb.setEnabled(False)
        cb.setCurrentIndex(0)
        cb.blockSignals(False)

    def _on_acc_bind_selected(self):
        cb = getattr(self, "_cb_acc", None)
        if cb is None:
            return
        key = str(cb.currentData() or "")
        if not key:
            self._tip("没有可绑定的账号，先在下拉框里选一个", "dim")
            return
        for c in getattr(self, "_acc_cache", None) or []:
            if str(c["key"]) == key:
                self._bind_acc(c)
                return

    def _bind_acc(self, cand):
        acc = self.cfg.get("accounts")
        if not isinstance(acc, dict):
            acc = {}
        aliases = cand.get("aliases") or [cand.get("key")]
        for a in aliases:
            acc.pop(a, None)
        pid = str(self._cur_pid)
        for a in aliases:
            if a:
                acc[a] = pid
        self.cfg["accounts"] = acc
        self._save()
        self._refresh_profile_area()
        self._tip("已将 {} 绑到这套配置".format(cand.get("name") or cand.get("key")))

    def _unbind_acc(self, cand):
        acc = self.cfg.get("accounts")
        if not isinstance(acc, dict):
            return
        pid = str(self._cur_pid)
        for a in cand.get("aliases") or [cand.get("key")]:
            if str(acc.get(a) or "") == pid:
                acc.pop(a, None)
                continue
            for k in list(acc.keys()):
                if str(k).strip().lower() == str(a).strip().lower() and str(acc.get(k) or "") == pid:
                    acc.pop(k, None)
        self.cfg["accounts"] = acc
        self._save()
        self._refresh_profile_area()
        self._tip("已解绑 {}".format(cand.get("name") or cand.get("key")))

    def _refresh_accounts(self):
        self._acc_cache = None
        self._build_account_rows()
        self._tip("账号列表已刷新")

    def _count_bound(self):
        n = 0
        for c in getattr(self, "_acc_cache", None) or []:
            if self._acc_owner(c) == str(self._cur_pid):
                n += 1
        return n

    # ============================================ 全局设置
    def _build_global_card(self, parent_layout):
        self._card_global = _Card("全局设置")
        self._global_host = QWidget()
        self._global_host.setAttribute(Qt.WA_TranslucentBackground, True)
        self._global_lay = QVBoxLayout(self._global_host)
        self._global_lay.setContentsMargins(0, 0, 0, 0)
        self._global_lay.setSpacing(6)
        self._card_global.body_layout.addWidget(self._global_host)
        parent_layout.addWidget(self._card_global)
        self._build_global_rows()

    def _build_global_rows(self):
        _clear_layout(self._global_lay)
        profiles = self.cfg.get("profiles") or {}
        # 默认配置
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(_Label("无账号归属的消息使用", size=11, color_key="C_TEXT_DIM"))
        cb = _Combo()
        cb.setMinimumWidth(160)
        for pid, p in profiles.items():
            cb.addItem(str(p.get("name") or pid), pid)
        idx = cb.findData(str(self.cfg.get("default_profile") or "default"))
        cb.setCurrentIndex(idx if idx >= 0 else 0)
        _on_index(cb, self._on_default_profile_changed)
        row1.addWidget(cb)
        row1.addStretch(1)
        self._global_lay.addLayout(row1)

        # 静音时段
        q = self.cfg.get("quiet") or {}
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        sw = _Switch(bool(q.get("enabled")))
        sw.toggled.connect(self._on_quiet_toggle)
        row2.addWidget(sw)
        row2.addWidget(_Label("静音时段", size=11, color_key="C_TEXT_DIM"))
        ed1 = _Input(str(q.get("start") or "23:00"))
        ed1.setFixedWidth(70)
        ed1.editingFinished.connect(lambda: self._on_quiet_time("start", ed1.text()))
        row2.addWidget(ed1)
        row2.addWidget(_Label("至", size=11, color_key="C_HINT"))
        ed2 = _Input(str(q.get("end") or "07:00"))
        ed2.setFixedWidth(70)
        ed2.editingFinished.connect(lambda: self._on_quiet_time("end", ed2.text()))
        row2.addWidget(ed2)
        row2.addWidget(_Label("（加急照发）", size=11, color_key="C_HINT"))
        row2.addStretch(1)
        self._global_lay.addLayout(row2)

        # 去重窗口
        row3 = QHBoxLayout()
        row3.setSpacing(8)
        row3.addWidget(_Label("同类事件去重窗口", size=11, color_key="C_TEXT_DIM"))
        ed3 = _Input(str(int(self.cfg.get("dedup_window") or 60)))
        ed3.setFixedWidth(70)
        ed3.editingFinished.connect(lambda: self._on_dedup(ed3.text()))
        row3.addWidget(ed3)
        row3.addWidget(_Label("秒内同账号同事件只发一条", size=11,
                              color_key="C_HINT"))
        row3.addStretch(1)
        self._global_lay.addLayout(row3)

        # 合并发送：一轮动作攒成一条
        row3b = QHBoxLayout()
        row3b.setSpacing(8)
        sw3 = _Switch(bool(self.cfg.get("digest_enabled", True)))
        sw3.toggled.connect(self._on_digest_toggle)
        row3b.addWidget(sw3)
        row3b.addWidget(_Label("合并发送", size=11, color_key="C_TEXT_DIM"))
        ed3b = _Input(str(int(self.cfg.get("digest_window") or 90)))
        ed3b.setFixedWidth(70)
        ed3b.editingFinished.connect(lambda: self._on_digest_window(ed3b.text()))
        row3b.addWidget(ed3b)
        row3b.addWidget(_Label(
            "秒内无新消息就合并发送；异常与加急立即发",
            size=11, color_key="C_HINT"))
        row3b.addStretch(1)
        self._global_lay.addLayout(row3b)

        # BetterGI 只发我自己
        row4 = QHBoxLayout()
        row4.setSpacing(8)
        sw2 = _Switch(bool(self.cfg.get("bg_fail_self_only", True)))
        sw2.toggled.connect(self._on_bg_self_only)
        row4.addWidget(sw2)
        row4.addWidget(_Label("BetterGI 异常只发给我自己", size=11, color_key="C_TEXT_DIM"))
        row4.addWidget(_Label("（默认不外发）",
                              size=11, color_key="C_HINT"))
        row4.addStretch(1)
        self._global_lay.addLayout(row4)

    def _refresh_global_area(self):
        self._build_global_rows()

    def _on_default_profile_changed(self, _i):
        cb = self.sender()
        pid = cb.currentData() if cb is not None else None
        if not pid:
            return
        self.cfg["default_profile"] = str(pid)
        self._save()
        self._refresh_profile_area()
        self._tip("默认配置已切换")

    def _on_quiet_toggle(self, on):
        q = self.cfg.setdefault("quiet", {})
        q["enabled"] = bool(on)
        self._save()

    def _on_quiet_time(self, which, text):
        s = str(text or "").strip().replace("：", ":")
        parts = s.split(":")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            self._tip("时间格式要写成 HH:MM", "error")
            self._refresh_global_area()
            return
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h < 24 and 0 <= m < 60):
            self._tip("时间超出范围", "error")
            self._refresh_global_area()
            return
        q = self.cfg.setdefault("quiet", {})
        q[which] = "{:02d}:{:02d}".format(h, m)
        self._save()
        self._refresh_global_area()

    def _on_dedup(self, text):
        try:
            v = int(str(text).strip())
        except ValueError:
            self._refresh_global_area()
            return
        self.cfg["dedup_window"] = max(0, min(3600, v))
        self._save()
        self._refresh_global_area()
    def _on_digest_toggle(self, on):
        self.cfg["digest_enabled"] = bool(on)
        self._save()
        self._refresh_global_area()

    def _on_digest_window(self, text):
        try:
            v = int(str(text).strip())
        except ValueError:
            self._refresh_global_area()
            return
        self.cfg["digest_window"] = max(5, min(3600, v))
        self._save()
        self._refresh_global_area()


    def _on_bg_self_only(self, on):
        self.cfg["bg_fail_self_only"] = bool(on)
        self._save()

    # ============================================ 发送记录
    def _build_log_card(self, parent_layout):
        card = _Card("发送记录")
        top = QHBoxLayout()
        top.addWidget(_Label("最近 200 条，仅存本机", size=11, color_key="C_HINT"))
        top.addStretch(1)
        b = _Btn("清空")
        b.clicked.connect(self._on_clear_log)
        top.addWidget(b)
        card.body_layout.addLayout(top)
        self._log_host = QWidget()
        # 记录区容器必须自填一层不透明底色（与卡片底色 C_LOG 同色，视觉无变化）。
        # 原因：QScrollArea 滚动默认「复用已画好的像素 + 只补画新露出的窄条」，
        # 容器与视口若全透明，新露出的窄条不会被清屏，上一次滚动留下的字迹会叠到
        # 新位置上，表现为越往下滚叠得越多——几何全对，只有画面糊。
        self._log_host.setAutoFillBackground(True)
        _lp = self._log_host.palette()
        _lp.setColor(QPalette.Window, QColor(_tk()['C_LOG']))
        self._log_host.setPalette(_lp)
        self._log_lay = QVBoxLayout(self._log_host)
        self._log_lay.setContentsMargins(0, 0, 0, 0)
        # 容器高度交给布局自己算：每条记录定了高之后，布局把容器的 minimumSize
        # 顶到内容总高，滚动区里的内容就永远装得下。手动按行高累加总差几像素，
        # 最后一条会被滚动区下沿切掉一截。
        self._log_lay.setSizeConstraint(QLayout.SetMinimumSize)
        # 条间距拉开：正文折行多行时，间距过小会让相邻两条记录糊成一片、看起来像字压字
        self._log_lay.setSpacing(10)
        # 记录区限高 + 内部滚动：条数再多也不把整页撑长，滚到尽头时滚轮继续交给外层页面
        self._log_scroll = _LogScrollArea()
        self._log_scroll.setWidgetResizable(True)
        self._log_scroll.setFrameShape(QFrame.NoFrame)
        self._log_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._log_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._log_scroll.viewport().setAutoFillBackground(False)
        # 强制整视口重绘：避免滚动时复用上屏旧像素，配合容器的自填底色彻底消除残影
        try:
            self._log_scroll.setViewportUpdateMode(QScrollArea.FullViewportUpdate)
        except Exception:
            pass
        self._log_scroll.setAttribute(Qt.WA_TranslucentBackground, True)
        self._log_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}")
        self._log_scroll.setWidget(self._log_host)
        # 页面宽度一变，折行标签需要的行高就变；挂到 viewport 的 resize 上重算，
        # 否则窄窗口下老的最小高度不够，文字会压到下一行上。
        try:
            self._log_scroll.viewport().installEventFilter(self)
        except Exception:
            pass
        card.body_layout.addWidget(self._log_scroll)
        parent_layout.addWidget(card)
        self._refresh_log()

    # 发送记录区最大高度（超出后内部滚动）
    _LOG_MAX_H = 240
    _LOG_MIN_H = 72

    def _fit_log_height(self):
        """按记录条数自适应高度，封顶 _LOG_MAX_H，超出部分靠内部滚动。"""
        h = 0
        try:
            self._log_lay.activate()
            h = int(self._log_lay.sizeHint().height() or 0)
        except Exception:
            h = 0
        try:
            rows = int(self._log_lay.count())
        except Exception:
            rows = 0
        # 刚插完控件时布局尺寸还没定型，先按行数兜底估一个，避免高度塌到最小值
        _gap = max(1, int(self._log_lay.spacing()))
        if rows > 0 and h < rows * (18 + _gap):
            h = rows * (18 + _gap)
        # 折行标签的真实高度由 _fix_log_heights 累计顶到容器最小高度上，
        # 布局 sizeHint 有时仍按单行估——这里取两者较大值，避免记录区高度偏小
        # 把行挤扁（挤扁的表现就是文字上下压在一起）。
        try:
            h = max(h, int(self._log_host.minimumHeight() or 0))
        except Exception:
            pass
        # 记录只有一两行时按内容高度收窄，条数多时封顶后内部滚动
        h = max(self._LOG_MIN_H, min(self._LOG_MAX_H, h))
        try:
            self._log_scroll.setFixedHeight(h)
        except Exception:
            pass

    def _refresh_log(self):
        _clear_layout(self._log_lay)
        self._log_lbs = []
        log = self.cfg.get("log")
        if not isinstance(log, list) or not log:
            hint = _Label("暂无记录，配好渠道点「测试」验证。", size=11,
                          color_key="C_HINT", wrap=True)
            self._log_lay.addWidget(hint)
            self._log_lbs.append(hint)
            try:
                self._log_host.setMinimumHeight(0)
            except Exception:
                pass
            # 提示标签也得走一遍定高：折行标签不定高时，布局的 SetMinimumSize
            # 会拿它按单字宽算出的虚高当最小值，记录区被撑成一大块空白。
            self._log_fix_pass = 0
            self._fix_log_heights()
            self._fit_log_height()
            return
        for ent in list(reversed(log))[:20]:
            ts = ent.get("ts") or 0
            try:
                when = datetime.datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M:%S")
            except (ValueError, OSError):
                when = ""
            ok = bool(ent.get("ok"))
            row = QHBoxLayout()
            row.setSpacing(self._LOG_GAP)
            # 三列一律顶对齐：时间/状态默认是垂直居中，会在行内往下偏一个行距，
            # 和从行顶开始折行的正文错开半行，看上去就像两排字互相穿插。
            t_lb = _Label(when, size=11, color_key="C_HINT")
            t_lb.setFixedWidth(self._LOG_TIME_W)
            t_lb.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            row.addWidget(t_lb)
            mark = _Label("成功" if ok else "失败", size=11,
                          color_key="C_ADD" if ok else "C_DEL")
            mark.setFixedWidth(self._LOG_MARK_W)
            mark.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            row.addWidget(mark)
            # 时间/状态也套同一份带行距的富文本：正文首行在自己的行框里是垂直
            # 居中的，比纯文本标签的顶边低三四个像素，三列直接顶对齐会让时间和
            # 状态比正文高出一截，看着像两排字错开。
            for _cell, _ctxt in ((t_lb, when), (mark, "成功" if ok else "失败")):
                _cell.setTextFormat(Qt.RichText)
                _cell.setText(self._log_row_html(_ctxt))
            txt = str(ent.get("text") or "")
            detail = str(ent.get("detail") or "")
            if detail:
                txt = "{}　（{}）".format(txt, detail)
            lb = _Label("", size=11, color_key="C_TEXT_DIM", wrap=True)
            sp = lb.sizePolicy()
            sp.setHorizontalPolicy(QSizePolicy.Expanding)
            sp.setVerticalPolicy(QSizePolicy.Minimum)
            lb.setSizePolicy(sp)
            lb.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            # 正文走富文本，用 line-height 把折行后的行距拉开：纯文本下 QLabel
            # 的行距就是字体行高（11px 字配 ~14px 行距），一折成三四行上下两行
            # 几乎贴死，视觉上糊成一片。纯文本格式没有调行距的手段。
            lb.setTextFormat(Qt.RichText)
            lb.setText(self._log_row_html(txt))
            lb.setProperty("log_text", txt)
            row.addWidget(lb, 1)
            row.setContentsMargins(0, 2, 0, 2)
            # 直接把行布局挂到记录布局上：中间再包一层 QWidget 会断掉
            # heightForWidth 传播，折行标签会被压成单行高度、文字压到下一行上。
            self._log_lay.addLayout(row)
            self._log_lbs.append(lb)
        self._log_fix_pass = 0
        self._fix_log_heights()
        self._fit_log_height()

    # 正文行距倍数：Qt 把 line-height 百分比算在字体默认行高（11px 字约 14px）
    # 之上，170% 出来是 23.8px 行距，比条间距还大，多行正文自己把自己排得比
    # 相邻两条记录还疏，视觉上分不清哪行属于哪条；130% 约 18.2px，行间留
    # 4px 空隙，既分得清行又不至于把记录块撑散。
    _LOG_LINE_HEIGHT = 130
    # 三列固定宽 + 列间距：时间列要能完整放下 "%m-%d %H:%M:%S"（14 字符）。
    # 96px 时时间末尾紧贴状态列，红色「失败」会像粘在时间上；一并把列间距
    # 从 8 提到 12，让三列之间留出清楚的空白。
    _LOG_TIME_W = 112
    _LOG_MARK_W = 30
    _LOG_GAP = 12

    def _log_row_html(self, text):
        """把一条记录的正文包成带行距的富文本（原文做 HTML 转义，不做解释）。"""
        try:
            esc = html.escape(str(text or ""))
        except Exception:
            esc = str(text or "")
        esc = esc.replace("\n", "<br/>")
        return ('<div style="margin:0; line-height:%d%%;">%s</div>'
                % (int(self._LOG_LINE_HEIGHT), esc))

    def _log_text_width(self):
        """记录行内文本标签的可用宽度。

        主程序 _install_overlay_scrollbars 会给本记录区 viewport 的右缘留一条
        悬浮滚动条槽位（contentsMargins 右 9px），该槽位浮在内容之上——文本区
        不让出这段宽度，滚动条就压在行尾文字上；同时视口宽本身也不能直接当
        文本宽用（还要扣掉 96 时间列 + 34 状态列 + 行间距）。两处一起扣。
        """
        avail = 0
        try:
            vp = self._log_scroll.viewport()
            m = vp.contentsMargins()
            pad = max(0, int(m.right())) + 2
            if int(self._log_lay.contentsMargins().right()) != pad:
                self._log_lay.setContentsMargins(0, 0, pad, 0)
            avail = (int(vp.width()) - int(m.left()) - pad
                     - self._LOG_TIME_W - self._LOG_MARK_W - self._LOG_GAP * 2)
        except Exception:
            avail = 0
        return avail

    def _wrap_need(self, lb, w):
        """标签在宽度 w 下折行后需要的控件高度（含自身 contentsMargins）。

        正文是带行距的富文本，这时不能再拿 QLabel.heightForWidth 当准：它对富
        文本返回的是内部 QTextDocument 上一次排版的结果，控件宽度变了它不会跟
        着重排，量出来的高度和真正画出来的行数对不上——行数一多就差出几十像素，
        下面的行就被压上来。富文本改用 QTextDocument 按 w 自己排一遍取高度。
        """
        h = 0
        txt = lb.property("log_text")
        plain = None if txt is not None else (lb.text() or "")
        if txt is not None or plain:
            doc = None
            try:
                doc = QTextDocument()
                doc.setDocumentMargin(0)
                doc.setDefaultFont(lb.font())
                if txt is not None:
                    doc.setHtml(self._log_row_html(txt))
                else:
                    # 纯文本标签（空记录提示）也走同一条路：QLabel 被定过高度以后
                    # heightForWidth 会一直吐那个固定值，拿它当基准就再也改不回来。
                    doc.setPlainText(plain)
                doc.setTextWidth(max(1, int(w)))
                h = int(math.ceil(doc.size().height()))
            except Exception:
                h = 0
            finally:
                if doc is not None:
                    try:
                        doc.deleteLater()
                    except Exception:
                        pass
        if h <= 0:
            try:
                h = int(lb.heightForWidth(int(w)) or 0)
            except Exception:
                h = 0
        if h <= 0:
            try:
                h = int(lb.fontMetrics().lineSpacing())
            except Exception:
                h = 0
        if h <= 0:
            return 0
        extra = 1
        try:
            m = lb.contentsMargins()
            extra += max(0, int(m.top())) + max(0, int(m.bottom()))
        except Exception:
            pass
        return h + extra

    def _fix_log_heights(self):
        """按折行后的真实高度抬高每条记录，并把记录容器撑到该有的高度。

        原先只按视口宽倒推一个估算宽度再叫 heightForWidth：估算宽比标签实际
        可用宽偏大时行数算少，标签被压成单行高度、文字压到下一行上；容器高度
        不够时整块行还会被挤扁。这里改成优先用标签自己的真实宽度量高度，
        最后再按累计高度把记录容器的最小高度顶起来。
        """
        lbs = [lb for lb in (getattr(self, "_log_lbs", None) or []) if lb is not None]
        if not lbs:
            return
        avail = self._log_text_width()
        total = 0
        changed = 0
        for lb in lbs:
            w = int(lb.width() or 0)
            if lb.property("log_text") is None:
                # 空记录提示是整行通栏标签，可用宽就是视口宽，别再扣时间/状态两列；
                # 折行标签的 minimumSizeHint 是按"最窄也就一个字"估的，一逗留不
                # 定高，布局的 SetMinimumSize 会把这个虚高当成下限，记录区被撑出
                # 一大片空白。
                try:
                    w = max(120, int(self._log_scroll.viewport().width())
                            - int(self._log_lay.contentsMargins().right()) - 4)
                except Exception:
                    w = 0
            if w <= 60:
                # 首轮还没布局完先按视口倒推，resize 后会再校正；视口还没成形
                # 时倒推出来可能是负数，兜一个合理下限，否则这一轮整块跳过、
                # 容器最小高度不设，行被压扁后文字就叠在一起了。
                w = max(160, int(avail))
            if w <= 0:
                continue
            need = self._wrap_need(lb, w)
            # 定高而不是只抬最小高度：正文字段是行内最高的元素，行高实际上就由
            # 它决定。只设 minimumHeight 时，行布局仍可能按别的尺寸提示把它压回
            # 去，压回去的那几像素就是文字越界压到下一行的部分。
            if need > 0 and int(lb.maximumHeight()) != need:
                lb.setFixedHeight(need)
                changed += 1
            total += max(need, 14) + 4      # 内容高 + 行上下 contentsMargins(2,2)
        if total > 0:
            # 行间距按布局实际 spacing 累计，否则条间距拉开后最后一条会被裁掉
            total += max(0, len(lbs) - 1) * max(1, int(self._log_lay.spacing()))   # 行间距 1
            need_h = total + 2
            # 体积交给布局的 SetMinimumSize 约束去定（见 _build_log_card）：
            # 这里只把每行高度量准并 activate 一次，让约束立刻生效。
            try:
                self._log_lay.activate()
                cur = int(self._log_host.minimumHeight() or 0)
                if cur < need_h:
                    # 约束算出的小于逐条累计时，兜一手，避免容器比内容矮
                    self._log_host.setMinimumHeight(need_h)
                    changed += 1
            except Exception:
                pass
        # 行高是先量宽度再定高度，而布局要到下一轮事件循环才把新宽度分给标签：
        # 一次算完就停在旧宽度的高度上，窄窗时行高偏小、文字压到下一行。
        # 有改动时挂一次延迟重算，最多三轮即可收敛。
        if changed > 0 and int(getattr(self, "_log_fix_pass", 0) or 0) < 3:
            self._log_fix_pass = int(getattr(self, "_log_fix_pass", 0) or 0) + 1
            QTimer.singleShot(0, self._relayout_log)
        else:
            self._log_fix_pass = 0

    def _relayout_log(self):
        """窗口尺寸变化后重算记录行高（折行行数变了，最小高度得跟着变）。"""
        self._fix_log_heights()
        self._fit_log_height()
        self._diag_log_geom()

    def _diag_log_geom(self):
        """临时诊断：把记录区实际几何写盘（仅 APK_LOG_DIAG=1 时生效）。"""
        try:
            if os.environ.get("APK_LOG_DIAG") != "1":
                return
            import tempfile
            vp = self._log_scroll.viewport()
            lines = ["--- pass=%s host_h=%s host_min=%s vp=%sx%s scroll_h=%s" % (
                getattr(self, "_log_fix_pass", "?"),
                self._log_host.height(), self._log_host.minimumHeight(),
                vp.width(), vp.height(), self._log_scroll.height())]
            prev_bottom = None
            for i, lb in enumerate(getattr(self, "_log_lbs", []) or []):
                if lb is None:
                    continue
                tl = lb.mapTo(self._log_host, lb.rect().topLeft())
                y = tl.y()
                over = "" if prev_bottom is None or y >= prev_bottom else \
                    " OVERLAP=%d" % (prev_bottom - y)
                prev_bottom = y + lb.height()
                lines.append("  row%d x=%d y=%d w=%d h=%d hfw=%d maxH=%d%s" % (
                    i, tl.x(), y, lb.width(), lb.height(),
                    lb.heightForWidth(max(1, lb.width())), lb.maximumHeight(), over))
            lines.append("  lay.min=%s spacing=%s items=%d" % (
                self._log_lay.minimumSize(), self._log_lay.spacing(),
                self._log_lay.count()))
            p = os.path.join(tempfile.gettempdir(), "apk_log_diag.txt")
            with open(p, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception:
            pass

    def eventFilter(self, obj, ev):
        try:
            scroll = getattr(self, "_log_scroll", None)
            if scroll is not None and obj is scroll.viewport():
                if ev.type() in (QEvent.Resize, QEvent.Show):
                    QTimer.singleShot(0, self._relayout_log)
        except Exception:
            pass
        return super().eventFilter(obj, ev)

    def _on_clear_log(self):
        self.cfg["log"] = []
        self._save()
        self._refresh_log()
        self._tip("发送记录已清空")

    # ============================================ 公共
    def _on_enabled(self, on):
        self.cfg["enabled"] = bool(on)
        self._save()
        self._tip("通知已开启" if on else "通知已关闭（不会发送任何消息）", "dim")

    def _save(self):
        try:
            # 界面这份 cfg 可能早于最近一次发送，写盘时把磁盘上的发送记录合回来
            saved = self._store.save(self.cfg, merge=("log",))
            if isinstance(saved, dict):
                self.cfg = saved
            return True
        except Exception:
            traceback.print_exc()
            self._tip("保存失败，检查数据目录权限", "error")
            return False

    def refresh_theme(self):
        """主程序切主题时回调：按新色板原地重刷，不重建布局。

        原实现 `_clear_layout` + `_build()` 整页重建：一是重建期间页面空白，
        二是所有输入框里未保存的内容与发送记录的滚动位置全部丢失，三是主程序
        的 retheme 缓存仍指向旧控件。切主题只是换色，不该重建结构。
        """
        _TK_CACHE['dark'] = None
        _TK_CACHE['tokens'] = None
        _tk()  # 先按当前主题重建 token 快照，后面各控件才能取到新色
        for w in self.findChildren(QWidget):
            if w is self:
                continue
            # 只刷本页自绘图元；主程序控件（Switch/CheckBox/cbtn/下拉等）
            # 由 ThemeManager 的 palette 下发统一处理，避免两套口径打架
            if type(w).__module__ != __name__:
                continue
            fn = getattr(w, 'refresh_theme', None)
            if not callable(fn):
                continue
            try:
                fn()
            except Exception:
                traceback.print_exc()
        # 发送记录区宿主容器是 palette 定色（滚动残影修复配套），单独重设
        host = getattr(self, '_log_host', None)
        if host is not None:
            t = _tk()
            pal = host.palette()
            pal.setColor(QPalette.Window, QColor(t['C_LOG']))
            pal.setColor(QPalette.Base, QColor(t['C_LOG']))
            pal.setColor(QPalette.WindowText, QColor(t['C_TEXT']))
            host.setPalette(pal)
        self.update()


def QApplication_force_process():
    """测试发送时把「正在发送」提示先画出来，别让界面看起来卡住。"""
    try:
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
    except Exception:
        pass


def create_page(parent=None):
    try:
        page = NotifyPage(parent)
        page._refresh_profile_combo()
        page._refresh_profile_area()
        page._refresh_global_area()
        return page
    except Exception as e:  # pragma: no cover
        traceback.print_exc()
        w = QWidget(parent)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(16, 16, 16, 16)
        lb = QLabel("通知页加载失败：{}".format(e), w)
        lb.setWordWrap(True)
        lay.addWidget(lb)
        return w
