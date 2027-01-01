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
import re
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


def _atomic_write_json(name, obj):
    """原子写：先写 .tmp 再替换，写到一半崩掉也不会把已有缓存弄坏。"""
    path = _cache_file(name)
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, path)


def _read_cache_file(name):
    """读一个缓存文件；损坏时改名留档并当作空，避免把坏文件当好数据用。"""
    path = _cache_file(name)
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except FileNotFoundError:
        return []
    except Exception:
        try:
            os.replace(path, "{}.bad".format(path))   # 固定名：反复损坏覆盖同一份，不堆积
        except Exception:
            pass
        return []
    items = obj.get("items") if isinstance(obj, dict) else obj
    if not isinstance(items, list):
        return []
    return [d for d in items if isinstance(d, dict)]


def _merge_for_cache(old_items, new_items):
    """落盘前合并：本次失败的账号不要冲掉上一次成功的数据。

    主程序启动会先跑一轮便签，这轮撞上 1034 或断网时若直接覆盖缓存，
    上次拿到的真实数据就没了，重启后一片空白。磁盘只保留"最后一次拿到的真实数据"。
    """
    old_map = {}
    for d in (old_items or []):
        if d.get("ok"):
            old_map[str(d.get("ltuid"))] = d
    out = []
    for d in (new_items or []):
        if not d.get("ok"):
            prev = old_map.get(str(d.get("ltuid")))
            if prev is not None:
                out.append(prev)
                continue
        out.append(d)
    return out


def _save_snapshot_cache(snap):
    """把最新一份便签数据落盘：下次开页面先用它渲染，不用等接口。"""
    items = [d for d in (snap or []) if isinstance(d, dict)]
    if not items:
        return
    merged = _merge_for_cache(_read_cache_file("notes_snapshot.json"), items)
    if not any(d.get("ok") for d in merged):
        # 一条成功都没有：不覆盖，保住上一次的真实数据
        return
    try:
        _atomic_write_json("notes_snapshot.json",
                           {"saved_at": time.time(), "items": merged})
        good = [d for d in merged if d.get("ok")]
        _atomic_write_json("notes_snapshot.lastgood.json",
                           {"saved_at": time.time(), "items": good})
    except Exception:
        pass


def _load_snapshot_cache():
    """优先读主缓存；主缓存里一条成功数据都没有时，回退到最后一次成功的兜底文件。"""
    main = _read_cache_file("notes_snapshot.json")
    if any(d.get("ok") for d in main):
        return main
    last = _read_cache_file("notes_snapshot.lastgood.json")
    if any(d.get("ok") for d in last):
        return last
    return main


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
        _atomic_write_json("exp_base.json",
                           {k: [float(x) for x in v] for k, v in _EXP_BASE.items()})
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

# (键, 行标题, 图标文件, 是否按主题着色)
_METRICS = [
    ("resin", "原粹树脂", "resin.png", False),
    ("daily", "每日委托", "commission.png", False),
    ("coin", "洞天宝钱", "home_coin.png", False),
    ("expedition", "探索派遣", "list.png", False),
    ("transformer", "参量质变仪", "transformer.png", False),
    # 值得铭记的强敌 = 周本（征讨领域）领奖次数；素材是白色单色，必须跟随主题着色
    ("boss", "值得铭记的强敌", "resin_discount.png", True),
    # 励行修远：本周与本期各占一行整行进度块，块大小与其他项完全一致
    ("wa_week", "励行修远 · 本周", "task.png", True),
    ("wa_period", "励行修远 · 本期", "task.png", True),
]


def _pix(name):
    """按文件名取原始 QPixmap（不预缩放，绘制时按目标矩形缩放，保持清晰）。"""
    if name in _PIX:
        return _PIX[name]
    pm = QPixmap(os.path.join(_ASSETS, name))
    _PIX[name] = pm
    return pm


_PIX_TINT = {}


def _tinted_pix(name, color):
    """把单色素材染成指定颜色：白色图标在浅色主题下本来等于隐形。"""
    src = _pix(name)
    if src.isNull():
        return src
    key = (name, color.name())
    pm = _PIX_TINT.get(key)
    if pm is not None:
        return pm
    pm = QPixmap(src.size())
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.drawPixmap(0, 0, src)
    p.setCompositionMode(QPainter.CompositionMode_SourceIn)
    p.fillRect(pm.rect(), color)
    p.end()
    _PIX_TINT[key] = pm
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
    d, rem = s // 86400, s % 86400
    if d:
        # 参量质变仪冷却以「天」计，用小时写会变成一百多小时，不可读
        return "{}天{}小时后".format(d, rem // 3600)
    h, m = rem // 3600, (rem % 3600) // 60
    if h:
        return "{}小时{}分后".format(h, m)
    if m:
        return "{}分后".format(m)
    return "{}秒后".format(s)


def _as_sec(v):
    """把接口值转成秒数。可能是数字、数字字符串，也可能是旧缓存里的
    「3天0时5分」格式化文本；转不出来就返回 None，绝不拿文本直接 float。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    m = re.fullmatch(r"\s*(?:(\d+)天)?(?:(\d+)时)?(?:(\d+)分)?(?:(\d+)秒)?\s*",
                     str(v))
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + s)


def _as_int(v):
    """整数安全转换：接口偶尔回字符串，转不出来返回 None。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None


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
    """副文案用色：暗色主题用纯白，亮色主题加深。"""
    return "#FFFFFF" if tok.get("_dark") else "#3A4150"


def _hint_fg(tok):
    """最弱一级文字（刷新时间等）：暗色仍提亮到接近白，亮色加深一档。"""
    return "#D9D9D9" if tok.get("_dark") else "#4E5665"


def _track_bg(tok):
    """进度轨道底色：与探索派遣角色位底板同色（C_DIS_BG），整体观感统一。"""
    return tok.get("C_DIS_BG") or ("#444444" if tok.get("_dark") else "#F2F3F5")


def _fill_alpha(tok, second=False):
    """进度填充不透明度：亮色主题再加一点透明，蓝色不压过文字；深色保持原档。"""
    if tok.get("_dark"):
        return 55 if second else 115
    return 55 if second else 100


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
    HEIGHT_TALL = 74          # 带第三行（如每日委托里的历练点）时加高一行

    def __init__(self, icon_name, title, parent=None, tint=False):
        super().__init__(parent)
        self._icon_name = icon_name
        self._title = title
        self._tint = bool(tint)
        self._value = "—"
        self._sub = ""
        self._sub2 = ""
        self._ratio = None
        self._ratio2 = None
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_data(self, value, sub="", ratio=None, ratio2=None, sub2=""):
        """ratio 为主进度（实色），ratio2 为次级进度（淡色铺底，画在主进度之下）。
        sub2 为第三行小字（如历练点），有内容时整块加高一行。"""
        self._value = value if value else "—"
        self._sub = sub or ""
        self._sub2 = sub2 or ""
        self._ratio = _ratio_fill(ratio) if ratio is not None else None
        self._ratio2 = _ratio_fill(ratio2) if ratio2 is not None else None
        want = self.HEIGHT_TALL if self._sub2 else self.HEIGHT
        if self.height() != want:
            self.setFixedHeight(want)
        self.update()

    def paintEvent(self, _e):
        tok = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        r = self.rect()

        # 背景进度条（铺满整行，圆角）
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(_track_bg(tok)))
        p.drawRoundedRect(QRectF(r), 6, 6)
        if self._ratio2:
            fill = QRectF(r)
            fill.setWidth(max(6.0, r.width() * self._ratio2))
            c2 = QColor(_done_fg(tok) if self._ratio2 >= 1.0 else tok["C_EDIT"])
            c2.setAlpha(_fill_alpha(tok, True))
            p.setBrush(c2)
            p.drawRoundedRect(fill, 6, 6)
        if self._ratio:
            fill = QRectF(r)
            fill.setWidth(max(6.0, r.width() * self._ratio))
            c = QColor(tok["C_EDIT"])
            c.setAlpha(_fill_alpha(tok))
            p.setBrush(c)
            p.drawRoundedRect(fill, 6, 6)

        # 图标
        if self._tint:
            pm = _tinted_pix(self._icon_name, QColor(_sub_fg(tok)))
        else:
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

        # 第三行（历练点等次级信息）
        if self._sub2:
            f4 = self.font()
            f4.setPixelSize(12)
            f4.setBold(False)
            p.setFont(f4)
            p.setPen(QPen(QColor(_hint_fg(tok))))
            p.drawText(QRect(tx, r.y() + 47, r.width() - tx - 12, 18),
                       Qt.AlignLeft | Qt.AlignVCenter, self._sub2)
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
# 卡片底部信息区高度（只剩刷新时间一行；历练点已并入每日委托块）
INFO_H = 24


class _NoteCard(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._name = ""
        self._uid = ""
        self._info1 = ""
        self._info2 = ""
        self._info3 = ""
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
        for key, title, icon, tint in _METRICS:
            row = _MetricRow(icon, title, self, tint=tint)
            lay.addWidget(row)
            self.rows[key] = row
            if key == "expedition":
                # 派遣明细紧跟在汇总行下面
                lay.addWidget(self._exp)

        self._info_gap = QWidget(self)
        self._info_gap.setFixedHeight(INFO_H)
        lay.addWidget(self._info_gap)


        # 单账号刷新按钮：右上角，只画刷新图标，跟着卡片宽度走
        self._ltuid = ""
        self._refresh_cb = None
        self._btn = _FlatButton("", self, 26, 22, icon="refresh.png",
                                icon_size=13)
        self._btn.clicked.connect(self._on_refresh_clicked)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        try:
            self._btn.move(self.width() - self._btn.width() - 10, 12)
            self._btn.raise_()
        except Exception:                                   # noqa: BLE001
            pass

    def set_refresh_cb(self, fn):
        self._refresh_cb = fn

    def _on_refresh_clicked(self):
        if self._refresh_cb is None:
            return
        self._btn.set_enabled(False)
        self._refresh_cb(self._ltuid)

    def sizeHint(self):
        # 交给布局自己算，避免手工公式与实际间距对不上导致底部信息被裁
        h = self.layout().sizeHint().height() + 2
        return QSize(322, h)

    def minimumSizeHint(self):
        return QSize(300, self.sizeHint().height())

    def set_item(self, item, now=None):
        now = time.time() if now is None else now
        self._name = item.get("name") or "?"
        self._ltuid = str(item.get("ltuid") or "")
        self._err = ""
        if not item.get("ok"):
            self._uid = ""
            self._info1 = ""
            self._info2 = ""
            self._info3 = ""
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

        # 2 每日委托：委托进度 + 历练点（历练点并入本块第三行，不再单独占底部一行）
        daily = note.get("commission") or {}
        fin, tot = daily.get("finished") or 0, daily.get("total") or 0
        stored_v = _as_sec(daily.get("stored"))
        stored_txt = ("历练点  {:.1f}".format(stored_v) if stored_v is not None
                      else "历练点  —")
        if tot:
            if cls.get("daily_done") or daily.get("extra_reward"):
                sub = "奖励已领取"
            elif int(fin) >= int(tot):
                sub = "已完成，待领奖"
            else:
                sub = "还差 {} 个".format(int(tot) - int(fin))
            self.rows["daily"].set_data("{}/{}".format(int(fin), int(tot)), sub,
                                        float(fin) / float(tot), sub2=stored_txt)
        else:
            self.rows["daily"].set_data("—", "未获取到委托数据", None,
                                        sub2=stored_txt)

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
            rec = _as_sec(tf.get("recovery"))
            if tf.get("ready"):
                self.rows["transformer"].set_data("可用", "本周可放置一次", 1.0)
            elif tf.get("obtained") and rec is not None:
                left = rec - elapsed
                ratio = 1.0 - (left / 604800.0 if left > 0 else 1.0)
                self.rows["transformer"].set_data("冷却中", "{}可用".format(_remain_text(left)), ratio)
            elif tf.get("obtained"):
                # 旧缓存里 recovery 存过格式化文本，转不出秒数就原样展示，不做倒计时
                self.rows["transformer"].set_data(
                    "冷却中", "{}可用".format(tf.get("recovery_text") or "—"), None)
            else:
                self.rows["transformer"].set_data("未获得", "该账号还没有参量质变仪", 0.0)

        # 6 值得铭记的强敌（周本/征讨领域）：本周剩余领奖次数 / 每周上限
        rd_raw = note.get("resin_discount")
        rdl_raw = note.get("resin_discount_limit")
        rd_v = _as_int(rd_raw)
        lim_v = _as_int(rdl_raw)
        if rd_v is None:
            self.rows["boss"].set_data("—", "当前便签接口不提供该项", None)
        elif lim_v:
            used = max(0, min(lim_v, lim_v - rd_v))
            sub = "本周奖励已领完" if rd_v <= 0 else "本周还可领 {} 次".format(rd_v)
            # 数值和进度条同一语义：已领次数 / 每周上限
            self.rows["boss"].set_data("{}/{}".format(used, lim_v), sub,
                                       float(used) / float(lim_v))
        else:
            # 旧缓存没有上限字段：只报剩余，不编造上限
            sub = "本周奖励已领完" if rd_v <= 0 else "本周还可领 {} 次".format(rd_v)
            self.rows["boss"].set_data("剩 {}".format(rd_v), sub, None)

        # 7-8 励行修远：本周 / 本期 各一行整行进度块
        wa = note.get("week_active") or {}
        self._wa = None
        if wa and wa.get("unlocked") and wa.get("total"):
            try:
                self._wa = (int(wa.get("current") or 0), int(wa.get("total") or 0),
                            int(wa.get("period_current") or 0),
                            int(wa.get("period_total") or 0))
            except (TypeError, ValueError):
                self._wa = None
        if self._wa:
            cur, tot, pc, pt = self._wa
            self.rows["wa_week"].set_data(
                "{}/{}".format(cur, tot), "每周任务",
                (float(cur) / float(tot)) if tot else 0.0)
            if pt:
                self.rows["wa_period"].set_data(
                    "{}/{}".format(pc, pt),
                    "本期已完成" if pc >= pt else "本期累计",
                    float(pc) / float(pt))
            else:
                self.rows["wa_period"].set_data(
                    "—", "当前便签接口不提供本期进度", None)
        elif wa:
            self.rows["wa_week"].set_data("—", "本周励行修远未解锁", None)
            self.rows["wa_period"].set_data("—", "本周励行修远未解锁", None)
        else:
            self.rows["wa_week"].set_data("—", "当前便签接口不提供该项", None)
            self.rows["wa_period"].set_data("—", "当前便签接口不提供该项", None)

        # 底部仅剩刷新时间（历练点已并入每日委托块第三行）
        self._info2 = ""
        self._info3 = "刷新 {} · 每 {} 分钟".format(_fmt_ts(item.get("ts")),
                                                  self._poll_min)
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
        name_rect = QRect(r.x() + 12, r.y() + 8, r.width() - 176, 22)
        p.drawText(name_rect, Qt.AlignLeft | Qt.AlignVCenter,
                   p.fontMetrics().elidedText(self._name, Qt.ElideRight, name_rect.width()))
        if self._uid:
            f2 = self.font()
            f2.setPixelSize(12)
            f2.setBold(False)
            p.setFont(f2)
            p.setPen(QPen(QColor(_hint_fg(tok))))
            p.drawText(QRect(r.right() - 166, r.y() + 9, 104, 20),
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
            f5 = self.font()
            f5.setPixelSize(12)
            f5.setBold(False)
            p.setFont(f5)
            p.setPen(QPen(QColor(_hint_fg(tok))))
            if self._info2:
                r2 = QRect(r.x() + 12, gbase + 1, r.width() - 24, 17)
                p.drawText(r2, Qt.AlignLeft | Qt.AlignVCenter,
                           p.fontMetrics().elidedText(self._info2, Qt.ElideRight,
                                                      r2.width()))
            if self._info3:
                r3 = QRect(r.x() + 12, gbase + 3 if not self._info2 else gbase + 23,
                           r.width() - 24, 17)
                p.drawText(r3, Qt.AlignLeft | Qt.AlignVCenter,
                           p.fontMetrics().elidedText(self._info3, Qt.ElideRight,
                                                      r3.width()))
        p.end()


# ---------------------------------------------------------------------------
# 自绘按钮
# ---------------------------------------------------------------------------
def _btn_bg(tok, state):
    """按钮底色：暗色主题下卡片底色本身就偏暗，按钮用比卡片更浅的一档才看得出是按钮。"""
    if tok.get("_dark"):
        return {"normal": "#6B6B6B", "hover": "#7C7C7C", "down": "#8A8A8A"}[state]
    return {"normal": tok.get("C_ITEM_H") or "#EDF0F4",
            "hover": tok.get("C_BTN_H") or "#E7EAEE",
            "down": tok.get("C_ACC") or "#FAFBFC"}[state]


def _btn_fg(tok, disabled=False, active=False):
    """按钮前景（文字与图标）：暗色主题用纯白，亮色保持原有深浅层级。"""
    if disabled:
        return tok.get("C_DIS_T") or "#9E9E9E"
    if tok.get("_dark"):
        return "#FFFFFF"
    return (tok.get("C_TEXT") if active else tok.get("C_TEXT_DIM")) or "#303133"


class _FlatButton(QWidget):
    clicked = Signal()

    def __init__(self, text, parent=None, w=92, h=30, icon="", icon_size=14):
        super().__init__(parent)
        self._text = text
        self._icon = icon
        self._icon_size = icon_size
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
            fg = QColor(_btn_fg(tok, disabled=True))
        elif self._down:
            bg = QColor(_btn_bg(tok, "down"))
            fg = QColor(_btn_fg(tok, active=True))
        elif self._hover:
            bg = QColor(_btn_bg(tok, "hover"))
            fg = QColor(_btn_fg(tok, active=True))
        else:
            bg = QColor(_btn_bg(tok, "normal"))
            fg = QColor(_btn_fg(tok))
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(r), 6, 6)
        f = self.font()
        f.setPixelSize(12)
        p.setFont(f)
        p.setPen(QPen(fg))
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(self._text) if self._text else 0
        isz = 0
        pm = QPixmap()
        if self._icon:
            # 图标按按钮前景色着色，深浅主题都能看清
            pm = _tinted_pix(self._icon, fg)
            if not pm.isNull():
                isz = int(self._icon_size)
        gap = 5 if (isz and tw) else 0
        x = self.rect().x() + (self.rect().width() - (isz + gap + tw)) / 2.0
        cy = self.rect().center().y() + 0.5
        if isz:
            p.drawPixmap(QRectF(x, cy - isz / 2.0, isz, isz).toRect(), pm)
            x += isz + gap
        if tw:
            p.drawText(QRectF(x, self.rect().y(), tw + 2, self.rect().height()),
                       Qt.AlignLeft | Qt.AlignVCenter, self._text)
        p.end()


# ---------------------------------------------------------------------------
# 后台拉取（一次性，不阻塞界面）
# ---------------------------------------------------------------------------
class _FetchWorker(QObject):
    done = Signal(list)
    failed = Signal(str)
    verify_needed = Signal(list)

    def __init__(self, data_dir, only=None):
        super().__init__()
        self._data_dir = data_dir
        self._only = only

    def run(self):
        try:
            from mihoyo_notes import NotesPoller, classify_note
            poller = NotesPoller(self._data_dir)
            results = poller.fetch_all(only=self._only)
            pend = getattr(poller, "pending_verify", None) or {}
            if pend:
                todo = [{"ltuid": r.get("ltuid"),
                         "name": r.get("name") or str(r.get("ltuid"))}
                        for r in results if r.get("ltuid") in pend]
                if todo:
                    self.verify_needed.emit(todo)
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
        self._only = None            # 非空时表示只刷新这些 ltuid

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

        self._btn = _FlatButton("刷新全部", self, 92, 30, icon="refresh.png",
                                icon_size=14)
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
        self._empty = QLabel("尚未获取便签数据。点右上「刷新全部」拉取一次，之后直接看本地缓存。", self)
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
        incoming = [d for d in list(snap or []) if isinstance(d, dict)]
        if not incoming:
            # 空推送不当作"清空"：继续显示本地缓存，别把已有内容抹掉
            self._busy = False
            self._btn.set_enabled(True)
            self._render()
            return
        self._data = incoming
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
        self._stat.setStyleSheet("color: {};".format(_hint_fg(tok)))
        self._empty.setStyleSheet("color: {};".format(_hint_fg(tok)))
        self._scroll.viewport().setStyleSheet("background: transparent;")
        self._container.setStyleSheet("background: transparent;")
        for card in self._cards():
            card.update()
            btn = getattr(card, "_btn", None)
            if btn is not None:
                btn.update()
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
            card.set_refresh_cb(self._refresh_one)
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
        """容器高度按可视宽度重算。

        宽度取 viewport 扣掉 contentsMargins（overlay 滚动条给右缘留了槽位）；
        用 container.width() 会滞后一拍，列数算错就会出现「滚到空白」或
        「最后一行滚不出来」。顺带把滚轮步长设成一行卡片高度。
        """
        try:
            vp = self._scroll.viewport()
            m = vp.contentsMargins()
            w = vp.width() - m.left() - m.right()
            if w <= 10:
                w = self._container.width()
            if w > 10:
                self._container.setMinimumHeight(self._flow.heightForWidth(w))
                cards = self._cards()
                if cards:
                    # 滚轮一格 = 3 * singleStep，取行高 1/3，一次滚一行
                    self._scroll.verticalScrollBar().setSingleStep(
                        max(40, (cards[0].sizeHint().height() + 12) // 3))
        except Exception:                                   # noqa: BLE001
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

    def _refresh_one(self, ltuid):
        """单账号刷新：只拉这一个账号，其它卡片保持原样。"""
        ltuid = str(ltuid or "")
        if self._busy or not ltuid:
            return
        name = ""
        for d in self._data:
            if str(d.get("ltuid") or "") == ltuid:
                name = d.get("name") or ""
                break
        self._request_refresh(only=[ltuid], label=name)

    def _request_refresh(self, only=None, label=""):
        if self._busy:
            return
        self._busy = True
        self._only = [str(x) for x in only] if only else None
        self._btn.set_enabled(False)
        for _card in self._cards():
            _b = getattr(_card, "_btn", None)
            if _b is not None:
                _b.set_enabled(False)
        self._stat.setText("正在刷新 {}…".format(label) if label else "正在刷新…")
        worker = _FetchWorker(_data_dir(), only=self._only)
        self._worker_ref = worker
        worker.done.connect(self._on_fetch_done)
        worker.failed.connect(self._on_fetch_failed)
        try:
            worker.verify_needed.connect(self.on_verify_needed)
        except Exception:                                   # noqa: BLE001
            pass
        import threading
        threading.Thread(target=worker.run, daemon=True).start()

    def on_verify_needed(self, todo):
        """米游社要求人机验证：逐个弹窗，验完写回凭证并重新拉取。

        dailyNote 被 1034 拦住时派遣剩余时间、参量质变仪冷却都拿不到，
        过一次极验就能恢复；凭证按账号落盘复用，过期再弹。
        """
        todo = list(todo or [])
        if not todo:
            return
        try:
            import geetest_verify as gv
        except Exception as exc:                            # noqa: BLE001
            self._stat.setText("缺少验证组件：{}".format(exc))
            return
        try:
            from mihoyo_notes import NotesPoller, save_daily_note_challenge
        except Exception:                                   # noqa: BLE001
            return
        poller = NotesPoller(_data_dir())
        accounts = {str(a["ltuid"]): a for a in poller.list_accounts()}
        passed = 0
        for item in todo:
            lt = str(item.get("ltuid") or "")
            acc = accounts.get(lt)
            if not acc:
                continue
            name = item.get("name") or acc.get("name") or lt
            try:
                challenge = gv.verify_with_dialog(
                    poller, acc["cookies"], self, name, theme=self._verify_theme())
            except Exception as exc:                        # noqa: BLE001
                self._stat.setText("{} 验证未完成：{}".format(name, exc))
                continue
            if challenge:
                save_daily_note_challenge(_data_dir(), lt, challenge)
                passed += 1
        self._busy = False
        if passed:
            self._stat.setText("验证通过 {} 个账号，重新拉取中…".format(passed))
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, self._request_refresh)

    def _verify_theme(self):
        """验证窗跟随主程序主题：深色主题不要弹白底。"""
        tok = _tk()
        dark = bool(tok.get("_dark"))
        return {
            "bg": tok.get("C_MAIN") or ("#3B3B3B" if dark else "#FFFFFF"),
            "fg": _sub_fg(tok),
        }

    def _on_fetch_done(self, snap):
        self._worker_ref = None
        self._busy = False
        self._btn.set_enabled(True)
        snap = list(snap or [])
        only_set = set(self._only) if self._only else None
        if only_set:
            # 单账号刷新：只替换该账号那一条，卡片顺序保持不变
            only = only_set
            new_map = {str(d.get("ltuid")): d for d in snap}
            merged, used = [], set()
            for d in self._data:
                k = str(d.get("ltuid"))
                if k in only and k in new_map:
                    merged.append(new_map[k])
                    used.add(k)
                else:
                    merged.append(d)
            for d in snap:
                if str(d.get("ltuid")) not in used:
                    merged.append(d)
            self._data = merged
        else:
            self._data = snap
        self._only = None
        if self._data:
            _save_snapshot_cache(self._data)
            _exp_base_save()
        self._render()
        if self._notifier is not None:
            try:
                if only_set:
                    one = [d for d in self._data if str(d.get("ltuid")) in only_set]
                    ok1 = sum(1 for d in one if d.get("ok"))
                    self._notifier("[便签] {} 刷新{}".format(
                        (one[0].get("name") or "该账号") if one else "该账号",
                        "成功" if ok1 else "未拿到数据"))
                else:
                    ok_n = sum(1 for d in self._data if d.get("ok"))
                    self._notifier("[便签] 已刷新 {} 个账号，{} 个正常".format(
                        len(self._data), ok_n))
            except Exception:
                pass

    def _on_fetch_failed(self, err):
        self._worker_ref = None
        self._busy = False
        self._only = None
        self._btn.set_enabled(True)
        for _card in self._cards():
            _b = getattr(_card, "_btn", None)
            if _b is not None:
                _b.set_enabled(True)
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
        # 切到便签页只渲染本地缓存，不自动请求接口；拉取时机由用户点「刷新全部」决定
        self._auto_tried = True
        # 首次显示时窗口宽度才算定，补一次高度同步，避免滚动范围按旧宽度算
        QTimer.singleShot(0, self._sync_height)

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
