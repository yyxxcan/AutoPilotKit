# -*- coding: utf-8 -*-
"""项目风格弹窗外壳（供独立窗口/WebView 弹窗复用）。

解决的问题：
  1) Windows 原生标题栏属非客户区，QSS 完全改不到，深色主题下就是一条白带；
     这里统一去边框，用自绘深色标题条代替（可拖动、可双击最大化、带关闭按钮）。
  2) 独立模块里的弹窗（如 webview_login / webview_checkin）没有主窗口那套
     按钮 QSS，字体/底色/圆角与项目其它弹窗不一致；这里给出与 main.py
     DlgOK / DlgCancel 同款的主色按钮与次级按钮。

色值来源：main.py 的 _DARK_PALETTE / _LIGHT_PALETTE（此处复制一份只读快照，
避免 import main 造成的循环依赖与主程序副作用）。主题判定优先读已加载的
main 模块的 _THEME_DARK，其次读 ThemeManager 当前主题，最后按调色板亮度兜底。
"""
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout,
                               QLabel, QPushButton, QVBoxLayout, QWidget)

_DARK = {
    "C_TOP": "#2C2C2C", "C_MAIN": "#3B3B3B", "C_ACC": "#5A5A5A",
    "C_LINE": "#7A7A7A", "C_TEXT": "#FFFFFF", "C_TEXT_DIM": "#B0B0B0",
    "C_EDIT": "#4299FF", "C_EDIT_H": "#5AA8FF", "C_EDIT_P": "#3B87E8",
    "C_DLG_H": "#6A6A6A", "C_BTN_P": "#696E73",
    "C_CLOSE_R": "#E81123", "C_HINT": "#9E9E9E",
    "C_DIS_BG": "#444444", "C_DIS_T": "#9E9E9E",
    "C_LOGIN_BG": "#2A2A2A", "C_LOGIN_TEXT": "#C8C8C8",
}

_LIGHT = {
    "C_TOP": "#F4F5F7", "C_MAIN": "#FFFFFF", "C_ACC": "#FAFBFC",
    "C_LINE": "#E4E7ED", "C_TEXT": "#303133", "C_TEXT_DIM": "#4D5464",
    "C_EDIT": "#409EFF", "C_EDIT_H": "#66B1FF", "C_EDIT_P": "#2E86E6",
    "C_DLG_H": "#F6F7F9", "C_BTN_P": "#E7EAEE",
    "C_CLOSE_R": "#E81123", "C_HINT": "#5A6270",
    "C_DIS_BG": "#F2F3F5", "C_DIS_T": "#8A92A0",
    "C_LOGIN_BG": "#FFFFFF", "C_LOGIN_TEXT": "#2A2F3A",
}


def is_dark() -> bool:
    """当前主题是否深色：跟随主程序，取不到时按调色板亮度兜底（默认深色）。"""
    mod = sys.modules.get("main")
    # 只从已加载的 main 里取 ThemeManager，绝不主动 import main（那会跑 3.5 万行主程序）
    tm = getattr(mod, "ThemeManager", None)
    if tm is not None:
        try:
            theme = getattr(tm.instance(), "_theme", "")
            if theme in ("dark", "light"):
                return theme == "dark"
        except Exception:
            pass
    flag = getattr(mod, "_THEME_DARK", None)
    if isinstance(flag, bool):
        return flag
    try:
        col = QApplication.palette().window().color()
        return (col.red() + col.green() + col.blue()) / 3 < 128
    except Exception:
        return True


def tokens() -> dict:
    """当前主题下的色值快照（键名与 main.py 的 C_* 常量同名）。"""
    return dict(_DARK if is_dark() else _LIGHT)


def _shell_qss(t: dict) -> str:
    return f"""
QFrame#ApkDlgRoot {{ background-color: {t['C_MAIN']}; border: 1px solid {t['C_TOP']}; }}
QWidget#ApkDlgBar {{ background-color: {t['C_TOP']}; }}
QFrame#ApkDlgSep {{ background-color: {t['C_LINE']}; }}
QLabel#ApkDlgTitle {{ background: transparent; color: {t['C_TEXT']};
                      font-size: 13px; font-weight: bold; }}
QLabel#ApkDlgHint {{ background: transparent; color: {t['C_LOGIN_TEXT']};
                     font-size: 11px; }}
QLabel#ApkDlgStatus {{ background: transparent; color: {t['C_HINT']}; font-size: 11px; }}
QWidget#ApkDlgHintBox {{ background-color: {t['C_LOGIN_BG']};
                         border-left: 3px solid {t['C_EDIT']}; }}
QPushButton#ApkDlgClose {{ background: transparent; border: none; color: {t['C_TEXT_DIM']};
                           font-size: 13px; padding: 0px; }}
QPushButton#ApkDlgClose:hover {{ background-color: {t['C_CLOSE_R']}; color: #FFFFFF; }}
QPushButton#ApkDlgOK {{ background-color: {t['C_EDIT']}; color: #FFFFFF; border: none;
                        border-radius: 4px; padding: 6px 20px; font-size: 12px; }}
QPushButton#ApkDlgOK:hover {{ background-color: {t['C_EDIT_H']}; }}
QPushButton#ApkDlgOK:pressed {{ background-color: {t['C_EDIT_P']}; }}
QPushButton#ApkDlgOK:disabled {{ background-color: {t['C_DIS_BG']}; color: {t['C_DIS_T']}; }}
QPushButton#ApkDlgSub {{ background-color: {t['C_ACC']}; color: {t['C_TEXT']}; border: none;
                         border-radius: 4px; padding: 6px 16px; font-size: 12px; }}
QPushButton#ApkDlgSub:hover {{ background-color: {t['C_DLG_H']}; }}
QPushButton#ApkDlgSub:pressed {{ background-color: {t['C_BTN_P']}; }}
QPushButton#ApkDlgSub:disabled {{ background-color: {t['C_DIS_BG']}; color: {t['C_DIS_T']}; }}
"""


class _TitleBar(QWidget):
    """自绘标题条：标题 + 关闭按钮，支持拖动整窗、双击最大化/还原。"""

    H = 30

    def __init__(self, dlg: QDialog, title: str, closable: bool = True):
        super().__init__(dlg)
        self._dlg = dlg
        self.setObjectName("ApkDlgBar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(self.H)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 0, 0)
        lay.setSpacing(0)
        self.title = QLabel(title, self)
        self.title.setObjectName("ApkDlgTitle")
        lay.addWidget(self.title)
        lay.addStretch(1)
        if closable:
            btn = QPushButton("✕", self)
            btn.setObjectName("ApkDlgClose")
            btn.setFixedSize(38, self.H)
            btn.setCursor(Qt.ArrowCursor)
            btn.clicked.connect(dlg.reject)
            lay.addWidget(btn)

    def set_title(self, text: str) -> None:
        self.title.setText(str(text or ""))

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            try:
                wh = self.window().windowHandle()
                if wh is not None:
                    wh.startSystemMove()
                    return
            except Exception:
                pass
        super().mousePressEvent(e)

    def mouseDoubleClickEvent(self, e):
        # 无边框下双击标题条在最大化/还原之间切换（网页弹窗看长页面时有用）
        w = self.window()
        if w.isMaximized():
            w.showNormal()
        else:
            w.showMaximized()
        e.accept()


class DlgShell:
    """把普通 QDialog 改造成项目风格：深色自绘标题条 + 内容区 + 底栏按钮。

    用法：
        shell = DlgShell(dlg, "标题", hint="顶部提示")
        shell.body.addWidget(view, 1)          # 内容往 body 里加
        btn = shell.add_button("完成", primary=True)
        shell.set_status("已读取 3 个 Cookie")
    """

    def __init__(self, dlg: QDialog, title: str = "", hint: str = "",
                 closable: bool = True):
        self.dlg = dlg
        self.t = tokens()
        dlg.setWindowTitle(title)
        dlg.setWindowFlag(Qt.FramelessWindowHint, True)
        dlg.setStyleSheet(_shell_qss(self.t))

        outer = QVBoxLayout(dlg)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        root = QFrame(dlg)
        root.setObjectName("ApkDlgRoot")
        outer.addWidget(root)
        col = QVBoxLayout(root)
        col.setContentsMargins(1, 1, 1, 1)
        col.setSpacing(0)

        self.titlebar = _TitleBar(dlg, title, closable)
        col.addWidget(self.titlebar)
        sep = QFrame(root)
        sep.setObjectName("ApkDlgSep")
        sep.setFixedHeight(1)
        col.addWidget(sep)

        self._hint = None
        if hint:
            box = QWidget(root)
            box.setObjectName("ApkDlgHintBox")
            box.setAttribute(Qt.WA_StyledBackground, True)
            hl = QHBoxLayout(box)
            hl.setContentsMargins(10, 7, 12, 7)
            hl.setSpacing(0)
            self._hint = QLabel(str(hint), box)
            self._hint.setObjectName("ApkDlgHint")
            self._hint.setWordWrap(True)
            hl.addWidget(self._hint, 1)
            col.addWidget(box)

        self.body = QVBoxLayout()
        self.body.setContentsMargins(12, 10, 12, 8)
        self.body.setSpacing(8)
        col.addLayout(self.body, 1)

        bar = QHBoxLayout()
        bar.setContentsMargins(12, 0, 12, 10)
        bar.setSpacing(8)
        self.status = QLabel("", root)
        self.status.setObjectName("ApkDlgStatus")
        bar.addWidget(self.status, 1)
        self._buttons = QHBoxLayout()
        self._buttons.setContentsMargins(0, 0, 0, 0)
        self._buttons.setSpacing(8)
        bar.addLayout(self._buttons)
        col.addLayout(bar)

    # ---- 对外接口 ----
    def set_title(self, text: str) -> None:
        self.titlebar.set_title(text)

    def set_hint(self, text: str) -> None:
        if self._hint is not None:
            self._hint.setText(str(text or ""))

    def set_status(self, text: str) -> None:
        self.status.setText(str(text or ""))

    def add_button(self, text: str, primary: bool = False) -> QPushButton:
        btn = QPushButton(str(text), self.dlg)
        btn.setObjectName("ApkDlgOK" if primary else "ApkDlgSub")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setMinimumHeight(28)
        self._buttons.addWidget(btn)
        return btn
