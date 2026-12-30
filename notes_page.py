# -*- coding: utf-8 -*-
"""便签页（独立模块，零 QSS 自绘，主题跟随主程序）。

一屏把所有账号的便签以卡片形式展示：原粹树脂、每日委托、洞天宝钱、派遣、
参量质变仪。数据只来自便签接口的结构化结果，页面本身不拼接口地址。

数据来源两条，互不冲突：
1. 主程序 NotesWorker 每轮轮询后通过 note_updated 信号推过来（自动刷新）；
2. 本页「刷新全部」或首次进入时的自取（后台线程拉一次，不阻塞界面）。

倒计时全部按快照时间戳在本地推算，不做额外请求。
"""

import hashlib
import json
import os
import sys
import threading
import time
import urllib.request
from datetime import datetime

from PySide6.QtCore import Qt, QRect, QRectF, QSize, QTimer, QObject, Signal, QPoint
from PySide6.QtGui import (QColor, QPixmap, QPainter, QPainterPath, QPen,
                           QBrush, QFont)
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QScrollArea, QLayout,
    QSizePolicy, QApplication,
)

# ---------------------------------------------------------------------------
# 主题取值：与 game_launch_page / notify_page 同一套口径
# 只读主程序已加载模块里的模块级色常量，绝不 import main
# ---------------------------------------------------------------------------
_TOKEN_KEYS = (
    "C_TOP", "C_MAIN", "C_ACC", "C_SIDE", "C_LINE", "C_LOG",
    "C_TEXT", "C_TEXT_DIM", "C_HINT", "C_EDIT", "C_ADD", "C_DEL",
    "C_INPUT", "C_INPUT_H", "C_DIS_BG", "C_DIS_T", "C_BTN_H", "C_ITEM_H",
)

_FALLBACK_DARK = {
    "C_TOP": "#2C2C2C", "C_MAIN": "#3B3B3B", "C_ACC": "#5A5A5A",
    "C_SIDE": "#2C2C2C", "C_LINE": "#7A7A7A", "C_LOG": "#5A5A5A",
    "C_TEXT": "#FFFFFF", "C_TEXT_DIM": "#B0B0B0", "C_HINT": "#9E9E9E",
    "C_EDIT": "#4299FF", "C_ADD": "#4299FF", "C_DEL": "#F56C6C",
    "C_INPUT": "#646464", "C_INPUT_H": "#727272",
    "C_DIS_BG": "#444444", "C_DIS_T": "#9E9E9E",
    "C_BTN_H": "#5A5A5A", "C_ITEM_H": "#474747",
}

_FALLBACK_LIGHT = {
    "C_TOP": "#F4F5F7", "C_MAIN": "#FFFFFF", "C_ACC": "#FAFBFC",
    "C_SIDE": "#F4F5F7", "C_LINE": "#E4E7ED", "C_LOG": "#FAFBFC",
    "C_TEXT": "#303133", "C_TEXT_DIM": "#4D5464", "C_HINT": "#5A6270",
    "C_EDIT": "#409EFF", "C_ADD": "#409EFF", "C_DEL": "#E85C5C",
    "C_INPUT": "#FFFFFF", "C_INPUT_H": "#F2F6FC",
    "C_DIS_BG": "#F2F3F5", "C_DIS_T": "#8A92A0",
    "C_BTN_H": "#E7EAEE", "C_ITEM_H": "#EDF0F4",
}

_TK_CACHE = {"dark": None, "tokens": None}


def _main_module():
    for name in ("main", "__main__"):
        mod = sys.modules.get(name)
        if mod is not None and getattr(mod, "ThemeManager", None) is not None:
            return mod
    for name in ("main", "__main__"):
        mod = sys.modules.get(name)
        if isinstance(getattr(mod, "_THEME_DARK", None), bool):
            return mod
    return None


def _theme_dark() -> bool:
    mod = _main_module()
    tm = getattr(mod, "ThemeManager", None)
    if tm is not None:
        try:
            th = getattr(tm.instance(), "_theme", "")
            if th in ("dark", "light"):
                return th == "dark"
        except Exception:
            pass
    flag = getattr(mod, "_THEME_DARK", None)
    if isinstance(flag, bool):
        return flag
    return True


def _as_hex(v):
    if isinstance(v, str) and v.startswith("#"):
        return v
    if isinstance(v, QColor):
        return v.name()
    return None


def _tk() -> dict:
    dark = _theme_dark()
    if _TK_CACHE["dark"] is dark and _TK_CACHE["tokens"] is not None:
        return _TK_CACHE["tokens"]
    mod = _main_module()
    base = _FALLBACK_DARK if dark else _FALLBACK_LIGHT
    out = {}
    for k in _TOKEN_KEYS:
        out[k] = _as_hex(getattr(mod, k, None) if mod is not None else None) or base.get(k, "#7A7A7A")
    out["_dark"] = dark
    _TK_CACHE["dark"] = dark
    _TK_CACHE["tokens"] = out
    return out


_EXP_BASE = {}
_EXP_BASE_LOADED = [False]


def _cache_file(name):
    return os.path.join(_data_dir(), "cache", name)


def _save_snapshot_cache(snap):
    """把最新一份便签数据落盘：下次开页面先用它渲染，不用等接口。"""
    try:
        d = os.path.dirname(_cache_file("notes_snapshot.json"))
        if not os.path.isdir(d):
            os.makedirs(d)
        obj = {"saved_at": time.time(), "items": list(snap or [])}
        with open(_cache_file("notes_snapshot.json"), "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
    except Exception:
        pass


def _load_snapshot_cache():
    try:
        with open(_cache_file("notes_snapshot.json"), "r", encoding="utf-8") as f:
            obj = json.load(f)
        items = obj.get("items") if isinstance(obj, dict) else None
        if isinstance(items, list):
            return items
    except Exception:
        pass
    return []


def _exp_base_load():
    """每个派遣角色的「首次观测剩余时间」基线，跨刷新复用，避免进度条每次从 0 起。"""
    global _EXP_BASE
    if _EXP_BASE_LOADED[0]:
        return
    _EXP_BASE_LOADED[0] = True
    try:
        with open(_cache_file("exp_base.json"), "r", encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict):
            _EXP_BASE = {k: tuple(float(x) for x in v)
                         for k, v in obj.items()
                         if isinstance(v, (list, tuple)) and len(v) in (2, 4)}
    except Exception:
        _EXP_BASE = {}


def _exp_base_save():
    try:
        d = os.path.dirname(_cache_file("exp_base.json"))
        if not os.path.isdir(d):
            os.makedirs(d)
        with open(_cache_file("exp_base.json"), "w", encoding="utf-8") as f:
            json.dump({k: [float(x) for x in v] for k, v in _EXP_BASE.items()},
                      f, ensure_ascii=False)
    except Exception:
        pass


def _data_dir() -> str:
    gb = sys.modules.get("gmt_backend")
    d = getattr(gb, "_DATA_DIR", None) if gb is not None else None
    if isinstance(d, str) and d:
        return d
    env = os.environ.get("GMT_DATA_DIR")
    if env:
        return env
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = os.path.join(appdata, "AutoPilotKit")
        if os.path.isdir(cand):
            return cand
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(sys.executable), "data")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


# ---------------------------------------------------------------------------
# 素材
# ---------------------------------------------------------------------------
_ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
_PIX = {}

# (键, 行标题, 图标文件)
_METRICS = [
    ("resin", "原粹树脂", "resin.png"),
    ("daily", "每日委托", "commission.png"),
    ("coin", "洞天宝钱", "home_coin.png"),
    ("expedition", "探索派遣", "list.png"),
    ("transformer", "参量质变仪", "transformer.png"),
]


def _pix(name):
    """按文件名取原始 QPixmap（不预缩放，绘制时按目标矩形缩放，保持清晰）。"""
    if name in _PIX:
        return _PIX[name]
    pm = QPixmap(os.path.join(_ASSETS, name))
    _PIX[name] = pm
    return pm


def _fmt_ts(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M:%S")
    except Exception:
        return "--:--:--"


def _remain_text(sec):
    """秒数 -> 「1小时23分后」，不足 1 分钟按「即将」。"""
    try:
        s = int(sec)
    except Exception:
        return ""
    if s <= 0:
        return "即将"
    h, m = s // 3600, (s % 3600) // 60
    if h:
        return "{}小时{}分后".format(h, m)
    if m:
        return "{}分后".format(m)
    return "{}秒后".format(s)


def _exp_remain_text(sec):
    """派遣剩余时间紧凑写法：「3时25分」。格子只有几十像素宽，长句放不下。"""
    try:
        s = int(sec)
    except Exception:
        return "--"
    if s <= 0:
        return "即将"
    h, m = s // 3600, (s % 3600) // 60
    if h >= 10:
        # 两位数小时再加「分」会顶满格子，只留小时
        return "{}时".format(h)
    if h:
        return "{}时{:02d}分".format(h, m)
    if m:
        return "{}分".format(m)
    return "{}秒".format(s)


def _ratio_fill(ratio):
    try:
        r = float(ratio)
    except Exception:
        return None
    if r != r:  # NaN
        return None
    return max(0.0, min(1.0, r))


# ---------------------------------------------------------------------------
# 文字色阶：主题里的 C_HINT / C_TEXT_DIM 在小字号下偏灰，这里提一档保证可读
# ---------------------------------------------------------------------------
def _sub_fg(tok):
    """副文案用色：暗色主题提亮，亮色主题加深。"""
    return "#DCDCDC" if tok.get("_dark") else "#3A4150"


def _hint_fg(tok):
    """最弱一级文字（刷新时间等），仍比主题 C_HINT 清楚一档。"""
    return "#BFBFBF" if tok.get("_dark") else "#4E5665"


def _done_fg(tok):
    """派遣已完成用色：压在进度条上也看得清。"""
    return "#7FD1A8" if tok.get("_dark") else "#1E9E62"


# ---------------------------------------------------------------------------
# 派遣头像：磁盘缓存 + 后台下载（不阻塞界面）
# ---------------------------------------------------------------------------
_ICON_CACHE = {}          # url -> QPixmap
_ICON_PENDING = set()     # 正在下载的 url


def _icon_dir():
    d = os.path.join(_data_dir(), "cache", "exp_icons")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _icon_path(url):
    return os.path.join(_icon_dir(),
                        hashlib.md5(url.encode("utf-8")).hexdigest() + ".png")


def _icon_pix(url):
    """取派遣头像：内存 → 磁盘 → None（交给后台下载）。"""
    if not url:
        return None
    pm = _ICON_CACHE.get(url)
    if pm is not None:
        return pm
    path = _icon_path(url)
    if os.path.isfile(path):
        pm = QPixmap(path)
        if not pm.isNull():
            _ICON_CACHE[url] = pm
            return pm
    return None


class _IconSignal(QObject):
    fetched = Signal()


_ICON_SIG = None


def _icon_signal():
    global _ICON_SIG
    if _ICON_SIG is None:
        _ICON_SIG = _IconSignal()
    return _ICON_SIG


def _download_icon(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
        if raw:
            with open(_icon_path(url), "wb") as f:
                f.write(raw)
    except Exception:
        pass
    finally:
        _ICON_PENDING.discard(url)
        try:
            _icon_signal().fetched.emit()
        except Exception:
            pass


def _queue_icon(url):
    """缺图就起一个后台线程下载，下好发信号让卡片重绘。"""
    if not url or url in _ICON_PENDING:
        return
    if _icon_pix(url) is not None:
        return
    _ICON_PENDING.add(url)
    threading.Thread(target=_download_icon, args=(url,), daemon=True).start()


# ---------------------------------------------------------------------------
# 流式布局：窗口变宽自动加列（对齐胡桃 ItemsRepeater MinItemWidth=300）
# ---------------------------------------------------------------------------
class _FlowLayout(QLayout):
    def __init__(self, parent=None, min_w=302, h_space=12, v_space=12):
        super().__init__(parent)
        self._items = []
        self._min_w = int(min_w)
        self._hs = int(h_space)
        self._vs = int(v_space)
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        if 0 <= i < len(self._items):
            return self._items[i]
        return None

    def takeAt(self, i):
        if 0 <= i < len(self._items):
            return self._items.pop(i)
        return None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        s = QSize()
        for it in self._items:
            w = it.widget()
            if w is not None:
                s = s.expandedTo(w.minimumSizeHint())
        return s

    def _do_layout(self, rect, test_only):
        m = self.contentsMargins()
        r = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        width = max(1, r.width())
        cols = max(1, (width + self._hs) // (self._min_w + self._hs))
        item_w = int((width - self._hs * (cols - 1)) / cols)
        x, y, line_h, col = r.x(), r.y(), 0, 0
        for it in self._items:
            w = it.widget()
            if w is None:
                continue
            h = w.sizeHint().height()
            if col >= cols:
                x = r.x()
                y += line_h + self._vs
                col, line_h = 0, 0
            if not test_only:
                it.setGeometry(QRect(x, y, item_w, h))
            x += item_w + self._hs
            col += 1
            line_h = max(line_h, h)
        return y + line_h - rect.y() + m.top() + m.bottom()


# ---------------------------------------------------------------------------
# 一行指标（自绘：图标 + 标题 + 值 + 副文案 + 背景进度）
# ---------------------------------------------------------------------------
class _MetricRow(QWidget):
    HEIGHT = 52

    def __init__(self, icon_name, title, parent=None):
        super().__init__(parent)
        self._icon_name = icon_name
        self._title = title
        self._value = "—"
        self._sub = ""
        self._ratio = None
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_data(self, value, sub="", ratio=None):
        self._value = value if value else "—"
        self._sub = sub or ""
        self._ratio = _ratio_fill(ratio) if ratio is not None else None
        self.update()

    def paintEvent(self, _e):
        tok = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        r = self.rect()

        # 背景进度条（铺满整行，圆角）
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(tok["C_ITEM_H"]))
        p.drawRoundedRect(QRectF(r), 6, 6)
        if self._ratio:
            fill = QRectF(r)
            fill.setWidth(max(6.0, r.width() * self._ratio))
            c = QColor(tok["C_EDIT"])
            c.setAlpha(115)
            p.setBrush(c)
            p.drawRoundedRect(fill, 6, 6)

        # 图标
        pm = _pix(self._icon_name)
        icon_rect = QRect(r.x() + 9, r.y() + (r.height() - 28) // 2, 28, 28)
        if not pm.isNull():
            p.drawPixmap(icon_rect, pm)

        # 标题
        f = self.font()
        f.setPixelSize(13)
        f.setBold(False)
        p.setFont(f)
        p.setPen(QPen(QColor(_sub_fg(tok))))
        tx = icon_rect.right() + 10
        p.drawText(QRect(tx, r.y() + 5, r.width() - tx - 108, 20),
                   Qt.AlignLeft | Qt.AlignVCenter, self._title)

        # 主值（右对齐）
        f2 = self.font()
        f2.setPixelSize(15)
        f2.setBold(True)
        p.setFont(f2)
        p.setPen(QPen(QColor(tok["C_TEXT"])))
        p.drawText(QRect(r.right() - 112, r.y() + 4, 104, 21),
                   Qt.AlignRight | Qt.AlignVCenter, self._value)

        # 副文案
        if self._sub:
            f3 = self.font()
            f3.setPixelSize(12)
            f3.setBold(False)
            p.setFont(f3)
            p.setPen(QPen(QColor(_sub_fg(tok))))
            p.drawText(QRect(tx, r.y() + 27, r.width() - tx - 12, 18),
                       Qt.AlignLeft | Qt.AlignVCenter, self._sub)
        p.end()


# ---------------------------------------------------------------------------
# 派遣明细（每个派遣一格：头像 + 状态）
# ---------------------------------------------------------------------------
class _ExpStrip(QWidget):
    """探索派遣逐个展示：一格一个派遣，头像 + 状态 + 剩余时间（接口给了才有，没有写 --）。"""

    HEIGHT = 84
    CELLS = 5

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []
        self._elapsed = 0.0
        self._calc = []
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_items(self, items, elapsed=0.0):
        self._items = list(items or [])
        try:
            self._elapsed = float(elapsed or 0.0)
        except Exception:
            self._elapsed = 0.0
        # 数据进来就算，别等 paintEvent：页面没显示时不会重绘，基线就丢了
        self._calc = [self._calc_one(it) for it in self._items]
        for it in self._items:
            _queue_icon(it.get("icon"))
        self.update()

    def _calc_one(self, it):
        """返回 (状态, 进度 0~1, 剩余时间文案)。

        接口给真实剩余就直算；不给就用上次真实值 + 流逝时间本地推算；
        从来没有真实值就返回 None，画空槽和「--」，不编造。
        """
        st = (it or {}).get("status") or ""
        if not st:
            return ("", None, "")
        key = (it or {}).get("icon") or ""
        now_t = time.time()
        sec = (it or {}).get("remain_sec")
        if st == "Finished":
            return (st, 1.0, "")
        if sec is not None:
            try:
                sec_f = float(sec)
                left = max(0.0, sec_f - self._elapsed)
                base = _EXP_BASE.get(key)
                if base is None or sec_f > float(base[0]) + 30:
                    base = (sec_f, now_t)
                # 第 1、2 位：首次剩余与时刻（进度分母）；第 3、4 位：最近真实值与时刻
                _EXP_BASE[key] = (float(base[0]), float(base[1]), sec_f, now_t)
                r0 = float(base[0]) or 0.0
                ratio = min(1.0, max(0.0, 1.0 - (left / r0 if r0 > 0 else 1.0)))
                return (st, ratio, _exp_remain_text(left))
            except Exception:
                return (st, 0.0, "--")
        rec = _EXP_BASE.get(key)
        est = None
        if rec:
            try:
                est = float(rec[-2]) - (now_t - float(rec[-1]))
            except Exception:
                est = None
        if est is None:
            return (st, 0.0, "--")
        if est <= 0:
            return (st, 1.0, "即将")
        r0 = float(rec[0]) or 0.0
        ratio = min(1.0, max(0.0, 1.0 - (est / r0 if r0 > 0 else 1.0)))
        return (st, ratio, _exp_remain_text(est))

    def paintEvent(self, _e):
        tok = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        r = self.rect()
        full = QRectF(r).adjusted(0.5, 0.5, -0.5, -0.5)

        # 整条淡底，让 5 个派遣位读成一个组
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(tok["C_DIS_BG"]))
        p.drawRoundedRect(full, 10, 10)

        w = full.width() / float(self.CELLS)
        size = min(40.0, max(22.0, w - 14.0))
        f = self.font()
        f.setPixelSize(12)
        f.setBold(False)
        p.setFont(f)
        for i in range(self.CELLS):
            cx = full.x() + i * w
            it = self._items[i] if i < len(self._items) else None
            box = QRectF(cx + (w - size) / 2.0, full.y() + 3, size, size)
            pm = _icon_pix(it.get("icon")) if it else None
            path = QPainterPath()
            path.addRoundedRect(box, 9, 9)
            p.save()
            p.setClipPath(path)
            if pm is not None and not pm.isNull():
                p.drawPixmap(box.toRect(), pm)
            else:
                # 空位：描边不填充，和真实头像区分开
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(tok["C_LINE"]), 1, Qt.DashLine))
                p.drawRoundedRect(box, 9, 9)
            p.restore()
            # 进度条 + 剩余时间：数值在 set_items 里已经算好，这里只负责画
            if i < len(self._calc):
                st_now, ratio, sub = self._calc[i]
            else:
                st_now, ratio, sub = "", None, ""
            if ratio is not None:
                bw = max(12.0, w - 16.0)
                bar = QRectF(cx + (w - bw) / 2.0, box.bottom() + 2, bw, 4)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(tok["C_LINE"]))
                p.drawRoundedRect(bar, 2, 2)
                if ratio > 0.01:
                    fill = QRectF(bar.x(), bar.y(),
                                  max(2.0, bar.width() * ratio), bar.height())
                    p.setBrush(QColor(_done_fg(tok) if st_now == "Finished"
                                      else tok["C_EDIT"]))
                    p.drawRoundedRect(fill, 2, 2)
            status = st_now
            if status == "Finished":
                label, color = "已完成", _done_fg(tok)
            elif status:
                label, color = "进行中", tok["C_EDIT"]
            else:
                label, color = "未派遣", _hint_fg(tok)
            p.setPen(QPen(QColor(color)))
            p.drawText(QRectF(cx, box.bottom() + 8, w, 15),
                       Qt.AlignHCenter | Qt.AlignVCenter, label)
            # 第二行的时间已在上面按真实值/推算值算好
            if sub:
                f2 = self.font()
                f2.setPixelSize(10)
                f2.setBold(False)
                p.setFont(f2)
                p.setPen(QPen(QColor(_hint_fg(tok))))
                p.drawText(QRectF(cx, box.bottom() + 23, w, 13),
                           Qt.AlignHCenter | Qt.AlignVCenter, sub)
                p.setFont(f)
        p.end()


# ---------------------------------------------------------------------------
# 账号卡片
# ---------------------------------------------------------------------------
# 卡片底部信息区高度（励行修远一行 + 周本减免/刷新时间一行）
INFO_H = 46


class _NoteCard(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._name = ""
        self._uid = ""
        self._info1 = ""
        self._info2 = ""
        self._err = ""
        self._wa = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(2)
        # 头部留白（名字/UID 在 paintEvent 里画）
        self._head_gap = QWidget(self)
        self._head_gap.setFixedHeight(30)
        lay.addWidget(self._head_gap)

        self.rows = {}
        self._exp = _ExpStrip(self)
        for key, title, icon in _METRICS:
            row = _MetricRow(icon, title, self)
            lay.addWidget(row)
            self.rows[key] = row
            if key == "expedition":
                # 派遣明细紧跟在汇总行下面
                lay.addWidget(self._exp)

        self._info_gap = QWidget(self)
        self._info_gap.setFixedHeight(INFO_H)
        lay.addWidget(self._info_gap)

        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def sizeHint(self):
        # 交给布局自己算，避免手工公式与实际间距对不上导致底部信息被裁
        h = self.layout().sizeHint().height() + 2
        return QSize(322, h)

    def minimumSizeHint(self):
        return QSize(300, self.sizeHint().height())

    def set_item(self, item, now=None):
        now = time.time() if now is None else now
        self._name = item.get("name") or "?"
        self._err = ""
        if not item.get("ok"):
            self._uid = ""
            self._info1 = ""
            self._info2 = ""
            self._wa = None
            self._err = item.get("error") or "拉取失败"
            self._exp.setVisible(False)
            for key in self.rows:
                self.rows[key].set_data("—", "")
                self.rows[key].setVisible(False)
            self.update()
            return

        note = item.get("note") or {}
        cls = item.get("cls") or {}
        for _row in self.rows.values():
            _row.setVisible(True)
        self._exp.setVisible(True)
        try:
            from mihoyo_notes import resin_full_time
        except Exception:
            resin_full_time = None
        elapsed = max(0.0, now - float(item.get("ts") or now))

        uid = note.get("uid") or ""
        self._uid = str(uid) if uid else ""

        notes_cfg = {}
        try:
            gb = sys.modules.get("gmt_backend")
            if gb is not None:
                notes_cfg = (gb.load_config().get("notes") or {})
        except Exception:
            notes_cfg = {}
        self._poll_min = int(notes_cfg.get("poll_minutes") or 5)

        # 1 树脂
        resin = cls.get("resin")
        mx = cls.get("max_resin")
        if resin is not None and mx:
            ratio = float(resin) / float(mx) if float(mx) else 0.0
            if int(resin) >= int(mx):
                sub = "已回满"
            elif resin_full_time is not None:
                full = resin_full_time(resin, mx, note.get("resin_recovery_sec") or 0)
                sub = "{}回满".format(_remain_text(full - elapsed))
            else:
                sub = ""
            self.rows["resin"].set_data("{}/{}".format(int(resin), int(mx)), sub, ratio)
        else:
            self.rows["resin"].set_data("—", "未获取到体力数据", None)

        # 2 每日委托（历练点进度 + 奖励领取状态，对齐胡桃便签：x/4 + 额外奖励状态）
        daily = note.get("commission") or {}
        fin, tot = daily.get("finished") or 0, daily.get("total") or 0
        if tot:
            if cls.get("daily_done") or daily.get("extra_reward"):
                sub = "历练点 · 奖励已领"
            elif int(fin) >= int(tot):
                sub = "历练点已满 · 待领奖"
            else:
                sub = "历练点 · 还差 {} 个".format(int(tot) - int(fin))
            stored = daily.get("stored")
            try:
                stored_v = float(stored or 0)
            except (TypeError, ValueError):
                stored_v = 0.0
            if stored_v > 0:
                sub += " · 储备 {:.0f}".format(stored_v)
            self.rows["daily"].set_data("{}/{}".format(int(fin), int(tot)), sub,
                                        float(fin) / float(tot))
        else:
            self.rows["daily"].set_data("—", "未获取到委托数据", None)

        # 3 洞天宝钱
        coin = note.get("home_coin") or {}
        ccur, cmax = coin.get("current"), coin.get("max")
        if ccur is not None and cmax:
            ratio = float(ccur) / float(cmax) if float(cmax) else 0.0
            sub = "已满，请及时收取" if float(ccur) >= float(cmax) else "待收取"
            self.rows["coin"].set_data("{}/{}".format(int(ccur), int(cmax)), sub, ratio)
        else:
            self.rows["coin"].set_data("—", "未获取到宝钱数据", None)

        # 4 探索派遣（汇总行 + 每人一格明细）
        exp = note.get("expedition") or {}
        efin = exp.get("finished") or 0
        ecur = exp.get("current") or 0
        emax = exp.get("max") or 0
        items = exp.get("items") or []
        total = emax or len(items) or ecur
        running = max(0, int(ecur) - int(efin))
        if total:
            ratio = float(efin) / float(total) if float(total) else 0.0
            if int(efin) >= int(total):
                sub = "全部完成，记得领取"
            elif exp.get("remain_sec") is not None:
                sub = "{} 个进行中 · 最近 {}完成".format(
                    running, _remain_text(float(exp["remain_sec"]) - elapsed))
            elif running:
                sub = "{} 个进行中".format(running)
            elif items:
                sub = "进行中"
            else:
                sub = "暂无进行中"
            self.rows["expedition"].set_data(
                "{}/{}".format(int(efin), int(total)), sub, ratio)
        elif ecur is None and not items:
            self.rows["expedition"].set_data("—", "未获取到派遣数据", None)
        else:
            self.rows["expedition"].set_data(
                "0/{}".format(int(emax or 0)), "当前没有派遣", 0.0)
        self._exp.set_items(items, elapsed)

        # 5 参量质变仪
        tf = note.get("transformer")
        if tf is None:
            # 小组件便签接口不返回这一项，如实说明，不能报成「未获得」
            self.rows["transformer"].set_data("—", "当前便签接口不提供该项", None)
        else:
            rec = tf.get("recovery")
            if tf.get("ready"):
                self.rows["transformer"].set_data("可用", "本周可放置一次", 1.0)
            elif tf.get("obtained") and rec is not None:
                left = float(rec) - elapsed
                ratio = 1.0 - (left / 604800.0 if left > 0 else 1.0)
                self.rows["transformer"].set_data("冷却中", "{}可用".format(_remain_text(left)), ratio)
            else:
                self.rows["transformer"].set_data("未获得", "该账号还没有参量质变仪", 0.0)

        # 底部信息区：励行修远单独一行，周本减免与刷新时间另起一行
        wa = note.get("week_active") or {}
        self._wa = None
        if wa and wa.get("unlocked") and wa.get("total"):
            try:
                self._wa = (int(wa.get("current") or 0), int(wa.get("total") or 0))
            except Exception:
                self._wa = None
        if not wa:
            self._info1 = "励行修远  —"
        elif not wa.get("unlocked"):
            if wa.get("total"):
                self._info1 = "励行修远  本周 {}/{}（未解锁）".format(
                    wa.get("current") or 0, wa.get("total") or 0)
            else:
                self._info1 = "励行修远  未解锁"
        else:
            t1 = "励行修远  本周 {}/{}".format(wa.get("current") or 0,
                                          wa.get("total") or 0)
            pc = wa.get("period_current") or 0
            pt = wa.get("period_total") or 0
            if pt:
                t1 += "  ·  本期 {}/{}".format(pc, pt)
                if int(pc) >= int(pt):
                    t1 += "（已完成）"
            self._info1 = t1
        parts = []
        rd = cls.get("resin_discount")
        if rd is not None:
            parts.append("周本减免剩 {} 次".format(int(rd)) if int(rd) > 0
                         else "周本减免已用完")
        parts.append("刷新 {} · 每 {} 分钟".format(_fmt_ts(item.get("ts")),
                                                self._poll_min))
        self._info2 = "  ·  ".join([b for b in parts if b])
        self.update()

    def paintEvent(self, _e):
        tok = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect().adjusted(1, 1, -1, -1)

        # 卡底 + 描边
        p.setPen(QPen(QColor(tok["C_LINE"]), 1))
        p.setBrush(QColor(tok["C_LOG"]))
        p.drawRoundedRect(QRectF(r), 10, 10)

        # 账号名 + UID
        f = self.font()
        f.setPixelSize(14)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QPen(QColor(tok["C_TEXT"])))
        name_rect = QRect(r.x() + 12, r.y() + 8, r.width() - 118, 22)
        p.drawText(name_rect, Qt.AlignLeft | Qt.AlignVCenter,
                   p.fontMetrics().elidedText(self._name, Qt.ElideRight, name_rect.width()))
        if self._uid:
            f2 = self.font()
            f2.setPixelSize(12)
            f2.setBold(False)
            p.setFont(f2)
            p.setPen(QPen(QColor(_hint_fg(tok))))
            p.drawText(QRect(r.right() - 116, r.y() + 9, 104, 20),
                       Qt.AlignRight | Qt.AlignVCenter, "UID " + self._uid)

        # 失败态
        if self._err:
            f3 = self.font()
            f3.setPixelSize(13)
            p.setFont(f3)
            p.setPen(QPen(QColor(tok["C_DEL"])))
            er = QRect(r.x() + 16, r.y() + 44, r.width() - 32, r.height() - 60)
            p.drawText(er, Qt.AlignCenter | Qt.TextWordWrap, self._err)
        else:
            # 底部信息区按 info_gap 的实际位置对齐，不靠 magic number
            gbase = self._info_gap.y() if getattr(self, "_info_gap", None) else \
                (r.bottom() - 40)
            # 励行修远：标签 + 进度条 + 本周分数；未解锁或无数据时退回文字
            if self._wa:
                f4 = self.font()
                f4.setPixelSize(13)
                f4.setBold(False)
                p.setFont(f4)
                p.setPen(QPen(QColor(_sub_fg(tok))))
                r1 = QRect(r.x() + 12, gbase + 1, r.width() - 24, 20)
                fm4 = p.fontMetrics()
                label = "励行修远"
                lw = fm4.horizontalAdvance(label)
                p.drawText(QRectF(r1.x(), r1.y(), lw + 4, r1.height()),
                           Qt.AlignLeft | Qt.AlignVCenter, label)
                score = "{}/{}".format(self._wa[0], self._wa[1])
                sw = fm4.horizontalAdvance(score)
                sx = r1.right() - sw
                p.drawText(QRectF(sx, r1.y(), sw + 2, r1.height()),
                           Qt.AlignRight | Qt.AlignVCenter, score)
                bx = r1.x() + lw + 12
                bw = max(24.0, sx - 12 - bx)
                bar = QRectF(bx, r1.y() + r1.height() / 2.0 - 2.5, bw, 5)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(tok["C_LINE"]))
                p.drawRoundedRect(bar, 2.5, 2.5)
                tot = float(self._wa[1]) or 0.0
                cur = float(self._wa[0]) or 0.0
                ratio = min(1.0, max(0.0, cur / tot)) if tot > 0 else 0.0
                if ratio > 0.01:
                    fill = QRectF(bar.x(), bar.y(),
                                  max(3.0, bar.width() * ratio), bar.height())
                    p.setBrush(QColor(_done_fg(tok) if ratio >= 1.0 else tok["C_EDIT"]))
                    p.drawRoundedRect(fill, 2.5, 2.5)
            elif self._info1:
                f4 = self.font()
                f4.setPixelSize(13)
                f4.setBold(False)
                p.setFont(f4)
                p.setPen(QPen(QColor(_sub_fg(tok))))
                r1 = QRect(r.x() + 12, gbase + 1, r.width() - 24, 20)
                p.drawText(r1, Qt.AlignLeft | Qt.AlignVCenter,
                           p.fontMetrics().elidedText(self._info1, Qt.ElideRight,
                                                      r1.width()))
            # 周本减免 / 刷新时间
            if self._info2:
                f5 = self.font()
                f5.setPixelSize(12)
                f5.setBold(False)
                p.setFont(f5)
                p.setPen(QPen(QColor(_hint_fg(tok))))
                r2 = QRect(r.x() + 12, gbase + 23, r.width() - 24, 17)
                p.drawText(r2, Qt.AlignLeft | Qt.AlignVCenter,
                           p.fontMetrics().elidedText(self._info2, Qt.ElideRight,
                                                      r2.width()))
        p.end()


# ---------------------------------------------------------------------------
# 自绘按钮
# ---------------------------------------------------------------------------
class _FlatButton(QWidget):
    clicked = Signal()

    def __init__(self, text, parent=None, w=92, h=30):
        super().__init__(parent)
        self._text = text
        self._hover = False
        self._down = False
        self._enabled = True
        self.setFixedSize(w, h)
        self.setCursor(Qt.PointingHandCursor)

    def set_enabled(self, on):
        self._enabled = bool(on)
        self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if self._enabled and e.button() == Qt.LeftButton:
            self._down = True
            self.update()
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        if self._down and e.button() == Qt.LeftButton:
            self._down = False
            self.update()
            if self._enabled and self.rect().contains(e.position().toPoint()):
                self.clicked.emit()
        super().mouseReleaseEvent(e)

    def paintEvent(self, _e):
        tok = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect().adjusted(0, 0, -1, -1)
        if not self._enabled:
            bg = QColor(tok["C_DIS_BG"])
            fg = QColor(tok["C_DIS_T"])
        elif self._down:
            bg = QColor(tok["C_ACC"])
            fg = QColor(tok["C_TEXT"])
        elif self._hover:
            bg = QColor(tok["C_BTN_H"])
            fg = QColor(tok["C_TEXT"])
        else:
            bg = QColor(tok["C_ITEM_H"])
            fg = QColor(tok["C_TEXT_DIM"])
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(r), 6, 6)
        f = self.font()
        f.setPixelSize(12)
        p.setFont(f)
        p.setPen(QPen(fg))
        p.drawText(self.rect(), Qt.AlignCenter, self._text)
        p.end()


# ---------------------------------------------------------------------------
# 后台拉取（一次性，不阻塞界面）
# ---------------------------------------------------------------------------
class _FetchWorker(QObject):
    done = Signal(list)
    failed = Signal(str)

    def __init__(self, data_dir):
        super().__init__()
        self._data_dir = data_dir

    def run(self):
        try:
            from mihoyo_notes import NotesPoller, classify_note
            poller = NotesPoller(self._data_dir)
            results = poller.fetch_all()
            ts = time.time()
            out = []
            for r in results:
                item = {"ltuid": r.get("ltuid"),
                        "name": r.get("name") or r.get("ltuid") or "?",
                        "ok": bool(r.get("ok") and r.get("note")),
                        "ts": ts}
                if item["ok"]:
                    try:
                        item["note"] = r["note"]
                        item["cls"] = classify_note(r["note"])
                    except Exception as exc:
                        item["ok"] = False
                        item["error"] = "数据解析失败：{}".format(exc)
                else:
                    item["error"] = r.get("error") or "空数据"
                out.append(item)
            self.done.emit(out)
        except Exception as exc:
            self.failed.emit(str(exc))


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
class NotesPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        # 先用本地缓存渲染，接口数据到了再覆盖，避免每次打开都等刷新
        try:
            _exp_base_load()
        except Exception:
            pass
        self._data = _load_snapshot_cache()
        self._busy = False
        self._notifier = None
        self._worker_ref = None
        self._auto_tried = False

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 顶部工具条
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._title = QLabel("便签", self)
        f = self._title.font()
        f.setPixelSize(16)
        f.setBold(True)
        self._title.setFont(f)
        bar.addWidget(self._title)

        self._stat = QLabel("", self)
        fs = self._stat.font()
        fs.setPixelSize(11)
        self._stat.setFont(fs)
        bar.addWidget(self._stat)
        bar.addStretch(1)

        # 派遣头像后台下好后重绘一次
        try:
            _icon_signal().fetched.connect(self._on_icons_fetched)
        except Exception:
            pass

        self._btn = _FlatButton("刷新全部", self, 92, 30)
        self._btn.clicked.connect(self._on_refresh_clicked)
        bar.addWidget(self._btn)
        root.addLayout(bar)

        # 卡片区
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._container = QWidget()
        self._flow = _FlowLayout(self._container, min_w=322, h_space=12, v_space=12)
        self._container.setLayout(self._flow)
        self._scroll.setWidget(self._container)
        root.addWidget(self._scroll, 1)

        # 空态
        self._empty = QLabel("尚未获取便签数据。切换本页会自动拉取一次，也可以点右上「刷新全部」。", self)
        fe = self._empty.font()
        fe.setPixelSize(12)
        self._empty.setFont(fe)
        self._empty.setAlignment(Qt.AlignCenter)
        self._empty.setWordWrap(True)
        root.addWidget(self._empty)

        # 倒计时重算
        self._timer = QTimer(self)
        self._timer.setInterval(10000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        self._apply_theme()
        self._render()

    # ---------------- 外部接口 ----------------
    def set_notifier(self, fn):
        """主窗口注入提示回调（可选，签名 fn(str)）。"""
        self._notifier = fn

    def set_snapshot(self, snap):
        """主窗口 NotesWorker.note_updated 推过来的整轮结果。"""
        try:
            self._data = list(snap or [])
        except Exception:
            self._data = []
        if self._data:
            _save_snapshot_cache(self._data)
            _exp_base_save()
        self._busy = False
        self._btn.set_enabled(True)
        self._render()

    def refresh_theme(self):
        self._apply_theme()

    # 兼容主程序三种刷新命名
    def _apply_theme(self):
        tok = _tk()
        self._title.setStyleSheet("color: {};".format(tok["C_TEXT"]))
        self._stat.setStyleSheet("color: {};".format(tok["C_HINT"]))
        self._empty.setStyleSheet("color: {};".format(tok["C_HINT"]))
        self._scroll.viewport().setStyleSheet("background: transparent;")
        self._container.setStyleSheet("background: transparent;")
        for card in self._cards():
            card.update()
        for row in self._rows():
            row.update()
        self._btn.update()
        self.update()

    def apply_theme(self):
        self._apply_theme()

    # ---------------- 内部 ----------------
    def _cards(self):
        out = []
        for i in range(self._flow.count()):
            it = self._flow.itemAt(i)
            w = it.widget() if it is not None else None
            if isinstance(w, _NoteCard):
                out.append(w)
        return out

    def _rows(self):
        out = []
        for c in self._cards():
            out.extend(c.rows.values())
        return out

    def _clear_cards(self):
        while self._flow.count():
            it = self._flow.takeAt(0)
            w = it.widget() if it is not None else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def _render(self):
        self._clear_cards()
        now = time.time()
        for item in self._data:
            card = _NoteCard(self._container)
            card.set_item(item, now)
            self._flow.addWidget(card)

        ok_n = sum(1 for d in self._data if d.get("ok"))
        if not self._data:
            self._stat.setText("暂无数据")
        else:
            last = max([float(d.get("ts") or 0) for d in self._data] or [0])
            self._stat.setText("共 {} 个账号 · {} 个正常 · 更新于 {}".format(
                len(self._data), ok_n, _fmt_ts(last)))
        self._empty.setVisible(not self._data)
        self._scroll.setVisible(bool(self._data))
        self._container.updateGeometry()
        self._sync_height()

    def _sync_height(self):
        try:
            w = self._container.width()
            if w > 10:
                self._container.setMinimumHeight(self._flow.heightForWidth(w))
        except Exception:
            pass

    def _tick(self):
        """只重算倒计时文案，不再请求接口。"""
        now = time.time()
        cards = self._cards()
        if len(cards) != len(self._data):
            self._render()
            return
        for card, item in zip(cards, self._data):
            card.set_item(item, now)

    def _on_refresh_clicked(self):
        self._request_refresh()

    def _request_refresh(self):
        if self._busy:
            return
        self._busy = True
        self._btn.set_enabled(False)
        self._stat.setText("正在刷新…")
        worker = _FetchWorker(_data_dir())
        self._worker_ref = worker
        worker.done.connect(self._on_fetch_done)
        worker.failed.connect(self._on_fetch_failed)
        import threading
        threading.Thread(target=worker.run, daemon=True).start()

    def _on_fetch_done(self, snap):
        self._worker_ref = None
        self._busy = False
        self._btn.set_enabled(True)
        self._data = list(snap or [])
        if self._data:
            _save_snapshot_cache(self._data)
            _exp_base_save()
        self._render()
        if self._notifier is not None:
            try:
                ok_n = sum(1 for d in self._data if d.get("ok"))
                self._notifier("[便签] 已刷新 {} 个账号，{} 个正常".format(len(self._data), ok_n))
            except Exception:
                pass

    def _on_fetch_failed(self, err):
        self._worker_ref = None
        self._busy = False
        self._btn.set_enabled(True)
        self._stat.setText("刷新失败：{}".format(err))
        if self._notifier is not None:
            try:
                self._notifier("[便签] 刷新失败：{}".format(err))
            except Exception:
                pass

    def _on_icons_fetched(self):
        """头像下载完成：让卡片与派遣明细重绘（此时 _icon_pix 已能命中磁盘缓存）。"""
        try:
            for w in self.findChildren(_NoteCard):
                w.update()
            for w in self.findChildren(_ExpStrip):
                w.update()
        except Exception:
            pass

    def showEvent(self, e):
        super().showEvent(e)
        # 有本地缓存就先显示，只有「没数据」或「缓存太旧」才后台补一次；只自动一次
        if self._auto_tried or self._busy:
            return
        self._auto_tried = True
        newest = 0.0
        for d in self._data:
            try:
                newest = max(newest, float(d.get("ts") or 0))
            except Exception:
                pass
        stale = (time.time() - newest) > 300 if newest else True
        if not self._data or stale:
            self._request_refresh()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._sync_height()


def create_page(parent=None):
    """main.py 用的工厂（异常兜底）。"""
    try:
        return NotesPage(parent)
    except Exception as exc:  # pragma: no cover
        w = QWidget(parent)
        lay = QVBoxLayout(w)
        lbl = QLabel("便签页加载失败：{}".format(exc), w)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        lay.addStretch(1)
        print("[便签] 页面构建失败:", exc)
        return w


if __name__ == "__main__":  # 自测：python notes_page.py
    app = QApplication(sys.argv)
    win = QWidget()
    win.resize(980, 760)
    _l = QVBoxLayout(win)
    _l.setContentsMargins(0, 0, 0, 0)
    _l.addWidget(NotesPage())
    win.show()
    sys.exit(app.exec())
