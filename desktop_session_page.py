# -*- coding: utf-8 -*-
"""「桌面分身」页（独立模块）。

设计约束（与 game_launch_page.py 一致，改代码前先读这一段）：
  1. **零 QSS**：所有控件自绘（QPainter）或只改 QPalette；主程序切主题时
     本页只重设 palette + update()，不触发任何 setStyleSheet。
  2. 不 import main / gmt_backend（main 以 __main__ 运行，import 会二次执行
     整个主程序）。色板与数据目录一律按 sys.modules 中已加载模块取，
     取不到用内置快照兜底。
  3. 不伪造功能：任何一项能力探测不通过时控件置灰并给出原因；任何"启动
     到分身"的动作都会**校验进程真实所在会话号**，跑错会话就如实报错，
     绝不假装成功。

功能来源（两边合并，取各自独有之处）：
  - BetterGI（`WTSEnableChildSessions` 子会话 + RDP 回环进入 + 独立桌面）
    → 提供「能力探测 / 开关子会话 / 画面嵌入 / 输入隔离」；
  - AUTO-MAS（桌面分身 + 队列托管 + 失败重试）
    → 提供「环境自检面板 / 分层降级 / 日志失败判定 / 自动重启 / 运行记录」。

安全红线：
  - 本模块**只读**探测系统状态；写系统设置（fDenyTSConnections、
    fEnableChildSessions）必须由用户在本页显式点击开关，且需管理员权限。
  - 不接管任何游戏进程，不注入 DLL，不碰原神注册表。

外部调用：
    from desktop_session_page import DesktopSessionPage
    page = DesktopSessionPage()      # 已带页面内边距与滚动区，直接 addWidget
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback

from PySide6.QtCore import (QAbstractNativeEventFilter, QEvent, QPoint, QRect,
                            QRectF, QSize, Qt, QTimer, Signal)
from PySide6.QtGui import (QColor, QFontMetrics, QIcon, QKeySequence, QPainter,
                           QPalette, QPen, QPixmap, QShortcut)
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QLabel,
    QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QScrollArea, QSizePolicy,
    QVBoxLayout,
    QWidget,
)

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None

# ---------------------------------------------------------------------------
# 主题色：优先读主程序 ThemeManager / 模块全局 C_*，取不到用内置快照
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
    """主程序模块：只取 sys.modules 中已加载对象，绝不 import。"""
    for name in ("main", "__main__"):
        mod = sys.modules.get(name)
        if mod is not None and getattr(mod, "ThemeManager", None) is not None:
            return mod
    for name in ("main", "__main__"):
        mod = sys.modules.get(name)
        if isinstance(getattr(mod, "_THEME_DARK", None), bool):
            return mod
    return None


def _asset_icon(name, color=None) -> QIcon:
    """取项目自带图标（src/assets/*.png）。

    优先走主程序的 make_icon：它做了主题染色（浅色主题把浅灰图标染深）、
    缓存与 Disabled/Selected 同色注册；主模块未就绪或图标缺失时回退直读
    src/assets/<name>，仍取不到返回空 QIcon（按钮自动退化为纯底板）。
    """
    mod = _main_module()
    fn = getattr(mod, "make_icon", None) if mod is not None else None
    if callable(fn):
        try:
            ic = fn(name, color)
            if ic is not None and not ic.isNull():
                return ic
        except Exception:
            pass
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", name)
    if os.path.isfile(p):
        try:
            pm = QPixmap(p)
            if not pm.isNull():
                return QIcon(pm)
        except Exception:
            pass
    return QIcon()


_RESTORE_CACHE = {}


def _restore_icon(color=None) -> QIcon:
    """最大化后的"还原"图标：assets 里没有 restore.png，这里按 16px 现画两个叠框。"""
    try:
        if not color:
            tk = _tk()
            color = tk.get("C_TXT") or tk.get("C_TEXT") or "#e6e6e6"
        if color in _RESTORE_CACHE:
            return _RESTORE_CACHE[color]
        pm = QPixmap(32, 32)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        pen = QPen(QColor(color))
        pen.setWidth(2)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRect(12, 5, 15, 15)
        p.drawRect(5, 12, 15, 15)
        p.end()
        pm.setDevicePixelRatio(2.0)
        ic = QIcon(pm)
        _RESTORE_CACHE[color] = ic
        return ic
    except Exception:
        return QIcon()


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
    try:
        if isinstance(v, QColor):
            return v.name()
    except Exception:
        pass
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


def _data_dir() -> str:
    """与主程序共用 data 目录（同 game_launch_page 的取法）。"""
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


def _mkdirs(path: str):
    try:
        os.makedirs(path, exist_ok=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
_CFG_PATH = os.path.join(_data_dir(), "desktop_session.json")
_RECORD_DIR = os.path.join(_data_dir(), "desktop_session")
_RECORD_PATH = os.path.join(_RECORD_DIR, "records.jsonl")

_DEFAULT_CFG = {
    # 分身
    "session_on": False,           # 是否启用子会话（本页记录的期望状态）
    "rdp_port": 3389,              # RDP 端口（探测结果为准）
    "launch_target": "bettergi",   # bettergi / game
    "launch_exe": "",              # 「分身内启动程序」上次选的 exe，非空则回填显示
    # 画面
    "session_w": 1920,             # 分身桌面宽
    "session_h": 1080,             # 分身桌面高
    "embed_screen": True,          # 历史键：v4 起画面固定在独立窗口，已不再读取
    "embed_layered": False,        # 已废弃：主窗口不再分层，嵌入子窗口保持普通子窗口（勿再开启）
    "screen_scale": 0.6,           # 嵌入画面缩放比例（0.4~1.0）
    "auto_login": True,            # 有已保存凭据时用免密 .rdp 连接（不弹登录框）
    "win_16_9": True,              # 浮窗态强制 16:9，画面不被拉伸
    "fit_mode": True,              # 嵌入画面按宿主等比适配
    "audio_muted": True,           # 分身会话声音默认静音（控制中心→音量）
    "send_sys_keys": True,         # 系统组合键（Alt+Tab / Win）默认发给分身
    "keep_session": True,          # 点「断开画面」只隐藏窗口，不掐断分身会话
    "child_auto_launch": True,     # 打开画面登录后自动在分身会话里启动本程序
    # 失败判定与重试
    "log_path": "",                # BetterGI 日志目录，空则自动探测
    "watch_on": False,
    "retry_max": 2,                # 单次任务最大重试次数
    "retry_delay": 20,             # 重试前等待秒数
    "auto_restart": True,          # 失败后自动重启 BetterGI
    "safe_only": True,             # 只重试安全环节（不重复消耗树脂/领奖）
    "notify_on": True,             # 失败 / 重试结果写通知（托盘提示）
    # 运行记录
    "record_max": 200,
}

# 分身桌面分辨率候选（下次连接画面生效）
_RES_LIST = [(1024, 768), (1280, 720), (1600, 900), (1920, 1080), (2560, 1440)]

# 使用前提与限制：整理自桌面分身官方说明与本机实测项
_NOTES = [
    "需要 Windows 8 / Windows Server 2012 及以上非家庭版；一个系统只能启用一个桌面分身，原神也只能开一个实例。",
    "首次连接分身需输入 Windows 账户密码（PIN / 指纹 / 人脸不可用）；在「登录凭据」区保存账户密码后会自动生成免密 .rdp，点「打开画面」不再弹登录框；连接失败会自动清除已保存凭据。Ctrl+Shift+P 可快速跳到密码框。",
    "分身内的软件不能以管理员权限运行，需单独提权；本页启动走计划任务（最高权限 / 交互令牌）完成提权（本程序当前：{admin_state}）。",
    "远程桌面默认是关闭的：需开启「远程桌面」并保证 TermService 运行，本页环境自检可一键修复。",
    "Chrome、米哈游启动器等单实例程序只能在一个桌面运行，分身与主桌面会互相抢占。",
    "分身内不支持重启或关机，需先关闭分身再执行关机 / 重启。",
    "自动化程序在分身内运行前后都得关闭「接管更新」，否则分身内更新会失败。",
    "自动重试只覆盖可安全重放的环节（切号、领奖、买树脂等）；战斗与树脂消耗类失败只标记不重跑，避免重复消耗与重复领奖。",
    "定时任务默认只让分身执行：本体与分身共用同一份调度配置，两边都跑会重复触发。打包版默认开启，开发态默认关闭便于本机调试；分身程序没启动时本体临时接手，不会漏跑。",
]


def load_cfg() -> dict:
    cfg = dict(_DEFAULT_CFG)
    try:
        with open(_CFG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            cfg.update(raw)
    except Exception:
        pass
    return cfg


def save_cfg(cfg: dict) -> bool:
    try:
        _mkdirs(os.path.dirname(_CFG_PATH))
        tmp = _CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _CFG_PATH)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Windows 原生封装（只在这里碰 ctypes，其余代码不许直接调）
# ---------------------------------------------------------------------------
_ADVAPI32 = ctypes.WinDLL("advapi32.dll", use_last_error=True)
_KERNEL32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
try:
    _WTSAPI32 = ctypes.WinDLL("wtsapi32.dll", use_last_error=True)
except Exception:  # pragma: no cover
    _WTSAPI32 = None

_TS_REG = r"SYSTEM\CurrentControlSet\Control\Terminal Server"

# 常见 RDP 端口取值
DEFAULT_RDP_PORT = 3389


def reg_get(root, path: str, name: str):
    """读注册表；不存在返回 (False, None)，其它异常返回 (False, 错误文本)。"""
    if winreg is None:
        return False, "winreg 不可用"
    try:
        with winreg.OpenKey(root, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
            v, _t = winreg.QueryValueEx(k, name)
            return True, v
    except FileNotFoundError:
        return False, None
    except Exception as e:
        return False, str(e)


def reg_set_dword(path: str, name: str, value: int) -> tuple:
    """写 HKLM DWORD（需管理员）。返回 (ok, 错误文本)。"""
    if winreg is None:
        return False, "winreg 不可用"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, int(value))
        return True, ""
    except Exception as e:
        return False, str(e)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def admin_state_text() -> str:
    """当前提权状态的一句话描述。界面文案统一走这里，避免各处写死。"""
    return "已具备管理员权限" if is_admin() else "未提权"


def admin_fail_text(action: str) -> str:
    """按真实权限状态生成操作失败提示：已提权时不再谎称缺权限。"""
    if is_admin():
        return "{}失败：当前已是管理员权限，非权限问题，请查看详细错误".format(action)
    return "{}失败：本程序未提权，请以管理员身份重新启动本程序".format(action)


def session_id_of_pid(pid: int) -> int:
    """进程所在会话号；失败返回 -1。"""
    try:
        sid = wt.DWORD()
        if _KERNEL32.ProcessIdToSessionId(int(pid), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1


def current_session_id() -> int:
    try:
        return session_id_of_pid(os.getpid())
    except Exception:
        return -1


def console_session_id() -> int:
    try:
        _KERNEL32.WTSGetActiveConsoleSessionId.restype = wt.DWORD
        return int(_KERNEL32.WTSGetActiveConsoleSessionId())
    except Exception:
        return -1


def wts_child_session_id() -> int:
    """当前子会话（分身）会话号，0 表示当前没有活着的分身会话。

    故意不调 wtsapi32!WTSGetChildSessionId：该导出在非 RDP 服务宿主的普通
    进程里，同一进程内第二次调用会直接把进程打成 access violation
    （Win10 19045 实测，1 秒轮询到第 2 次即崩，try/except 抓不住）。
    改用会话枚举判定：控制台会话处于 Active（人坐在本机）时，除 0/console
    之外多出来的 Active 会话就是分身会话。

    注意：子会话的 SessionName 是随机串（如 7a78855482a04...），不是
    "RDP-Tcp#N"；反过来控制台会话名的实际大小写是 "console"（小写）。
    早期版本拿 "Console" 做 == 比较，永远不相等 → console_active 恒为 False
    → 这个函数永远返回 0，自检里"分身会话"项一路误报、开画面也被误拦。
    """
    if _WTSAPI32 is None:
        return 0
    try:
        cur = console_session_id()
        console_active = False
        live, idle = [], []
        for s in _wts_enum_sessions():
            sid = int(s.get("id", -1))
            name = str(s.get("name", "") or "")
            state = str(s.get("state", "") or "")
            low = name.strip().lower()
            if sid == cur and low in ("console", ""):
                console_active = (state == "Active")
                continue
            if sid in (0, cur):
                continue
            # Listen 态是 RDP 监听器（名形如 <机器串> / RDP-Tcp），不是会话
            if low in ("console", "services", "rdp-tcp") or state == "Listen":
                continue
            if sid >= 65536:            # 监听器会话号区段，一律跳过
                continue
            if state == "Active":
                live.append(sid)
            elif state.startswith("Disc") or state == "Disconnected":
                # 画面关掉后子会话不会自动销毁，会以 Disconnected 挂着；
                # 也要能识别出来，否则「关闭分身 / 注销」永远说"没有会话"。
                idle.append(sid)
        if not console_active:
            return 0
        if live:
            return int(min(live))
        if idle:
            return int(min(idle))
        return 0
    except Exception:
        return 0


def child_sessions_enabled() -> bool:
    """本机子会话能力**当前是否已启用**（判真实开关，不是判 API 存不存在）。

    微软官方文档写得很明确：使用子会话之前必须先调 WTSEnableChildSessions 把它
    打开，查询当前状态用 WTSIsChildSessionsEnabled。

    以前这里的判据是"wtsapi32 有没有导出那两个函数 + fDenyChildConnections==0"。
    那个判据几乎恒真，于是「打开画面」的前置检查形同虚设：从没真正开启过子会话
    的机器照样放行，控件 ConnectToChildSession 写进去没人应答，就退化成一次普通
    RDP 连接去连 localhost —— 画面永远停在「正在连接分身桌面…」，或者弹出
    「你的凭据不工作（之前用于连接到 localhost 的凭据无法工作）」的凭据框。
    BetterGI 每次启动都先调 WTSEnableChildSessions(true) 再连，所以它正常；
    我们只在用户手动拨开关时调一次，没拨过就必然连不上。
    """
    if _WTSAPI32 is None:
        return False
    try:
        fn = _WTSAPI32.WTSIsChildSessionsEnabled
        fn.argtypes = [ctypes.POINTER(wt.BOOL)]
        fn.restype = wt.BOOL
        out = wt.BOOL(False)
        if fn(ctypes.byref(out)):
            return bool(out.value)
    except Exception:
        pass
    # 极老的系统没有 WTSIsChildSessionsEnabled，退回注册表判据
    if winreg is not None:
        ok, v = reg_get(winreg.HKEY_LOCAL_MACHINE, _TS_REG, "fEnableChildSessions")
        if ok and v is not None:
            try:
                return int(v) == 1
            except Exception:
                return False
    return False


def wts_enable_child_sessions(enable: bool) -> tuple:
    """开/关子会话（需管理员）。返回 (ok, 错误文本)。"""
    if _WTSAPI32 is None:
        return False, "wtsapi32.dll 无法加载"
    try:
        fn = _WTSAPI32.WTSEnableChildSessions
    except AttributeError:
        return False, "系统不支持 WTSEnableChildSessions（需 Win8+）"
    try:
        fn.argtypes = [wt.BOOL]
        fn.restype = wt.BOOL
        ok = fn(bool(enable))
        if ok:
            return True, ""
        return False, ctypes.WinError(ctypes.get_last_error()).strerror or "调用失败"
    except Exception as e:
        return False, str(e)


def wts_logoff_session(sid: int) -> tuple:
    if _WTSAPI32 is None:
        return False, "wtsapi32.dll 无法加载"
    try:
        fn = _WTSAPI32.WTSLogoffSession
        fn.argtypes = [wt.HANDLE, wt.DWORD, wt.BOOL]
        fn.restype = wt.BOOL
        ok = fn(None, int(sid), False)
        if ok:
            return True, ""
        return False, ctypes.WinError(ctypes.get_last_error()).strerror or "调用失败"
    except Exception as e:
        return False, str(e)


def wts_session_exists(sid: int) -> bool:
    """指定会话号还在不在（Disconnected 挂着也算在）。"""
    try:
        sid = int(sid)
    except Exception:
        return False
    if sid <= 0:
        return False
    try:
        for s in _wts_enum_sessions():
            if int(s.get("id", -1)) == sid:
                return True
    except Exception:
        pass
    return False


def list_session_processes(sid: int) -> list:
    """列出某个会话里的进程 [(进程名, pid)]，用来确认注销后到底还剩什么。"""
    out = []
    try:
        sid = int(sid)
    except Exception:
        return out
    if sid <= 0:
        return out
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "SESSION eq %d" % sid, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=20,
            creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if not line.upper().startswith('"'):
                continue          # "信息: 没有..." 之类的中文提示行
            parts = [x.strip('"') for x in line.split('","')]
            if len(parts) >= 2 and parts[0]:
                out.append((parts[0], parts[1]))
    except Exception:
        pass
    return out


# --------------------------------------------------------------- 实例身份（本体 / 分身版）
# 对齐 BetterGI 的实例模型：
#   根实例（Root）= 跑在主会话里那个，负责创建、连接、注销子会话，并负责把
#                   「分身版」投递进子会话；
#   分身版（ChildSession）= 跑在子会话里那个，只做自己的事，绝不再去创建或
#                   连接子会话——否则就是分身里开分身，一路嵌套下去。
# 身份判定用真实会话号（内核事实），不用任何人自己声明的标记；带
# --instance childSession 启动时再额外强制认定为分身版（BetterGI 就是这么投递的）。
CHILD_INSTANCE_ARG = "--instance"
CHILD_INSTANCE_VALUE = "childSession"
_FORCE_CHILD_INSTANCE = False


def set_force_child_instance(on=True):
    """带 --instance childSession 启动时，强制认定自己是分身版。"""
    global _FORCE_CHILD_INSTANCE
    _FORCE_CHILD_INSTANCE = bool(on)


def _station_name_of(sid):
    try:
        for s in _wts_enum_sessions():
            if int(s.get("id", -1)) == int(sid):
                return str(s.get("name", "") or "")
    except Exception:
        pass
    return ""


def in_child_instance() -> bool:
    """当前进程是不是「分身版」（跑在分身子会话里）。"""
    if _FORCE_CHILD_INSTANCE:
        return True
    cur = current_session_id()
    con = console_session_id()
    if cur <= 0 or con < 0 or cur == con:
        return False
    low = _station_name_of(cur).strip().lower()
    # RDP-Tcp#N 是「从别的机器远程登录进来的另一个登录会话」，不是本机分身
    if low.startswith("rdp-tcp") or low in ("console", "services"):
        return False
    return True


def self_child_launch() -> tuple:
    """分身里要启动的「分身版」本程序：(显示名, 可执行文件, 参数字符串)。

    对齐 BetterGI 的 ChildSessionProcessLauncher：投递时显式带
    --instance childSession，让分身里那个实例一开始就知道自己是分身版，
    不会再提供、也不会执行「打开分身」。
    """
    args = "{} {}".format(CHILD_INSTANCE_ARG, CHILD_INSTANCE_VALUE)
    if getattr(sys, "frozen", False):
        exe = sys.executable
        return (os.path.basename(exe) if exe else ""), exe, args
    # 源码态跑的是解释器：投递同目录 pythonw.exe（不带控制台黑框），脚本给绝对路径
    py = sys.executable or ""
    cand = os.path.join(os.path.dirname(py), "pythonw.exe")
    if os.path.isfile(cand):
        py = cand
    try:
        if sys.argv and sys.argv[0]:
            script = os.path.abspath(sys.argv[0])
        else:
            script = os.path.abspath(__file__)
    except Exception:
        script = os.path.abspath(__file__)
    return "AutoPilotKit(分身)", py, '"{}" {}'.format(script, args)


def _child_main_py_pids(sid: int) -> list:
    """子会话里跑 main.py 的解释器进程 pid（源码态判断「分身版已在跑」用）。

    源码态的进程名是 pythonw.exe / python.exe，和别的解释器同名，绝不能只看
    进程名就认定"已经启动了"，必须按命令行里有没有 main.py 确认。
    """
    out = []
    try:
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='python.exe' or Name='pythonw.exe'\" | "
            "Where-Object {{ $_.SessionId -eq {0} -and $_.CommandLine -like '*main.py*' }} | "
            "ForEach-Object {{ $_.ProcessId }}"
        ).format(int(sid))
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=20,
                           creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            s = line.strip()
            if s.isdigit():
                out.append(int(s))
    except Exception:
        pass
    return out


def kill_session_processes(sid: int) -> tuple:
    """强制结束指定会话里的全部进程。只在用户确认注销分身之后调用。"""
    try:
        sid = int(sid)
    except Exception:
        return False, "会话号无效"
    if sid <= 0:
        return False, "会话号无效"
    try:
        r = subprocess.run(
            ["taskkill", "/F", "/T", "/FI", "SESSION eq %d" % sid],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=30,
            creationflags=0x08000000)
        txt = ((r.stdout or "") + (r.stderr or "")).strip()
        return (r.returncode == 0), txt[:300]
    except Exception as e:
        return False, str(e)

# ---------------------------------------------------------------------------
# 分身会话里的开机自启动抑制
#
# 子会话是同一账户登录，Windows 会把 HKCU/HKLM 的 Run 项和"启动"文件夹里的
# 自启动程序在分身里再拉一遍，纯占一份内存。分身只用来挂我们的程序，所以登录
# 后按"自启动清单里登记的程序名"结束命中的进程：只认清单、不按名字乱杀，
# 系统外壳和本程序、BetterGI 一律保留。主会话绝不参与。
# ---------------------------------------------------------------------------
_AUTOSTART_KEEP = {
    "explorer.exe", "dwm.exe", "rdpclip.exe", "ctfmon.exe", "taskhostw.exe",
    "sihost.exe", "fontdrvhost.exe", "shellexperiencehost.exe",
    "startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe",
    "textinputhost.exe", "runtimebroker.exe", "applicationframehost.exe",
    "dllhost.exe", "audiodg.exe", "autopilotkit.exe", "bettergi.exe",
}


def _autostart_name_of(cmd: str) -> tuple:
    """把 Run 项的命令行解析成 (exe 名, 去扩展名主名)，解析不出来返回空串。"""
    try:
        s = str(cmd or "").strip()
        if not s:
            return "", ""
        if s.startswith('"'):
            exe = s[1:].split('"', 1)[0]
        else:
            low = s.lower()
            k = low.find(".exe")
            exe = s[:k + 4] if k > 0 else s.split(" ")[0]
        base = exe.replace("/", "\\").rstrip("\\").split("\\")[-1].strip().lower()
        if not base:
            return "", ""
        return base, (base[:-4] if base.endswith(".exe") else base)
    except Exception:
        return "", ""


def autostart_targets() -> tuple:
    """本机开机自启动登记的程序名 -> (含扩展名集合, 去扩展名集合)。"""
    names, stems = set(), set()

    def _take(cmd):
        a, b = _autostart_name_of(cmd)
        if a:
            names.add(a)
        if b:
            stems.add(b)

    try:
        import winreg
    except Exception:
        winreg = None
    if winreg is not None:
        try:
            hklm = winreg.HKEY_LOCAL_MACHINE
        except Exception:
            hklm = None
        keys = [(winreg.HKEY_CURRENT_USER,
                 r"Software\Microsoft\Windows\CurrentVersion\Run"),
                (winreg.HKEY_CURRENT_USER,
                 r"Software\Microsoft\Windows\CurrentVersion\RunOnce")]
        if hklm is not None:
            keys.append((hklm, r"Software\Microsoft\Windows\CurrentVersion\Run"))
            keys.append((hklm, r"Software\Wow6432Node\Microsoft\Windows\CurrentVersion\Run"))
        for root, sub in keys:
            try:
                with winreg.OpenKey(root, sub) as k:
                    i = 0
                    while True:
                        try:
                            _n, v, _t = winreg.EnumValue(k, i)
                        except OSError:
                            break
                        i += 1
                        _take(v)
            except Exception:
                continue
    for env_key in ("APPDATA", "PROGRAMDATA"):
        folder = os.path.join(os.environ.get(env_key, "") or "",
                              r"Microsoft\Windows\Start Menu\Programs\Startup")
        try:
            for f in os.listdir(folder):
                low = str(f).lower()
                if low.endswith(".exe"):
                    _take(low)
                elif low.endswith(".lnk"):
                    stems.add(low[:-4])
        except Exception:
            continue
    return names, stems


def prune_autostart_in_session(sid, keep_pids=None) -> list:
    """结束指定会话里命中开机自启动清单的进程 -> [(进程名, pid)]。"""
    out = []
    try:
        sid = int(sid)
    except Exception:
        return out
    if sid <= 0:
        return out
    try:
        names, stems = autostart_targets()
    except Exception:
        return out
    if not names and not stems:
        return out
    keep = set(_AUTOSTART_KEEP)
    keep_ids = set()
    if isinstance(keep_pids, (list, tuple, set)):
        for x in keep_pids:
            try:
                keep_ids.add(int(x))
            except Exception:
                pass
    keep_ids.add(os.getpid())
    for name, pid in list_session_processes(sid):
        low = str(name or "").strip().lower()
        if not low:
            continue
        stem = low[:-4] if low.endswith(".exe") else low
        if low in keep or stem in keep:
            continue
        if low not in names and stem not in stems:
            continue
        try:
            ipid = int(str(pid).strip())
        except Exception:
            continue
        if ipid in keep_ids or ipid <= 4:
            continue
        try:
            r = subprocess.run(
                ["taskkill", "/F", "/PID", str(ipid)],
                capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=15,
                creationflags=0x08000000)
            if r.returncode == 0:
                out.append((str(name), ipid))
        except Exception:
            continue
    return out



# ---------------------------------------------------------------------------
# 计划任务「指定会话」运行
#
# schtasks 建出来的任务只会落在创建者的交互式会话（也就是主会话 1），
# 对着分身说"启动到分身"其实每次都会落回主会话。BetterGI 的做法是
# Task Scheduler COM 接口的 IRegisteredTask.RunEx(null, TASK_RUN_USE_SESSION_ID,
# childSessionId, null)，flag 0x4 让任务调度器把进程直接投进指定子会话。
# schtasks CLI 没有这个能力，所以这里用 PowerShell 走同一套 COM 调用来补上。
# ---------------------------------------------------------------------------
_RUNEX_PS = (
    "param($task, $sid)\n"
    "$ErrorActionPreference = 'Stop'\n"
    "$svc = New-Object -ComObject Schedule.Service\n"
    "$svc.Connect()\n"
    "$f = $svc.GetFolder('\\')\n"
    "$t = $f.GetTask($task)\n"
    "$t.RunEx($null, 4, [int]$sid, $null) | Out-Null\n"
    "Write-Output 'OK'\n"
)


def run_task_in_session(task_name: str, sid: int) -> tuple:
    """把已注册的计划任务投进指定会话运行，返回 (ok, 错误说明)。"""
    ps = os.path.join(tempfile.gettempdir(), "apk_runex.ps1")
    try:
        with open(ps, "w", encoding="utf-8-sig") as f:
            f.write(_RUNEX_PS)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps,
             "-task", str(task_name), "-sid", str(int(sid))],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=60,
            creationflags=0x08000000)
    except Exception as e:
        return False, str(e)
    if r.returncode == 0 and "OK" in (r.stdout or ""):
        return True, ""
    return False, (r.stderr or r.stdout or "").strip()[:300] or "RunEx 调用失败"


def _wts_enum_sessions() -> list:
    """枚举会话：[{id, name, state, user}]；失败返回 []。"""
    out = []
    if _WTSAPI32 is None:
        return out
    try:
        pp = ctypes.POINTER(ctypes.c_void_p)
        pcount = wt.DWORD()
        arr = pp()
        if not _WTSAPI32.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(arr), ctypes.byref(pcount)):
            return out

        class WTS_SESSION_INFO(ctypes.Structure):
            _fields_ = [("SessionId", wt.DWORD), ("pWinStationName", wt.LPWSTR), ("State", wt.DWORD)]

        ptr = ctypes.cast(arr, ctypes.POINTER(WTS_SESSION_INFO))
        states = {0: "Active", 1: "Connected", 2: "ConnectQuery", 3: "Shadow", 4: "Disconnected",
                  5: "Idle", 6: "Listen", 7: "Reset", 8: "Down", 9: "Init"}
        for i in range(pcount.value):
            it = ptr[i]
            out.append({
                "id": int(it.SessionId),
                "name": it.pWinStationName or "",
                "state": states.get(int(it.State), str(it.State)),
            })
        try:
            _WTSAPI32.WTSFreeMemory(arr)
        except Exception:
            pass
    except Exception:
        return out
    return out


def service_state(name: str) -> str:
    """服务状态文本，如 RUNNING / STOPPED / UNKNOWN。

    sc query 的 STATE 行格式为 `STATE : 4  RUNNING`，取末段才是状态名。
    """
    try:
        r = subprocess.run(["sc", "query", name], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=8, creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            if line.strip().upper().startswith("STATE"):
                parts = line.split()
                for tok in reversed(parts):
                    if tok.isalpha():
                        return tok.upper()
    except Exception:
        pass
    return "UNKNOWN"


def _sysroot() -> str:
    return os.environ.get("SystemRoot", r"C:\Windows")


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _pick_exe(d: dict, keys, exe_names) -> str:
    """从配置字典里挑一个真实存在的可执行文件路径。"""
    for k in keys:
        v = d.get(k)
        if not isinstance(v, str) or not v:
            continue
        if os.path.isfile(v):
            return v
        if os.path.isdir(v):
            for n in exe_names:
                p = os.path.join(v, n)
                if os.path.isfile(p):
                    return p
    return ""


def _pick_nested(d: dict, section: str, keys, exe_names) -> str:
    """嵌套配置取值：{"bettergi": {"exe": "..."}} 这种结构。"""
    sub = d.get(section)
    if isinstance(sub, dict):
        p = _pick_exe(sub, keys, exe_names)
        if p:
            return p
        for k in keys:
            v = sub.get(k)
            if isinstance(v, str) and os.path.isfile(v):
                return v
    if isinstance(sub, str) and sub:
        if os.path.isfile(sub):
            return sub
        if os.path.isdir(sub):
            for n in exe_names:
                p = os.path.join(sub, n)
                if os.path.isfile(p):
                    return p
    return ""


def app_paths() -> dict:
    """原神 / BetterGI 可执行文件路径。

    依次取：主程序已加载模块的函数 → data/game_launch.json → data/config.json。
    任何一级命中且文件真实存在才算数，找不到就返回空串（不编路径）。
    """
    out = {"game": "", "bettergi": "", "bettergi_dir": "", "log_dir": ""}

    gl = sys.modules.get("game_launch_page")
    if gl is not None:
        for key, fname in (("game", "_game_exe"), ("bettergi", "_bettergi_exe")):
            try:
                f = getattr(gl, fname, None)
                if callable(f):
                    v = f()
                    if isinstance(v, str) and os.path.isfile(v):
                        out[key] = v
            except Exception:
                pass

    dd = _data_dir()
    if not out["bettergi"]:
        d = _read_json(os.path.join(dd, "game_launch.json"))
        out["bettergi"] = _pick_exe(d, ("bettergi_exe", "bettergi_path", "bettergi"),
                                    ("BetterGI.exe",))
        if not out["game"]:
            out["game"] = _pick_exe(
                d, ("game_exe", "genshin_exe", "game_path", "genshin_path", "game"),
                ("YuanShen.exe", "GenshinImpact.exe"))
    if not out["bettergi"] or not out["game"]:
        c = _read_json(os.path.join(dd, "config.json"))
        if not out["bettergi"]:
            out["bettergi"] = (_pick_exe(c, ("bettergi_exe", "bettergi_path"), ("BetterGI.exe",))
                               or _pick_nested(c, "bettergi", ("exe", "path", "exe_path"),
                                               ("BetterGI.exe",)))
        if not out["game"]:
            out["game"] = (_pick_exe(c, ("game_exe", "genshin_exe", "game_path",
                                         "genshin_path"), ("YuanShen.exe", "GenshinImpact.exe"))
                           or _pick_nested(c, "genshin", ("exe", "path", "exe_path"),
                                           ("YuanShen.exe", "GenshinImpact.exe")))

    if out["bettergi"]:
        out["bettergi_dir"] = os.path.dirname(out["bettergi"])
        log_dir = os.path.join(out["bettergi_dir"], "Log")
        out["log_dir"] = log_dir if os.path.isdir(log_dir) else ""
    return out


# ---------------------------------------------------------------------------
# 环境自检：6 项，全部只读
# ---------------------------------------------------------------------------
# status: ok / warn / fail
# block: True 表示该项不通过时不允许启用分身


def _probe_os() -> dict:
    try:
        v = sys.getwindowsversion()
        build, ptype = int(v.build), int(v.product_type)
    except Exception:
        build, ptype = 0, 0
    name = "Windows {}".format("11" if build >= 22000 else ("10" if build >= 10240 else "7-"))
    if build >= 22000:
        name = "Windows 11"
    elif build >= 10240:
        name = "Windows 10"
    prod = {1: "专业版/家庭版", 2: "域控制器", 3: "服务器"}.get(ptype, str(ptype))
    # 家庭版判定：EditionID
    ok_e, edition = reg_get(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "EditionID")
    edition = edition if ok_e else ""
    home = isinstance(edition, str) and "Home" in edition
    if build and build < 9200:
        return {"status": "fail", "value": name, "detail": "系统版本过低，桌面分身需 Win8+/Win10+"}
    if ptype == 1 and home:
        return {"status": "fail", "value": "{} {}".format(name, edition),
                "detail": "家庭版不支持 RDP 子会话，桌面分身不可用"}
    if build < 17763:
        return {"status": "warn", "value": "{} ({})".format(name, build),
                "detail": "Win10 1809 以下版本分身稳定性较差，建议 1903 以上"}
    return {"status": "ok", "value": "{} {} Build {}".format(name, edition or prod, build),
            "detail": "系统版本满足子会话要求"}


def _probe_termservice() -> dict:
    st = service_state("TermService")
    if st == "RUNNING":
        return {"status": "ok", "value": "TermService 正在运行", "detail": "远程桌面服务正常"}
    if st == "STOPPED":
        return {"status": "fail", "value": "TermService 已停止",
                "detail": "需启动「Remote Desktop Services」服务后才能创建分身会话",
                "fix": "启动服务"}
    return {"status": "warn", "value": "TermService 状态：{}".format(st),
            "detail": "无法确认远程桌面服务状态"}


def _probe_rdp_enabled() -> dict:
    ok, v = reg_get(winreg.HKEY_LOCAL_MACHINE, _TS_REG, "fDenyTSConnections")
    if not ok:
        return {"status": "warn", "value": "未读到 fDenyTSConnections",
                "detail": "注册表项缺失，按未开启处理", "fix": "开启远程桌面"}
    if int(v or 0) == 0:
        return {"status": "ok", "value": "远程桌面已允许", "detail": "fDenyTSConnections=0"}
    return {"status": "fail", "value": "远程桌面被关闭",
            "detail": "fDenyTSConnections=1，分身画面（RDP 回环）无法连接",
            "fix": "开启远程桌面"}


def _probe_child_sessions() -> dict:
    if _WTSAPI32 is None:
        return {"status": "fail", "value": "wtsapi32.dll 不可用", "detail": "系统缺少子会话 API"}
    try:
        _WTSAPI32.WTSEnableChildSessions
        _WTSAPI32.WTSIsChildSessionsEnabled
    except AttributeError:
        return {"status": "fail", "value": "系统未导出子会话 API",
                "detail": "需 Windows 8 / Server 2012 及以上版本"}
    sid = wts_child_session_id()
    if sid:
        return {"status": "ok", "value": "子会话运行中（会话号 {}）".format(sid),
                "detail": "由 WTS 会话表枚举得到，未使用会崩的 WTSGetChildSessionId"}
    # 以系统真实开关为准（WTSIsChildSessionsEnabled 直接问系统），
    # 不再拿"wtsapi32 有没有导出这个函数"当"已启用"——那个判据恒真，会一路误报绿
    if child_sessions_enabled():
        return {"status": "ok",
                "value": "子会话已启用（当前无活动会话，开画面时自动创建）",
                "detail": "WTSIsChildSessionsEnabled 返回已启用"}
    return {"status": "warn", "value": "子会话未启用",
            "detail": "打开画面时会自动调 WTSEnableChildSessions 开启（{}）".format(
                "当前已是管理员" if is_admin()
                else "需管理员权限，请以管理员身份运行本程序"),
            "fix": "启用分身"}


def _probe_rdp_stack() -> dict:
    termsrv = os.path.join(_sysroot(), "System32", "termsrv.dll")
    mstsc = os.path.join(_sysroot(), "System32", "mstsc.exe")
    mstscax = os.path.join(_sysroot(), "System32", "mstscax.dll")
    miss = [n for n, p in (("termsrv.dll", termsrv), ("mstsc.exe", mstsc),
                           ("mstscax.dll", mstscax)) if not os.path.isfile(p)]
    if miss:
        return {"status": "fail", "value": "缺少 " + "、".join(miss),
                "detail": "RDP 组件不完整（精简系统常见），分身画面无法显示"}
    ok, dll = reg_get(winreg.HKEY_LOCAL_MACHINE,
                      r"SYSTEM\CurrentControlSet\Services\TermService\Parameters", "ServiceDll")
    dll = str(dll or "")
    if "rdpwrap" in dll.lower():
        return {"status": "warn", "value": "检测到 RDP Wrapper",
                "detail": "ServiceDll={}，多用户补丁可能干扰子会话，建议卸载".format(dll)}
    if ok and "termsrv.dll" not in dll.lower():
        return {"status": "warn", "value": "ServiceDll 非标准",
                "detail": "ServiceDll={}".format(dll)}
    return {"status": "ok", "value": "RDP 组件齐全", "detail": "termsrv/mstsc/mstscax 均存在"}


def _probe_password_login() -> dict:
    """对照 BetterGI 的 hello-only 检测。

    DevicePasswordLessBuildVersion=2 表示"仅允许 Windows Hello 登录"，
    此时系统会拒绝用账户密码做远程/网络身份验证，表现就是画面里提示
    密码错误，或免密 .rdp 怎么都登不上。BetterGI 环境修复会把它改回 0。
    """
    path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device"
    ok, v = reg_get(winreg.HKEY_LOCAL_MACHINE, path, "DevicePasswordLessBuildVersion")
    if not ok:
        return {"status": "ok", "value": "密码登录可用",
                "detail": "未限制 Windows Hello（该项不存在即允许密码登录）"}
    try:
        ver = int(v)
    except Exception:
        ver = -1
    if ver == 2:
        return {"status": "fail", "value": "仅允许 Windows Hello 登录",
                "detail": "DevicePasswordLessBuildVersion=2，系统会拒绝账户密码"
                          "远程登录，分身画面登录必然失败，需改回 0",
                "fix": "允许密码"}
    return {"status": "ok", "value": "密码登录可用",
            "detail": "DevicePasswordLessBuildVersion={}".format(ver)}


def _probe_port() -> dict:
    ok, v = reg_get(winreg.HKEY_LOCAL_MACHINE,
                    _TS_REG + r"\WinStations\RDP-Tcp", "PortNumber")
    port = int(v) if ok and isinstance(v, int) else DEFAULT_RDP_PORT
    if port == DEFAULT_RDP_PORT:
        return {"status": "ok", "value": "RDP 端口 {}".format(port), "detail": "使用默认端口"}
    return {"status": "warn", "value": "RDP 端口 {}（非默认）".format(port),
            "detail": "已按该端口建立回环连接"}


_PROBES = [
    ("os", "系统版本", _probe_os, True),
    ("termservice", "远程桌面服务", _probe_termservice, True),
    ("rdp", "远程桌面允许", _probe_rdp_enabled, True),
    ("hello", "密码登录", _probe_password_login, False),
    ("child", "子会话能力", _probe_child_sessions, True),
    ("stack", "RDP 组件完整", _probe_rdp_stack, True),
    ("port", "回环端口", _probe_port, False),
]


def probe_all() -> list:
    """跑全部检测，返回 [{key,name,status,value,detail,fix,block}]。"""
    out = []
    for key, name, fn, block in _PROBES:
        try:
            r = fn()
        except Exception as e:
            r = {"status": "warn", "value": "检测异常", "detail": str(e)}
        r = dict(r)
        r.update({"key": key, "name": name, "block": block})
        out.append(r)
    return out


# ---------------------------------------------------------------------------
# 失败判定：BetterGI 日志信号（取自本机真实日志统计，不含推测关键词）
# ---------------------------------------------------------------------------
# (标签, 正则, 是否可安全自动重试)
FAIL_PATTERNS = [
    ("地图追踪出错", r"执行地图追踪时候发生错误", True),
    ("越界异常", r"IndexOutOfRangeException", True),
    ("任务被取消", r"TaskCanceledException", False),
    ("地脉花失败", r"自动地脉花执行失败", False),
    ("地脉花终止", r"地脉花处理失败\s*\(重试\d+/\d+\)", False),
    ("任务启动失败", r"任务启动失败[:：]\s*当前存在正在运行中的独立任务", True),
    ("拾取异常", r"拾取周边物品异常", True),
    ("截图失败", r"截图失败!", True),
    ("任务取消退出", r"任务被取消，退出执行", False),
    ("导航超时", r"导航超时，正在重试\s*\(\d+/\d+\)", True),
]

# 真实日志里高频出现但**不代表失败**的噪声（必须排除，否则误判）
NOISE_PATTERNS = [
    r"战斗操作中断[:：]取消自动任务",
    r"状态为禁用，跳过执行",
    r"未找到图标，等待一下",
    r"未识别到战斗结束",
    r"一条龙和配置组任务结束",
    r"一条龙任务执行[:：]\s*\d+/\d+",
]

from pathlib import Path

# BetterGI 日志里的账号切换行：「切换账号：xxx」/「切换账号:xxx」
ACC_HINT_RE = re.compile(r"切换账号[:：]\s*(\S+)")


def _emit_phone(event, account="", result="", detail="",
                account_key=None, urgent=None):
    """手机通知（notify 模块）投递出口。

    通知模块缺失 / 未配置渠道 / 发送异常一律吞掉返回 False，
    绝不因为推送失败影响桌面分身的主流程。account_key 缺省时按 account
    当账号绑定键（未绑定就不发，不落到别人的配置里）。
    """
    try:
        from notify import emit as _emit
        return _emit(event, account=account, result=result, detail=detail,
                     account_key=account_key, urgent=urgent)
    except Exception:
        return False


def classify_line(line: str):
    """返回 (标签, 是否可安全重试) 或 None。噪声优先排除。"""
    if not line:
        return None
    for p in NOISE_PATTERNS:
        if re.search(p, line):
            return None
    for label, pat, safe in FAIL_PATTERNS:
        if re.search(pat, line):
            return label, safe
    return None


def find_log_dir(preferred: str = "") -> str:
    """BetterGI 日志目录：优先配置，其次安装目录 / Log。"""
    if preferred and os.path.isdir(preferred):
        return preferred
    ap = app_paths()
    if ap.get("log_dir"):
        return ap["log_dir"]
    return ""


def latest_log_file(log_dir: str) -> str:
    """日志目录里最新的 .log（BetterGI 按天分文件）。"""
    if not log_dir or not os.path.isdir(log_dir):
        return ""
    best, best_t = "", 0.0
    try:
        for fn in os.listdir(log_dir):
            if not fn.lower().endswith(".log"):
                continue
            p = os.path.join(log_dir, fn)
            try:
                t = os.path.getmtime(p)
            except Exception:
                continue
            if t > best_t:
                best, best_t = p, t
    except Exception:
        return ""
    return best


def append_record(rec: dict):
    """运行记录：jsonl 追加，超出上限时截断保留最近 N 条。"""
    _mkdirs(_RECORD_DIR)
    try:
        rec = dict(rec)
        rec.setdefault("ts", time.strftime("%Y-%m-%d %H:%M:%S"))
        with open(_RECORD_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        return
    try:
        cfg = load_cfg()
        mx = int(cfg.get("record_max", 200) or 200)
        with open(_RECORD_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) > mx:
            with open(_RECORD_PATH, "w", encoding="utf-8") as f:
                f.writelines(lines[-mx:])
    except Exception:
        pass


def load_records(limit: int = 100) -> list:
    out = []
    try:
        with open(_RECORD_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return []
    return out[-limit:][::-1]


# ---------------------------------------------------------------------------
# 自绘基础控件（零 QSS）
# ---------------------------------------------------------------------------
class _Label(QLabel):
    def __init__(self, text="", size=11, bold=False, color_key="C_TEXT",
                 wrap=False, parent=None):
        super().__init__(text, parent)
        self._size = size
        self._bold = bold
        self._color_key = color_key
        if wrap:
            self.setWordWrap(True)
            # 中文有下伸部，换行后末行会贴控件底被切掉 1~2 px，留出底边余量
            self.setContentsMargins(0, 0, 0, 2)
            # 竖向不可压缩：换行标签的 minimumSizeHint 只有一行高，滚动区内
            # 一旦空间不足就被压扁，多行文字直接被裁掉。改为 Minimum 后
            # 布局以 sizeHint（完整行数高度）作为下限，页面靠滚动条承接。
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        else:
            # 与 _Btn 的 26px 行高对齐：单行标签撑满行高并垂直居中，
            # 否则同一行里「标签 + 按钮」的文字基线相差 6px，看起来上下串行
            self.setMinimumHeight(26)
        self._apply()

    def _apply(self):
        t = _tk()
        f = self.font()
        f.setPixelSize(self._size)
        f.setBold(self._bold)
        self.setFont(f)
        p = self.palette()
        col = QColor(t.get(self._color_key, t["C_TEXT"]))
        p.setColor(QPalette.WindowText, col)
        p.setColor(QPalette.Text, col)
        self.setPalette(p)

    def set_color_key(self, key):
        self._color_key = key
        self._apply()


def _repaint_hover(w):
    """鼠标进出的高亮变化立刻同步重绘。

    画面窗口的下半部压着 RDP 的原生子窗口，Qt 的 update() 是异步排队的，
    脏区被原生子窗口一起刷新时经常"排到队尾就没上去"，用户看到的现象就是
    hover 看不出高亮、但点击功能都正常。repaint() 是同步绘制，直接上屏；
    这条只在鼠标进出按钮时触发（低频），不会拖慢画面。
    """
    try:
        w.repaint()
    except Exception:
        pass
    par = w.parentWidget()
    if par is not None:
        try:
            par.repaint()
        except Exception:
            pass
    try:
        win = w.window()
        if win is not None and win is not par:
            win.repaint()
    except Exception:
        pass
    # 最后再让 Windows 立刻把窗口自身刷一遍：RDP 控件用 DX 输出画在同一
    # 个窗口里，Qt 排队的重绘偶尔会被它的刷新顶掉，只刷窗口自身不动原生
    # 子窗口，所以画面不会闪。
    try:
        hwnd = int(w.window().winId() or 0)
        if hwnd:
            _USER32.RedrawWindow(hwnd, None, None,
                                 _RDW_INVALIDATE | _RDW_UPDATENOW)
    except Exception:
        pass


class _Btn(QAbstractButton):
    """自绘按钮：kind=primary 主色实心 / plain 底板 / danger 危险色。"""

    def __init__(self, text="", kind="plain", parent=None, pad_x=12, h=26):
        super().__init__(parent)
        self.setText(text)
        self._kind = kind
        self._pad_x = pad_x
        self._hover = False
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(h)

    def set_kind(self, kind):
        self._kind = kind
        self.update()

    def enterEvent(self, e):
        self._hover = True
        _repaint_hover(self)
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        _repaint_hover(self)
        super().leaveEvent(e)

    def sizeHint(self):
        f = self.font()
        f.setPixelSize(11)
        fm = QFontMetrics(f)
        from PySide6.QtCore import QSize
        return QSize(fm.horizontalAdvance(self.text()) + self._pad_x * 2 + 4, self.height())

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        enabled = self.isEnabled()
        if self._kind == "primary":
            bg = QColor(t["C_EDIT"] if enabled else t["C_DIS_BG"])
            # 主色实心底上必须用白字：浅色主题的 C_TEXT 是 #303133，
            # 配 #409EFF 蓝底对比度不足（深色主题下恰好是白字所以没暴露）。
            fg = QColor("#FFFFFF" if enabled else t["C_DIS_T"])
            border = None
        elif self._kind == "danger":
            bg = QColor(t["C_DEL"] if enabled else t["C_DIS_BG"])
            fg = QColor("#FFFFFF" if enabled else t["C_DIS_T"])
            border = None
        else:
            bg = QColor(t["C_BTN_H"] if enabled else t["C_DIS_BG"])
            fg = QColor(t["C_TEXT"] if enabled else t["C_DIS_T"])
            # 描边走 C_LINE：写死的半透明灰在浅色主题下过淡，按钮轮廓会消失
            border = QColor(t["C_LINE"])
        if enabled and self._hover:
            bg = bg.lighter(112) if t.get("_dark") else bg.darker(105)
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(r, 4, 4)
        if border is not None:
            p.setPen(QPen(border, 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r, 4, 4)
        p.setPen(fg)
        f = self.font()
        f.setPixelSize(11)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, self.text())


class _IconBtn(QAbstractButton):
    """标题栏图标按钮：项目 assets 图标 + hover 底板，active 高亮，danger 悬停变红。

    画面窗口顶部功能栏与窗口控制区专用（替代文字按钮），尺寸紧凑、图标居中，
    符合桌面端标题栏的常规做法。图标为空的自动退化为纯底板按钮。
    """

    def __init__(self, icon=None, tip="", tone="normal", w=30, h=26,
                 icon_size=16, parent=None):
        super().__init__(parent)
        self._tone = tone            # normal / danger
        self._hover = False
        self._active = False
        self._icon_size = int(icon_size)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedSize(w, h)
        self.setIconSize(QSize(self._icon_size, self._icon_size))
        if icon is not None:
            self.setIcon(icon)
        if tip:
            self.setToolTip(tip)

    def set_active(self, on):
        on = bool(on)
        if on != self._active:
            self._active = on
            self.update()

    def enterEvent(self, e):
        self._hover = True
        _repaint_hover(self)
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        _repaint_hover(self)
        super().leaveEvent(e)

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        bg = None
        # underMouse() 兜底：极少数情况下 enterEvent 被宿主窗口吞掉，
        # 这里按真实鼠标位置再判一次，避免"鼠标明明在上面却没高亮"
        hot = bool(self._hover) or bool(self.underMouse())
        if self._tone == "danger":
            if hot:
                bg = QColor(t.get("C_DEL") or "#c0392b")
        elif hot or self._active:
            bg = QColor(t.get("C_BTN_H") or "#2a2a31")
        if bg is not None:
            p.setPen(Qt.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 4, 4)
        ic = self.icon()
        if ic is None or ic.isNull():
            return
        s = self._icon_size
        r = QRect(int((self.width() - s) / 2.0), int((self.height() - s) / 2.0), s, s)
        mode = QIcon.Normal if self.isEnabled() else QIcon.Disabled
        # danger 悬停时红底上换成白色图标，保证对比度
        if self._tone == "danger" and hot:
            white = getattr(self, "_white_icon", None)
            if white is not None and not white.isNull():
                ic = white
        ic.paint(p, r, Qt.AlignCenter, mode, QIcon.Off)


class _Switch(QAbstractButton):
    """自绘开关：44x22，选中主色。"""

    def __init__(self, checked=False, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(bool(checked))
        self.setFixedSize(40, 20)
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        on = self.isChecked()
        # 关断轨道不能用 C_INPUT：浅色主题下 C_INPUT 是纯白，压在白色卡片上
        # 整条轨道直接消失，只剩一个白圆点。按主题取一档中间灰。
        off = "#BFC4CC" if not t.get("_dark") else "#6E6E6E"
        bg = QColor(t["C_EDIT"] if on else off)
        if not self.isEnabled():
            bg = QColor(t["C_DIS_BG"])
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(0, 1, self.width(), self.height() - 2), 9, 9)
        p.setBrush(QColor("#FFFFFF" if self.isEnabled() else t["C_DIS_T"]))
        d = 14
        x = self.width() - d - 3 if on else 3
        p.drawEllipse(QRectF(x, 3, d, d))


class _PageScroll(QScrollArea):
    """桌面分身页专用滚动区（原生滚动）。

    主窗口已改为普通不透明窗口，QAbstractScrollArea 的位图位移可被 DWM 正常
    合成，无需自绘视口或绕开父类实现。
    """

    pass


class _Card(QWidget):
    """圆角卡片：标题行 31px + 分隔线 + 内容区。"""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._radius = 8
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
        bl = QVBoxLayout(self.body)
        bl.setContentsMargins(12, 8, 12, 10)
        bl.setSpacing(6)
        self.body_layout = bl
        outer.addWidget(self.body, 1)

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["C_LOG"]))
        p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()),
                          self._radius, self._radius)
        # 边框/分隔线用 C_LINE：写死的半透明灰在浅色主题（白卡压白底）下
        # 几乎看不见，卡片会连成一片。
        p.setPen(QPen(QColor(t["C_LINE"]), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1),
                          self._radius, self._radius)
        p.drawLine(11, 31, self.width() - 11, 31)


class _Dot(QWidget):
    """状态圆点：ok 绿 / warn 橙 / fail 红 / idle 灰。"""

    COLORS = {"ok": "#59C871", "warn": "#E6A23C", "fail": "#F56C6C", "idle": "#8A8A8A"}

    def __init__(self, status="idle", parent=None):
        super().__init__(parent)
        self._status = status
        self.setFixedSize(12, 12)

    def set_status(self, s):
        self._status = s
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self.COLORS.get(self._status, "#8A8A8A")))
        p.drawEllipse(QRectF(2, 2, 8, 8))


# ---------------------------------------------------------------------------
# 画面宿主：启动 mstsc 连回环地址并尝试把窗口嵌进来
# ---------------------------------------------------------------------------
_USER32 = ctypes.WinDLL("user32.dll", use_last_error=True)

_GWL_STYLE = -16
_WS_CHILD = 0x40000000
_WS_VISIBLE = 0x10000000
_WS_POPUP = 0x80000000
_WS_CAPTION = 0x00C00000
_WS_THICKFRAME = 0x00040000

# 64 位下句柄是高 32 位可能非零的指针，必须显式声明签名，否则会被截断
_USER32.SetParent.argtypes = [wt.HWND, wt.HWND]
_USER32.SetParent.restype = wt.HWND
_USER32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
_USER32.GetWindowLongW.restype = ctypes.c_long
_USER32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_long]
_USER32.SetWindowLongW.restype = ctypes.c_long
_USER32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_int, wt.UINT]
_USER32.SetWindowPos.restype = wt.BOOL
_USER32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_USER32.ShowWindow.restype = wt.BOOL
_USER32.MoveWindow.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wt.BOOL]
_USER32.MoveWindow.restype = wt.BOOL
_USER32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_USER32.PostMessageW.restype = wt.BOOL
_USER32.EnableWindow.argtypes = [wt.HWND, wt.BOOL]
_USER32.EnableWindow.restype = wt.BOOL
_USER32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_USER32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_USER32.IsWindowEnabled.argtypes = [wt.HWND]
_USER32.IsWindowEnabled.restype = wt.BOOL

# 嵌入重影修复所需：扩展样式 / 合成属性 / 重绘
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_LWA_ALPHA = 0x00000002
_SWP_FRAMECHANGED = 0x0020
_SWP_SHOWWINDOW = 0x0040
_RDW_INVALIDATE = 0x0001
_RDW_ALLCHILDREN = 0x0080
_RDW_UPDATENOW = 0x0100
# 窗口姿态控制补充常量（浮窗 / 置顶 / 16:9 纠偏）
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_WS_OVERLAPPEDWINDOW = 0x00CF0000
_SW_HIDE = 0
_SW_SHOW = 5
_SW_MAXIMIZE = 3
_SW_RESTORE = 9
_WM_CLOSE = 0x0010
_GWL_STYLE = -16
_USER32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.DWORD, ctypes.c_byte, wt.DWORD]
_USER32.SetLayeredWindowAttributes.restype = wt.BOOL
_USER32.RedrawWindow.argtypes = [wt.HWND, ctypes.c_void_p, wt.HWND, wt.UINT]
_USER32.RedrawWindow.restype = wt.BOOL
# 输入捕获窗口标题：BetterGI 用它隔离子会话与主桌面的键鼠
_INPUT_CAPTURE_TITLE = "Input Capture Window"


def _find_input_capture() -> int:
    """查找子会话里的 Input Capture Window，返回 hwnd（找不到返回 0）。"""
    found = [0]
    try:
        EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        buf = ctypes.create_unicode_buffer(512)

        def _cb(hwnd, _l):
            _USER32.GetWindowTextW(hwnd, buf, 512)
            if buf.value.strip() == _INPUT_CAPTURE_TITLE:
                found[0] = int(hwnd)
                return False
            return True

        _USER32.EnumWindows(EnumProc(_cb), 0)
    except Exception:
        return 0
    return found[0]


_USER32.EnableWindow.argtypes = [wt.HWND, wt.BOOL]
_USER32.EnableWindow.restype = wt.BOOL
_USER32.IsWindow.argtypes = [wt.HWND]
_USER32.IsWindow.restype = wt.BOOL
_USER32.IsWindowEnabled.argtypes = [wt.HWND]
_USER32.IsWindowEnabled.restype = wt.BOOL


def screen_input_state(hwnd: int) -> bool:
    """画面窗口当前是否接受键鼠（True=可操作 / 控制模式）。"""
    hwnd = int(hwnd or 0)
    if not hwnd or not _USER32.IsWindow(hwnd):
        return False
    try:
        return bool(_USER32.IsWindowEnabled(hwnd))
    except Exception:
        return False


def set_input_capture(on: bool, hwnd: int = 0) -> tuple:
    """开关画面窗口的键鼠接管：返回 (ok, 提示)。

    旧实现去本进程枚举标题为 Input Capture Window 的窗口 —— 那个窗口是
    BetterGI 在分身（另一个登录会话）里创建的，EnumWindows 跨不了会话，永远
    找不到，于是「观看模式」点了只会弹一句未找到，画面照样能操作。

    落在本程序里，1:1 生效的做法是直接禁用承载画面的 mstsc 窗口：窗口被
    禁用后鼠标点不进去、也拿不到焦点，键鼠自然进不了分身；画面本身由 RDP
    控件刷新，不受窗口启用状态影响，照常可看。

    真实结果以 IsWindowEnabled 回读为准，不看 EnableWindow 的返回值
    （它返回 0 只表示「状态没变化」）。
    """
    hwnd = int(hwnd or 0)
    if not hwnd:
        hwnd = _find_input_capture()
    if not hwnd or not _USER32.IsWindow(hwnd):
        return False, "画面还没连上，无法切换观看 / 控制模式"
    want = bool(on)
    try:
        _USER32.EnableWindow(hwnd, want)
    except Exception as e:
        return False, "切换输入状态失败：{}".format(e)
    real = screen_input_state(hwnd)
    if real != want:
        return False, "切换未生效（画面窗口当前仍为{}）".format(
            "可操作" if real else "不可操作")
    return True, ("已切到控制模式：键鼠可操作分身" if want
                  else "已切到观看模式：画面仅可观看，键鼠不会进分身")


def _enum_rdp_windows() -> dict:
    """枚举 TscShellContainerClass 顶层窗口：{hwnd: pid}。"""
    out = {}
    try:
        EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        buf = ctypes.create_unicode_buffer(256)

        def _cb(hwnd, _l):
            _USER32.GetClassNameW(hwnd, buf, 256)
            if buf.value == "TscShellContainerClass":
                pid = wt.DWORD()
                _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out[int(hwnd)] = int(pid.value)
            return True

        _USER32.EnumWindows(EnumProc(_cb), 0)
    except Exception:
        return out
    return out


# ---------------------------------------------------------------------------
# 光标 / 键盘 / 前台窗口：游戏鼠标转发与组合键下发所需
# ---------------------------------------------------------------------------
_USER32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_USER32.SetCursorPos.restype = wt.BOOL
_USER32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
_USER32.GetCursorPos.restype = wt.BOOL
_USER32.ClipCursor.argtypes = [ctypes.POINTER(wt.RECT)]
_USER32.ClipCursor.restype = wt.BOOL
_USER32.GetForegroundWindow.argtypes = []
_USER32.GetForegroundWindow.restype = wt.HWND
_USER32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_USER32.GetWindowThreadProcessId.restype = wt.DWORD
_USER32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_USER32.GetAsyncKeyState.restype = ctypes.c_short
_USER32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
_USER32.GetWindowRect.restype = wt.BOOL
_USER32.IsWindow.argtypes = [wt.HWND]
_USER32.IsWindow.restype = wt.BOOL
_USER32.SetForegroundWindow.argtypes = [wt.HWND]
_USER32.SetForegroundWindow.restype = wt.BOOL
_USER32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
_USER32.GetClientRect.restype = wt.BOOL
_USER32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
_USER32.ClientToScreen.restype = wt.BOOL
_USER32.SetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR]
_USER32.SetWindowTextW.restype = wt.BOOL

# ---- 嵌入子窗口的滚轮转发 ----
# mstsc 被 SetParent 进来后，它的原生子窗口会吞掉 WM_MOUSEWHEEL：鼠标停在画面区
# 上时滚轮完全不动页面，只有画面区外的一小块能滚。子类化这些子窗口，把滚轮换算成
# 页面滚动区的 value 变化。
_WM_MOUSEWHEEL = 0x020A
_SUBCLASS_ID = 0xA17
_WHEEL_TARGETS = {}
_WHEEL_KEEPALIVE = []


def _wheel_subclass_proc(hwnd, msg, wparam, lparam, uId, dwRefData):
    if msg == _WM_MOUSEWHEEL:
        try:
            host = _WHEEL_TARGETS.get(int(hwnd or 0))
            if host is not None and host.forward_wheel(int(wparam or 0)):
                return 0
        except Exception:
            pass
    try:
        return _COMCTL32.DefSubclassProc(hwnd, msg, wparam, lparam)
    except Exception:
        return 0


try:
    _COMCTL32 = ctypes.WinDLL("comctl32.dll", use_last_error=True)
    _COMCTL32.SetWindowSubclass.argtypes = [wt.HWND, ctypes.c_void_p,
                                            ctypes.c_size_t, ctypes.c_size_t]
    _COMCTL32.SetWindowSubclass.restype = wt.BOOL
    _COMCTL32.DefSubclassProc.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _COMCTL32.DefSubclassProc.restype = ctypes.c_void_p
    _USER32.EnumChildWindows.argtypes = [wt.HWND, ctypes.c_void_p, wt.LPARAM]
    _USER32.EnumChildWindows.restype = wt.BOOL
    _WHEEL_SUBCLASS_PROC = ctypes.WINFUNCTYPE(
        ctypes.c_void_p, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM,
        ctypes.c_size_t, ctypes.c_size_t)(_wheel_subclass_proc)
    _WHEEL_KEEPALIVE.append(_WHEEL_SUBCLASS_PROC)
except Exception:
    _COMCTL32 = None
    _WHEEL_SUBCLASS_PROC = None

_VK_MENU = 0x12
_VK_SHIFT = 0x10
_VK_CONTROL = 0x11
_VK_LWIN = 0x5B
_VK_ESCAPE = 0x1B
_KEYEVENTF_KEYUP = 0x0002


def foreground_pid() -> int:
    """当前前台窗口所属进程号，取不到返回 0。"""
    try:
        hwnd = _USER32.GetForegroundWindow()
        if not hwnd:
            return 0
        pid = wt.DWORD()
        _USER32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def send_keys(vk_list, win_down=False) -> tuple:
    """向当前前台窗口下发组合键（如 Win+D / Ctrl+Alt+End）。

    用 SendInput 合成键盘事件而不是 keybd_event：后者在部分系统上会被
    UIPI 丢弃，且无法一次性保证按下/抬起的原子性。
    """
    try:
        user32 = _USER32
        keys = []
        mods = list(vk_list[:-1])
        main = vk_list[-1]
        if win_down:
            mods = [_VK_LWIN] + mods
        for k in mods:
            keys.append((k, 0))
        keys.append((main, 0))
        keys.append((main, _KEYEVENTF_KEYUP))
        for k in reversed(mods):
            keys.append((k, _KEYEVENTF_KEYUP))
        n = len(keys)
        class _KBD(ctypes.Structure):
            _fields_ = [("wVk", wt.USHORT), ("wScan", wt.USHORT),
                        ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                        ("dwExtraInfo", ctypes.c_void_p)]
        class _IN(ctypes.Structure):
            _fields_ = [("type", wt.DWORD), ("ki", _KBD), ("pad", ctypes.c_byte * 8)]
        arr = (_IN * n)()
        for i, (vk, fl) in enumerate(keys):
            arr[i].type = 1
            arr[i].ki.wVk = vk
            arr[i].ki.dwFlags = fl
        sent = user32.SendInput(n, ctypes.byref(arr), ctypes.sizeof(_IN))
        if sent != n:
            return False, "SendInput 只送出了 {}/{} 个按键".format(sent, n)
        return True, "已发送组合键"
    except Exception as e:
        return False, "发送组合键失败：{}".format(e)


# ---------------------------------------------------------------------------
# 登录凭据：Windows 凭据管理器 + DPAPI 加密 .rdp（免在 mstsc 里手输密码）
# ---------------------------------------------------------------------------
_ADVAPI32 = ctypes.WinDLL("advapi32.dll", use_last_error=True)
_CRED_TYPE_GENERIC = 1
_CRED_TYPE_DOMAIN_PASSWORD = 2
_CRED_PERSIST_LOCAL_MACHINE = 2
_CRED_NAME = "AutoPilotKit/ChildSession"


class _FILETIME_S(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wt.DWORD), ("dwHighDateTime", wt.DWORD)]


class _CRED_ATTR(ctypes.Structure):
    _fields_ = [("Keyword", wt.LPWSTR), ("Flags", wt.DWORD),
                ("ValueSize", wt.DWORD), ("Value", ctypes.POINTER(ctypes.c_byte))]


class _CREDENTIAL_S(ctypes.Structure):
    _fields_ = [
        ("Flags", wt.DWORD), ("Type", wt.DWORD), ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR), ("LastWritten", _FILETIME_S),
        ("CredentialBlobSize", wt.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
        ("Persist", wt.DWORD), ("AttributeCount", wt.DWORD),
        ("Attributes", ctypes.POINTER(_CRED_ATTR)),
        ("TargetAlias", wt.LPWSTR), ("UserName", wt.LPWSTR),
    ]


_ADVAPI32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIAL_S), wt.DWORD]
_ADVAPI32.CredWriteW.restype = wt.BOOL
_ADVAPI32.CredReadW.argtypes = [wt.LPWSTR, wt.DWORD, wt.DWORD,
                                ctypes.POINTER(ctypes.POINTER(_CREDENTIAL_S))]
_ADVAPI32.CredReadW.restype = wt.BOOL
_ADVAPI32.CredDeleteW.argtypes = [wt.LPWSTR, wt.DWORD, wt.DWORD]
_ADVAPI32.CredDeleteW.restype = wt.BOOL
_ADVAPI32.CredFree.argtypes = [ctypes.c_void_p]
_ADVAPI32.CredFree.restype = None


def cred_write(name: str, user: str, pwd: str, ctype: int = _CRED_TYPE_GENERIC) -> tuple:
    """写入一条凭据。返回 (ok, 提示)。"""
    try:
        blob = pwd.encode("utf-16-le")
        buf = ctypes.create_string_buffer(blob, len(blob))
        cred = _CREDENTIAL_S()
        cred.Flags = 0
        cred.Type = int(ctype)
        cred.TargetName = name
        cred.Comment = "AutoPilotKit 桌面分身登录"
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))
        cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = user
        ok = bool(_ADVAPI32.CredWriteW(ctypes.byref(cred), 0))
        if not ok:
            return False, "CredWrite 失败（错误码 {}）".format(ctypes.get_last_error())
        return True, "凭据已写入：{}".format(name)
    except Exception as e:
        return False, "写入凭据失败：{}".format(e)


def cred_read(name: str) -> dict:
    """读取凭据，返回 {'user':..,'pwd':..} 或 {}。"""
    p = ctypes.POINTER(_CREDENTIAL_S)()
    try:
        ok = bool(_ADVAPI32.CredReadW(name, _CRED_TYPE_GENERIC, 0, ctypes.byref(p)))
        if not ok:
            ok = bool(_ADVAPI32.CredReadW(name, _CRED_TYPE_DOMAIN_PASSWORD, 0,
                                          ctypes.byref(p)))
        if not ok:
            return {}
        c = p.contents
        size = int(c.CredentialBlobSize)
        raw = ctypes.string_at(ctypes.cast(c.CredentialBlob, ctypes.c_void_p), size)
        pwd = raw.decode("utf-16-le", "ignore").rstrip("\x00")
        return {"user": c.UserName or "", "pwd": pwd}
    except Exception:
        return {}
    finally:
        try:
            if p:
                _ADVAPI32.CredFree(p)
        except Exception:
            pass


def cred_delete(name: str) -> tuple:
    """删除凭据（两种类型都试），返回 (ok, 提示)。"""
    done = False
    for t in (_CRED_TYPE_GENERIC, _CRED_TYPE_DOMAIN_PASSWORD):
        try:
            if _ADVAPI32.CredDeleteW(name, t, 0):
                done = True
        except Exception:
            pass
    if done:
        return True, "已删除凭据：{}".format(name)
    return False, "凭据不存在或删除失败：{}".format(name)


def cred_exists(name: str) -> bool:
    d = cred_read(name)
    return bool(d.get("pwd"))


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


_CRYPTPROTECT_UI_FORBIDDEN = 0x1
# DPAPI 在 crypt32.dll，不在 advapi32（凭据 API 才在 advapi32）
_CRYPT32 = ctypes.WinDLL("crypt32.dll", use_last_error=True)
_CRYPT32.CryptProtectData.argtypes = [
    ctypes.POINTER(_DATA_BLOB), wt.LPWSTR, ctypes.POINTER(_DATA_BLOB),
    ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_DATA_BLOB)]
_CRYPT32.CryptProtectData.restype = wt.BOOL


def dpapi_encrypt(text: str) -> str:
    """用当前用户 DPAPI 加密，返回十六进制串（mstsc 的 password 51:b: 格式）。"""
    try:
        data = text.encode("utf-16-le")
        bin_ = _DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)),
                                                 ctypes.POINTER(ctypes.c_char)))
        out = _DATA_BLOB()
        ok = _CRYPT32.CryptProtectData(ctypes.byref(bin_), "AutoPilotKit",
                                       None, None, None,
                                       _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        if not ok:
            return ""
        try:
            raw = ctypes.string_at(out.pbData, out.cbData)
            return raw.hex()
        finally:
            ctypes.windll.kernel32.LocalFree(out.pbData)
    except Exception:
        return ""


def write_rdp_file(path: str, host: str, port: int, user: str, pwd: str,
                   width: int, height: int) -> tuple:
    """生成 .rdp 连接文件：带用户名与 DPAPI 加密密码，mstsc 直接免输密码登录。

    注意：密码用**当前用户**的 DPAPI 主密钥加密，因此只有同一 Windows 账户
    下运行的 mstsc 才能解开；换账户或换机器会失效，表现为回到手输密码。
    """
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        lines = [
            "full address:s:{}:{}".format(host, int(port)),
            "screen mode id:i:1",
            "use multimon:i:0",
            "desktopwidth:i:{}".format(int(width)),
            "desktopheight:i:{}".format(int(height)),
            "session bpp:i:32",
            "compression:i:1",
            "keyboardhook:i:2",
            "audiocapturemode:i:0",
            "videoplaybackmode:i:1",
            "connection type:i:7",
            "networkautodetect:i:1",
            "bandwidthautodetect:i:1",
            "displayconnectionbar:i:1",
            "enableworkspacereconnect:i:0",
            "disable wallpaper:i:1",
            "allow font smoothing:i:0",
            "allow desktop composition:i:0",
            "disable full window drag:i:1",
            "disable menu anims:i:1",
            "disable themes:i:0",
            "disable cursor setting:i:1",
            "bitmapcachepersistenable:i:1",
            "redirectclipboard:i:1",
            "redirectprinters:i:0",
            "redirectcomports:i:0",
            "redirectsmartcards:i:0",
            "autoreconnection enabled:i:1",
            # 回环子会话用的是自签证书，i:2（连接但警告）会弹
            # 「无法验证远程计算机身份」拦在登录前，免密登录就失效了，
            # 必须用 i:0（直接连接、不警告）。
            "authentication level:i:0",
            # 嵌入本页时宿主窗口通常小于 1920×1080，没有 smart sizing
            # 只会出滚动条而不是等比缩放画面。
            "smart sizing:i:1",
            "prompt for credentials:i:0",
            "promptcredentialonce:i:0",
            "negotiate security layer:i:1",
            "enablecredsspsupport:i:1",
        ]
        if user:
            lines.append("username:s:{}".format(user))
        enc = dpapi_encrypt(pwd) if pwd else ""
        if enc:
            lines.append("password 51:b:{}".format(enc))
        with open(path, "w", encoding="utf-16") as f:
            f.write("\r\n".join(lines) + "\r\n")
        return True, path
    except Exception as e:
        return False, "生成 .rdp 连接文件失败：{}".format(e)


# ---------------------------------------------------------------------------
# 游戏鼠标：Raw Input 相对位移 → 绝对光标定位（BetterGI 同款思路）
# ---------------------------------------------------------------------------
class _RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", wt.DWORD), ("dwSize", wt.DWORD),
                ("hDevice", wt.HANDLE), ("wParam", wt.WPARAM)]


class _RAWMOUSE(ctypes.Structure):
    _fields_ = [("usFlags", wt.USHORT), ("_pad", wt.USHORT),
                ("usButtonFlags", wt.USHORT), ("usButtonData", wt.USHORT),
                ("ulRawButtons", wt.ULONG),
                ("lLastX", wt.LONG), ("lLastY", wt.LONG),
                ("ulExtraInformation", wt.ULONG)]


class _RAWKEYBOARD(ctypes.Structure):
    _fields_ = [("MakeCode", wt.USHORT), ("Flags", wt.USHORT),
                ("Reserved", wt.USHORT), ("VKey", wt.USHORT),
                ("Message", wt.UINT), ("ExtraInformation", wt.ULONG)]


class _RAWHID(ctypes.Structure):
    _fields_ = [("dwSizeHid", wt.DWORD), ("dwCount", wt.DWORD),
                ("bRawData", ctypes.c_byte * 8)]


class _RAWINPUTDAT(ctypes.Union):
    _fields_ = [("mouse", _RAWMOUSE), ("keyboard", _RAWKEYBOARD), ("hid", _RAWHID)]


class _RAWINPUT_S(ctypes.Structure):
    _fields_ = [("header", _RAWINPUTHEADER), ("data", _RAWINPUTDAT)]


class _RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wt.USHORT), ("usUsage", wt.USHORT),
                ("dwFlags", wt.DWORD), ("hwndTarget", wt.HWND)]


_RIDEV_INPUTSINK = 0x00000100
_RIDEV_REMOVE = 0x00000001
_RID_INPUT = 0x10000003
_WM_INPUT = 0x00FF
_RIM_TYPEMOUSE = 0

_USER32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(_RAWINPUTDEVICE), wt.UINT, wt.UINT]
_USER32.RegisterRawInputDevices.restype = wt.BOOL
_USER32.GetRawInputData.argtypes = [wt.HANDLE, wt.UINT, ctypes.c_void_p,
                                    ctypes.POINTER(wt.UINT), wt.UINT]
_USER32.GetRawInputData.restype = wt.UINT


def register_raw_mouse(hwnd: int, enable: bool) -> tuple:
    """登记 / 注销鼠标 Raw Input。

    用 RIDEV_INPUTSINK 而不是 RIDEV_NOLEGACY：前者允许窗口在非焦点状态也收到
    原始输入，同时**保留**系统默认的鼠标消息与光标行为，这样本程序自己的按钮
    点击不会被吃掉。点击安全性高于"完全不移动本机光标"，故此处不做 NOLEGACY。
    """
    try:
        dev = _RAWINPUTDEVICE()
        dev.usUsagePage = 0x01
        dev.usUsage = 0x02
        if enable:
            dev.dwFlags = _RIDEV_INPUTSINK
            dev.hwndTarget = wt.HWND(int(hwnd))
        else:
            # RIDEV_REMOVE 要求 hwndTarget=0，否则注销不生效
            dev.dwFlags = _RIDEV_REMOVE
            dev.hwndTarget = 0
        n = _USER32.RegisterRawInputDevices(ctypes.byref(dev), 1,
                                            ctypes.sizeof(_RAWINPUTDEVICE))
        if not n:
            return False, "RegisterRawInputDevices 失败（错误码 {}）".format(ctypes.get_last_error())
        return True, "原始输入已{}".format("登记" if enable else "注销")
    except Exception as e:
        return False, "登记原始输入失败：{}".format(e)


def read_raw_mouse(lparam) -> tuple:
    """从 WM_INPUT 的 lParam 读出一条鼠标原始输入，返回 (dx, dy) 或 None。"""
    try:
        size = wt.UINT(ctypes.sizeof(_RAWINPUT_S))
        buf = _RAWINPUT_S()
        got = _USER32.GetRawInputData(wt.HANDLE(lparam), _RID_INPUT, ctypes.byref(buf),
                                      ctypes.byref(size), ctypes.sizeof(_RAWINPUTHEADER))
        if got == 0xFFFFFFFF or got == 0:
            return None
        if int(buf.header.dwType) != _RIM_TYPEMOUSE:
            return None
        dx = int(buf.data.mouse.lLastX)
        dy = int(buf.data.mouse.lLastY)
        if dx == 0 and dy == 0:
            return None
        return dx, dy
    except Exception:
        return None


class _RawInputFilter(QAbstractNativeEventFilter):
    """挂在 QApplication 上的原生消息过滤器：只截 WM_INPUT，绝不吞消息。"""

    def __init__(self, on_mouse):
        super().__init__()
        self._on_mouse = on_mouse
        self.hits = 0

    def nativeEventFilter(self, evt_type, message):
        try:
            if bytes(evt_type) in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                addr = int(message)
                msg = wt.MSG.from_address(addr)
                if int(msg.message) == _WM_INPUT:
                    r = read_raw_mouse(int(msg.lParam))
                    if r:
                        self.hits += 1
                        self._on_mouse(r[0], r[1])
        except Exception:
            pass
        return False


class _GameMouse:
    """游戏鼠标转发器。

    数据流：硬件相对位移(WM_INPUT) → 累积到画面区内的虚拟坐标 → SetCursorPos
    把真实光标钉在对应像素上 → RDP 客户端把光标位置同步进分身会话。

    为什么不用 SendInput 绝对移动：SetCursorPos 直接改光标位置，不会多产生一份
    被 NOLEGACY / 系统加速曲线二次处理的输入事件，坐标精度更高，且失败可立即
    通过 GetCursorPos 验证。
    """

    def __init__(self, rect_provider, host_provider):
        self._rect = rect_provider     # () -> (x, y, w, h) 屏幕物理像素
        self._host = host_provider     # () -> _ScreenHost
        self.filter = None
        self.armed = False             # 已登记原始输入
        self.active = False            # 当前是否真的在转发
        self.vx = 0
        self.vy = 0
        self.forwarded = 0
        self.released_by_alt = 0
        self._last_err = ""

    # ---- 生命周期 ----
    def arm(self, hwnd: int) -> tuple:
        if self.armed:
            return True, "已在捕获中"
        ok, msg = register_raw_mouse(hwnd, True)
        if not ok:
            return False, msg
        app = QApplication.instance()
        if app is not None and self.filter is None:
            self.filter = _RawInputFilter(self._on_move)
            app.installNativeEventFilter(self.filter)
        self.armed = True
        return True, "游戏鼠标已就绪（画面内相对移动会转发进分身）"

    def disarm(self) -> tuple:
        self.release_clip()
        if self.filter is not None:
            try:
                app = QApplication.instance()
                if app is not None:
                    app.removeNativeEventFilter(self.filter)
            except Exception:
                pass
            self.filter = None
        if self.armed:
            register_raw_mouse(0, False)
        self.armed = False
        self.active = False
        return True, "游戏鼠标已关闭"

    # ---- 光标裁剪 ----
    def apply_clip(self):
        try:
            x, y, w, h = self._rect()
            if w <= 1 or h <= 1:
                return False
            r = wt.RECT(int(x), int(y), int(x + w), int(y + h))
            return bool(_USER32.ClipCursor(ctypes.byref(r)))
        except Exception:
            return False

    def release_clip(self):
        try:
            _USER32.ClipCursor(None)
        except Exception:
            pass

    # ---- 位移处理 ----
    def _on_move(self, dx, dy):
        if not self.active:
            return
        # Alt 按住 = 临时把鼠标交还本机桌面（BetterGI 同款约定）
        try:
            if _USER32.GetAsyncKeyState(_VK_MENU) & 0x8000:
                self.released_by_alt += 1
                self.release_clip()
                return
        except Exception:
            pass
        try:
            x, y, w, h = self._rect()
            if w <= 1 or h <= 1:
                return
            self.vx = max(0, min(w - 1, self.vx + int(dx)))
            self.vy = max(0, min(h - 1, self.vy + int(dy)))
            _USER32.SetCursorPos(int(x + self.vx), int(y + self.vy))
            self.forwarded += 1
        except Exception as e:
            self._last_err = str(e)

    def recenter(self):
        """把虚拟坐标对中，避免长时间累积后贴边。"""
        try:
            _x, _y, w, h = self._rect()
            self.vx = int(w // 2)
            self.vy = int(h // 2)
        except Exception:
            self.vx = self.vy = 0


# ---------------------------------------------------------------------------
# 进程内 RDP 画面：宿主 MsRdpClient10 ActiveX（对标 BetterGI / AUTO-MAS）
#
# 为什么还要这一套：mstsc 是独立进程的顶层窗口，只能 SetParent 硬塞进本页。
# 它自带窗口边框、由 DWM 单独合成，缩放要重启进程，画面残影 / 黑屏 / 抢键都源于此。
# BetterGI 的 RdpActiveXHost.cs 与 AUTO-MAS 都是直接在本进程里宿主 RDP ActiveX 控件
# （ATL 的 AtlAxWin + IMsRdpExtendedSettings.ConnectToChildSession=true），
# 画面就是一个普通子窗口，尺寸、焦点、键盘鼠标全部由控件自己负责。
# 这里用纯 ctypes 承载，不引入 pywin32 / comtypes 运行时依赖。
# ---------------------------------------------------------------------------
_WS_CLIPCHILDREN = 0x02000000
_WS_CLIPSIBLINGS = 0x04000000
_AX_CLSID = "{A0C63C30-F08D-4AB4-907C-34905D770C7D}"   # MsRdpClient10
_IID_IDISPATCH = "00020400-0000-0000-C000-000000000046"
_IID_NON_SCRIPTABLE5 = "4F6996D5-D7B1-412C-B0FF-063718566907"
_IID_NON_SCRIPTABLE_CHAIN = (
    "4F6996D5-D7B1-412C-B0FF-063718566907",  # IMsRdpClientNonScriptable5
    "F50FA8AA-1C7D-4F59-B15C-A90CACAE1FCB",  # IMsRdpClientNonScriptable4
    "B3378D90-0728-45C7-8ED7-B6159FB92219",  # IMsRdpClientNonScriptable3
    "17A5E535-4072-4FA4-AF32-C8D0D47345E9",  # IMsRdpClientNonScriptable2
    "2F079C4C-87B2-4AFD-97AB-20CDB43038AE",  # IMsRdpClientNonScriptable
)
_IID_EXTENDED = "302D8188-0052-4807-806A-362B628F9AC5"
# IMsRdpExtendedSettings 只认下面这一个属性名；传别的名字控件内部会抛
# C++ 异常（实测 AllowPromptingForCredentials / EnableCredentialPrompt /
# DisableCredsInPrompt / ConnectToAdministerServer 全部 0x8001010F 灾难性故障）
# ConnectToChildSession / EnableZoom 都是 IMsRdpExtendedSettings 的属性，
# 白名单之外的名字会让控件内部抛 C++ 异常（0x8001010F），必须严格限定。
_EXT_PROPS = ("ConnectToChildSession", "EnableZoom")

_DISPATCH_METHOD = 1
_DISPATCH_PROPERTYGET = 2
_DISPATCH_PROPERTYPUT = 4
_DISPID_PROPERTYPUT = -3

_VT_EMPTY = 0
_VT_I4 = 3
_VT_BSTR = 8
_VT_DISPATCH = 9
_VT_BOOL = 11

_ole32 = ctypes.WinDLL("ole32")
_oleaut = ctypes.WinDLL("oleaut32")
_oleaut.SysAllocString.restype = ctypes.c_void_p
_oleaut.SysAllocString.argtypes = [ctypes.c_wchar_p]
_oleaut.SysFreeString.argtypes = [ctypes.c_void_p]
_oleaut.SysFreeString.restype = None

# 每个 ATL 运行库注册的控件宿主窗口类名，是跟着它自己的版本号走的，**不是**固定的
# "AtlAxWin100"：atl100.dll 注册 AtlAxWin100，atl110.dll 注册 AtlAxWin110，
# atl120/atl140 依次类推，老的 atl.dll(3.x) 注册 "AtlAxWin"。
# 这里踩过的坑：以前只按名字加载 dll（atl100 → atl110 → atl.dll），却把类名写死成
# "AtlAxWin100"。开发机装了 VC++2010 运行库（有 atl100.dll）所以一直好用；换到没装
# VC++2010、只有 atl110.dll 或系统自带 atl.dll 的机器上，AtlAxWinInit 照样返回成功，
# 但 CreateWindowEx("AtlAxWin100") 直接失败（错误码 1407 = 类不存在），
# 内嵌画面永远建不出来。现在 dll 与类名成对登记，建窗时逐个试到成功为止。
_ATL_CANDIDATES = (
    ("atl100.dll", "AtlAxWin100"),   # VC++ 2010
    ("atl110.dll", "AtlAxWin110"),   # VC++ 2012
    ("atl120.dll", "AtlAxWin120"),   # VC++ 2013
    ("atl140.dll", "AtlAxWin140"),   # VC++ 2015-2022
    ("atl.dll", "AtlAxWin"),         # 系统自带老 ATL 3.x
)
_ATL = None        # 已确认能用的 ATL 运行库句柄
_AX_CLASS = ""     # 与之配对的控件宿主窗口类名


def _atl_prep(dll):
    """给已加载的 ATL 运行库挂好函数原型。"""
    try:
        dll.AtlAxWinInit.restype = wt.BOOL
        dll.AtlAxGetControl.argtypes = [wt.HWND, ctypes.POINTER(ctypes.c_void_p)]
        dll.AtlAxGetControl.restype = ctypes.HRESULT
    except Exception:
        pass
    return dll

try:
    _USER32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
    _USER32.CreateWindowExW.restype = wt.HWND
    _USER32.DestroyWindow.argtypes = [wt.HWND]
    _USER32.DestroyWindow.restype = wt.BOOL
except Exception:  # pragma: no cover
    pass

_AX_STATE = {"com": None, "atl": None, "err": "", "atl_name": ""}


class _AxVariant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort),
                ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("val", ctypes.c_void_p), ("val2", ctypes.c_void_p)]


class _AxParams(ctypes.Structure):
    _fields_ = [("rgvarg", ctypes.POINTER(_AxVariant)),
                ("rgdispidNamedArgs", ctypes.POINTER(ctypes.c_long)),
                ("cArgs", ctypes.c_uint), ("cNamedArgs", ctypes.c_uint)]


class _AxExcepInfo(ctypes.Structure):
    _fields_ = [("wCode", ctypes.c_ushort), ("wReserved", ctypes.c_ushort),
                ("bstrSource", ctypes.c_void_p), ("bstrDescription", ctypes.c_void_p),
                ("bstrHelpFile", ctypes.c_void_p), ("dwHelpContext", ctypes.c_ulong),
                ("pvReserved", ctypes.c_void_p), ("pfnDeferredFillIn", ctypes.c_void_p),
                ("scode", ctypes.c_long)]


def _ax_vtbl(ptr):
    """取 COM 接口的虚表指针数组。"""
    return ctypes.cast(
        ctypes.cast(ctypes.c_void_p(int(ptr)),
                    ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0],
        ctypes.POINTER(ctypes.c_void_p))


def _com_qi(ptr, iid):
    """QueryInterface，返回 (ok, 新接口指针)。"""
    if not ptr:
        return False, 0
    try:
        import uuid
        u = uuid.UUID(iid)
        buf = (ctypes.c_ubyte * 16).from_buffer_copy(u.bytes_le)
        out = ctypes.c_void_p()
        fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_ubyte),
                                ctypes.POINTER(ctypes.c_void_p))(_ax_vtbl(ptr)[0])
        hr = fn(int(ptr), buf, ctypes.byref(out))
        return hr >= 0 and bool(out.value), out.value
    except Exception:
        return False, 0


def _ax_com_init() -> bool:
    """控件要求 STA；主线程已被初始化成 MTA 时保持原样并继续尝试。"""
    if _AX_STATE["com"] is not None:
        return _AX_STATE["com"]
    ok = False
    try:
        hr = _ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        ok = hr in (0, 1, -2147417850)         # S_OK / S_FALSE / RPC_E_CHANGED_MODE
    except Exception:
        ok = False
    _AX_STATE["com"] = ok
    return ok


def _ax_create(cls: str, parent_hwnd: int, width: int, height: int) -> int:
    """按指定类名建一个 ATL 控件宿主子窗口，成功返回句柄，失败返回 0。"""
    try:
        hwnd = _USER32.CreateWindowExW(
            0, cls, _AX_CLSID,
            _WS_CHILD | _WS_VISIBLE | _WS_CLIPCHILDREN | _WS_CLIPSIBLINGS,
            0, 0, max(1, int(width)), max(1, int(height)),
            wt.HWND(int(parent_hwnd or 0)), None, None, None)
    except Exception:
        return 0
    return int(hwnd or 0)


def _ax_open_host(parent_hwnd: int, width: int, height: int) -> int:
    """建 ATL 控件宿主窗口，返回句柄；全都不行时返回 0 并把真实原因写进 _AX_STATE["err"]。

    判定一个 (运行库, 类名) 组合可用要三步全过：dll 能加载、AtlAxWinInit 返回成功、
    CreateWindowExW 用这个类名真能建出窗口。只做前两步是不够的——类名和 dll 版本对不上时
    前两步都成功，第三步失败，而这正是以前"画面打不开又看不出原因"的地方。
    """
    global _ATL, _AX_CLASS
    # 已经验证过的组合，直接复用，不必每帧重试
    if _ATL is not None and _AX_CLASS:
        hwnd = _ax_create(_AX_CLASS, parent_hwnd, width, height)
        if hwnd:
            return hwnd
    tried = []
    for dll_name, cls in _ATL_CANDIDATES:
        try:
            dll = ctypes.WinDLL(dll_name)
        except OSError:
            tried.append("{} 未安装".format(dll_name))
            continue
        _atl_prep(dll)
        try:
            if not bool(dll.AtlAxWinInit()):
                tried.append("{} 宿主初始化失败".format(dll_name))
                continue
        except Exception as e:
            tried.append("{} 初始化异常（{}）".format(dll_name, e))
            continue
        hwnd = _ax_create(cls, parent_hwnd, width, height)
        if hwnd:
            _ATL = dll
            _AX_CLASS = cls
            _AX_STATE["atl"] = True
            _AX_STATE["atl_name"] = dll_name
            _AX_STATE["err"] = ""
            return hwnd
        tried.append("{} 建窗失败（类 {}，错误码 {}）".format(
            dll_name, cls, ctypes.get_last_error()))
    _ATL = None
    _AX_CLASS = ""
    _AX_STATE["atl"] = False
    _AX_STATE["err"] = (
        "本机找不到可用的 ATL 控件宿主，内嵌画面无法创建。"
        "请安装「Microsoft Visual C++ 2010 SP1 运行库（x64）」后重启本程序。"
        "（已尝试：{}）".format("；".join(tried) or "无"))
    return 0


def _var_from(value) -> _AxVariant:
    v = _AxVariant()
    if isinstance(value, bool):
        v.vt = _VT_BOOL
        v.val = ctypes.c_void_p(0xFFFF if value else 0)
    elif isinstance(value, int):
        v.vt = _VT_I4
        v.val = ctypes.c_void_p(int(value) & 0xFFFFFFFF)
    elif isinstance(value, str):
        v.vt = _VT_BSTR
        v.val = ctypes.c_void_p(_oleaut.SysAllocString(value))
    else:
        raise TypeError("不支持的属性类型：{}".format(type(value)))
    return v


def _var_value(v):
    vt = int(getattr(v, "vt", 0))
    if vt == _VT_BSTR:
        if not v.val:
            return ""
        s = ctypes.wstring_at(int(v.val))
        try:
            _oleaut.SysFreeString(ctypes.c_void_p(int(v.val)))
        except Exception:
            pass
        return s
    if vt == _VT_BOOL:
        return bool(int(v.val or 0))
    if vt == _VT_DISPATCH:
        return int(v.val or 0)
    if vt == _VT_EMPTY:
        return None
    raw = int(v.val or 0) & 0xFFFFFFFF
    if raw & 0x80000000:
        raw -= 0x100000000
    return raw


class _AxDisp:
    """IDispatch 最小封装：按名字找 DISPID，读写属性、调用无参方法。"""

    def __init__(self, ptr: int):
        self.ptr = int(ptr or 0)

    def ok(self) -> bool:
        return bool(self.ptr)

    def dispid(self, name: str):
        if not self.ptr:
            return None
        try:
            arr = (ctypes.c_wchar_p * 1)(name)
            d = ctypes.c_long()
            fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint,
                                    ctypes.c_ulong, ctypes.POINTER(ctypes.c_long))(
                _ax_vtbl(self.ptr)[5])
            hr = fn(self.ptr, None,
                    ctypes.cast(arr, ctypes.POINTER(ctypes.c_void_p)), 1, 0,
                    ctypes.byref(d))
        except Exception:
            return None
        return int(d.value) if hr >= 0 else None

    def invoke(self, dispid: int, flags: int, args=None, want_result: bool = False):
        """返回 (ok, 结果或错误说明)。"""
        if not self.ptr:
            return False, "接口为空"
        dp = _AxParams()
        keep = None
        if args:
            keep = (_AxVariant * len(args))(*args)
            dp.rgvarg = ctypes.cast(keep, ctypes.POINTER(_AxVariant))
            dp.cArgs = len(args)
        named = None
        if flags == _DISPATCH_PROPERTYPUT:
            named = (ctypes.c_long * 1)(_DISPID_PROPERTYPUT)
            dp.rgdispidNamedArgs = ctypes.cast(named, ctypes.POINTER(ctypes.c_long))
            dp.cNamedArgs = 1
        out = _AxVariant()
        ei = _AxExcepInfo()
        err = ctypes.c_uint()
        try:
            fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_long,
                                    ctypes.c_void_p, ctypes.c_uint, ctypes.c_ushort,
                                    ctypes.POINTER(_AxParams), ctypes.POINTER(_AxVariant),
                                    ctypes.POINTER(_AxExcepInfo),
                                    ctypes.POINTER(ctypes.c_uint))(_ax_vtbl(self.ptr)[6])
            hr = fn(self.ptr, int(dispid), None, 0, int(flags), ctypes.byref(dp),
                    ctypes.byref(out) if want_result else None,
                    ctypes.byref(ei), ctypes.byref(err))
        except OSError as e:
            return False, str(e)
        if hr < 0:
            return False, "HRESULT {:#x}".format(hr & 0xFFFFFFFF)
        return True, (_var_value(out) if want_result else None)

    def get(self, name: str):
        d = self.dispid(name)
        if d is None:
            return None
        ok, val = self.invoke(d, _DISPATCH_PROPERTYGET, want_result=True)
        return val if ok else None

    def put(self, name: str, value) -> bool:
        d = self.dispid(name)
        if d is None:
            return False
        try:
            arg = _var_from(value)
        except TypeError:
            return False
        ok, _ = self.invoke(d, _DISPATCH_PROPERTYPUT, args=[arg])
        return ok

    def call(self, name: str) -> bool:
        d = self.dispid(name)
        if d is None:
            return False
        ok, _ = self.invoke(d, _DISPATCH_METHOD)
        return ok


class _RdpAx:
    """宿主在本页里的 RDP 画面控件。"""

    def __init__(self, parent_hwnd: int, width: int, height: int):
        self.hwnd = 0
        self.err = ""
        self._client = None
        self._adv = None
        self._ext_ptr = 0
        self._ns_ptr = 0
        self._cred_ok = False   # 密码是否真的写进了控件（决定掉线后要不要清凭据）
        self._server = "localhost"
        if not _ax_com_init():
            self.err = "COM 初始化失败，无法内嵌画面"
            return
        # 宿主窗口由 _ax_open_host 挑一个本机真能用的 (ATL 运行库, 窗口类名) 组合建出来，
        # 不再写死 "AtlAxWin100"
        hwnd = _ax_open_host(parent_hwnd, width, height)
        if not hwnd:
            self.err = _AX_STATE.get("err") or "ATL 控件宿主不可用"
            return
        punk = ctypes.c_void_p()
        try:
            hr = _ATL.AtlAxGetControl(hwnd, ctypes.byref(punk))
        except Exception as e:
            self.err = "取画面控件异常：{}".format(e)
            _USER32.DestroyWindow(hwnd)
            return
        if hr < 0 or not punk.value:
            self.err = "取画面控件失败（HRESULT {:#x}）".format(int(hr) & 0xFFFFFFFF)
            _USER32.DestroyWindow(hwnd)
            return
        ok, pid = _com_qi(punk.value, _IID_IDISPATCH)
        if not ok:
            self.err = "控件不支持 IDispatch，无法驱动"
            _USER32.DestroyWindow(hwnd)
            return
        self.hwnd = int(hwnd)
        self._client = _AxDisp(pid)

    # ---------- 基础属性 ----------
    def disp(self, name: str):
        """取返回 IDispatch 的属性（如 AdvancedSettings7）。"""
        if not self._client:
            return None
        d = self._client.dispid(name)
        if d is None:
            return None
        ok, val = self._client.invoke(d, _DISPATCH_PROPERTYGET, want_result=True)
        if not ok or not val:
            return None
        return _AxDisp(int(val))

    def put(self, name: str, value) -> bool:
        return bool(self._client and self._client.put(name, value))

    def get(self, name: str):
        return self._client.get(name) if self._client else None

    # ---------- 扩展接口（ConnectToChildSession 走这里） ----------
    def set_ext(self, name: str, value) -> bool:
        """写 IMsRdpExtendedSettings 的属性。

        实测（本机 Win10 19045 / mstscax 10.x）：该接口继承 IUnknown 而非
        IDispatch，虚表里 0~2 是 IUnknown，**第 3 项才是 put_Property**，
        第 4 项是 get_Property。早期版本误用第 4 项，等于每次都在"读"属性，
        返回值照样是 S_OK，于是 ConnectToChildSession 一直没被真正写入——
        控件悄悄连到控制台会话，画面里出现的是主桌面或直接黑屏。
        另外只有 ConnectToChildSession 是有效属性名，随手塞别的名字会让
        控件内部抛 C++ 异常（0x8001010F），所以调用点必须只传白名单里的名字。
        """
        if not self._client:
            return False
        if name not in _EXT_PROPS:
            return False
        if not self._ext_ptr:
            ok, ptr = _com_qi(self._client.ptr, _IID_EXTENDED)
            if not ok:
                return False
            self._ext_ptr = int(ptr)
        try:
            fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.POINTER(_AxVariant))(_ax_vtbl(self._ext_ptr)[3])
            var = _var_from(value)
            hr = fn(self._ext_ptr,
                    ctypes.c_void_p(_oleaut.SysAllocString(name)),
                    ctypes.byref(var))
            return hr >= 0
        except Exception:
            return False

    def get_ext(self, name: str):
        """读 IMsRdpExtendedSettings 的属性（第 4 项 get_Property）。"""
        if not self._client:
            return None
        if not self._ext_ptr:
            ok, ptr = _com_qi(self._client.ptr, _IID_EXTENDED)
            if not ok:
                return None
            self._ext_ptr = int(ptr)
        try:
            fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.POINTER(_AxVariant))(_ax_vtbl(self._ext_ptr)[4])
            out = _AxVariant()
            hr = fn(self._ext_ptr,
                    ctypes.c_void_p(_oleaut.SysAllocString(name)),
                    ctypes.byref(out))
            if hr < 0:
                return None
            return _var_value(out)
        except Exception:
            return None

    # ---------- 明文密码 ----------
    def set_password(self, pwd: str) -> bool:
        """把账户密码交给控件，实现免密登录。

        走 AdvancedSettings.ClearTextPassword（IDispatch 属性，实测 dispid=186，
        可读可写），不再用 IMsRdpClientNonScriptable 的虚表索引去猜：
        该家族在 mstscax 10.x 上是 dual 接口，虚表第 3 项已经在 IDispatch
        函数区里，按"第 3 项就是 put_ClearTextPassword"去调，实际调的是
        IDispatch 的某个方法——返回值还是 S_OK，密码没写进去，还顺手把
        BSTR 头当参数写，属于典型的"静默失败 + 内存隐患"。
        """
        if not self._client or not pwd:
            return False
        adv = getattr(self, "_adv", None)
        if adv is None:
            adv = (self.disp("AdvancedSettings9") or self.disp("AdvancedSettings7")
                   or self.disp("AdvancedSettings2") or self.disp("AdvancedSettings"))
            self._adv = adv
        if adv is None:
            return False
        try:
            return bool(adv.put("ClearTextPassword", pwd))
        except Exception:
            return False

    # ---------- 连接 / 断开 ----------
    def prepare(self, server: str, port: int, user: str, pwd: str,
                width: int, height: int) -> tuple:
        """只写属性、不发起连接：便于启动前自检，也方便脱离 UI 做验证。"""
        if not (self._client and self._client.ok()):
            return False, self.err or "画面控件不可用"
        self._server = server or "localhost"
        if not self.put("Server", self._server):
            return False, "设置服务器地址失败"
        self.put("DesktopWidth", int(width))
        self.put("DesktopHeight", int(height))
        # 色深必须与 BetterGI 一致显式给 32：控件默认值在部分版本上是 0/24，
        # 子会话协商成低位色深时画面会发灰、甚至只剩纯色底。
        self.put("ColorDepth", 32)
        # 连接过程中的占位文字：不给的话控件自绘区域是一片纯黑/纯灰，
        # 用户会以为程序挂了（BetterGI 同样设置这两项）。
        self.put("ConnectingText", "正在连接分身桌面…")
        self.put("DisconnectedText", "分身画面已断开")
        adv = (self.disp("AdvancedSettings9") or self.disp("AdvancedSettings7")
               or self.disp("AdvancedSettings2") or self.disp("AdvancedSettings"))
        if adv:
            adv.put("RDPPort", int(port))
            adv.put("EnableCredSspSupport", True)
            # 内嵌模式下容器远小于分身桌面（例如 900x500 显示 1920x1080），
            # SmartSizing 关掉就会 1:1 裁剪，用户只能看到左上角一片黑，
            # 误以为没连上；这里必须开启，让控件把整个桌面缩放到容器里。
            adv.put("SmartSizing", True)
            adv.put("EnableWindowsKey", 1)
            # 这里刻意不写 AuthenticationLevel / ConnectToServerConsole /
            # EnableAutoReconnect：BetterGI 的 RdpActiveXHost 一个都不设，
            # 实测把 AuthenticationLevel 写成 0（自定义）会让控件跳过 NLA 协商，
            # 与子会话握手后画面卡在控制色（整片 #444444 灰）不再刷新；
            # 端口交给上面的 RDPPort，服务器交给 Server，其余保持控件默认。
            self._adv = adv
        sec = self.disp("SecuredSettings2") or self.disp("SecuredSettings")
        if sec:
            # 声音：AudioRedirectionMode 是系统的三值枚举，数值跟直觉正好相反 ——
            #   0 = 把声音带到这台电脑（本机播放）
            #   1 = 留在远程端播放（子会话没有声卡，等于彻底没声音）
            #   2 = 不播放（远程侧真静音）
            # 这里恒写 0：让声音始终到本机来，静音/恢复改由本机音频会话直接控制
            # （见 audio_mute.py）。因为 2/0 只在建连那一刻才被控件读取，
            # 连上之后改这个值对当前连接无效 —— 旧做法就是因此非要重连画面才生效。
            sec.put("AudioRedirectionMode", 0)
            # 快捷键：1 = 全屏时也把系统组合键发给分身；0 = Alt+Tab / Win 键留在本机
            sec.put("KeyboardHookMode",
                    1 if getattr(self, "send_sys_keys", True) else 0)
        if user:
            self.put("UserName", user)
        self._cred_ok = False
        if pwd:
            self._cred_ok = self.set_password(pwd)
        # 关键：让控件别去连本机 3389 的控制台会话，而是连 Windows 子会话。
        # EnableZoom 与它同属扩展设置，BetterGI 也是先开缩放再开子会话——
        # 少了缩放，SmartSizing 在子会话模式下不生效（画面被裁在左上角）。
        self.set_ext("EnableZoom", True)
        if not self.set_ext("ConnectToChildSession", True):
            return False, "RDP 控件不支持连接子会话（ConnectToChildSession），请检查 mstscax.dll / 系统组件是否完整"
        if self.get_ext("ConnectToChildSession") is not True:
            return False, "子会话开关没有写进 RDP 控件，控件版本可能过旧（需 MsRdpClient10 及以上）"
        # 密码在上面的 set_password 里写进了控件的 ClearTextPassword，
        # 配合控件默认的 AuthenticationLevel 走 NLA 免密登录；
        # 凭据失败时控件会自己弹登录框，不需要额外属性
        # （AllowPromptingForCredentials 这类名字不存在，一写就 0x8001010F）。
        return True, ""

    def connect(self, server: str, port: int, user: str, pwd: str,
                width: int, height: int) -> tuple:
        ok, msg = self.prepare(server, port, user, pwd, width, height)
        if not ok:
            return False, msg
        if not self._client.call("Connect"):
            return False, "调用 Connect() 失败"
        return True, "正在连接分身桌面"

    def connected(self) -> bool:
        try:
            return int(self.get("Connected") or 0) == 1
        except Exception:
            return False

    def disconnect(self):
        try:
            if self._client:
                self._client.call("Disconnect")
        except Exception:
            pass

    def resize(self, width: int, height: int, x=None, y=None):
        """改控件尺寸；给了 x / y 就连位置一起摆（等比居中留黑边用）。"""
        if not self.hwnd:
            return
        try:
            flags = _SWP_NOZORDER | _SWP_NOACTIVATE
            px, py = 0, 0
            if x is None or y is None:
                flags |= _SWP_NOMOVE
            else:
                px, py = int(x), int(y)
            _USER32.SetWindowPos(self.hwnd, 0, px, py, max(1, int(width)),
                                 max(1, int(height)), flags)
        except Exception:
            pass

    def close(self):
        self.disconnect()
        if self.hwnd:
            try:
                _USER32.DestroyWindow(self.hwnd)
            except Exception:
                pass
        self.hwnd = 0
        self._client = None
        self._adv = None

    def error_text(self) -> str:
        """连接失败时尽量给出可读原因。"""
        try:
            reason = self.get("ExtendedDisconnectReason")
            code = self.get("LastError")  # 部分版本没有该属性
            parts = []
            if reason not in (None, 0):
                parts.append("断开原因码 {}".format(reason))
            if code not in (None, 0):
                parts.append("错误码 {}".format(code))
            return "，".join(parts)
        except Exception:
            return ""


class _ScreenHost(QWidget):
    """画面区：未连接时画提示，连接后托管 mstsc 窗口。"""

    def __init__(self, page, parent=None):
        super().__init__(parent)
        self._page = page
        self._hwnd = 0
        self._proc = None
        self._ax = None        # 内嵌模式：进程内 RDP ActiveX 控件
        self._state = "idle"  # idle / starting / live / detached
        self._msg = "未连接"
        self._floating = False   # 是否已解绑为独立浮窗
        self._topmost = False
        self._before = set()
        self._embed = True
        self._deadline = 0.0
        self.setMinimumHeight(300)
        # 分层修复：主窗口已改回不透明窗口（不再走 WA_TranslucentBackground 分层
        # 那条路），宿主原先那套"不透明原生窗口"补偿反而让 DWM 把它单独合成一张，
        # 贴在本页上就像额外多了一层。改回普通控件，由页面统一合成，滚动同样无残影。
        self.setAutoFillBackground(False)
        self._apply_host_bg()

    def _apply_host_bg(self):
        # 只缓存画面底色给 paintEvent 用，不再用 palette 铺满方形背景，
        # 否则圆角绘制之外会多出一块硬边底色，形成"分层"边界。
        self._bg = QColor(_tk()["C_DIS_BG"])

    # ---------- 状态 ----------
    @property
    def live(self) -> bool:
        """画面是否真实存在（嵌入成功或已解绑为独立浮窗都算）。"""
        return self._state in ("live", "detached") and bool(self._hwnd)

    def set_state(self, state, msg=""):
        self._state = state
        self._msg = msg
        self.update()

    # ---------- 连接 ----------
    def connect_ax(self, port: int, width: int, height: int, user: str = "",
                   pwd: str = "", server: str = "localhost") -> tuple:
        """内嵌模式：本进程里宿主 RDP 控件直连子会话。返回 (ok, 提示文本)。

        与 mstsc 相比少了一次进程外跳转：没有独立顶层窗口、没有窗口边框，
        尺寸 / 焦点 / 键鼠都由控件自己处理，不需要输入捕获窗口，也不会被
        DWM 单独合成而出现残影。
        """
        if self._proc is not None and self._proc.poll() is None:
            return False, "画面进程已在运行，请先关闭画面"
        if self._ax is not None:
            self._ax.close()
            self._ax = None
        ax = _RdpAx(int(self.winId()), *self._px_size())
        # 静音 / 系统组合键是控制中心里的开关，连接前把当前值带给控件（下次连接生效）
        ax.audio_muted = bool(getattr(self, "audio_muted", True))
        ax.send_sys_keys = bool(getattr(self, "send_sys_keys", True))
        if not ax.hwnd:
            # 真实失败原因在 ax.err 里（缺哪个运行库、哪个窗口类建窗失败、错误码多少）。
            # 以前这里读的是全局 _AX_STATE["err"]，而控件构造里的失败全写在实例 self.err 上，
            # 于是所有原因都被吞掉，界面上只剩一句笼统的"内嵌画面控件创建失败"，没法自助排查。
            reason = (getattr(ax, "err", "") or _AX_STATE.get("err")
                      or "内嵌画面控件创建失败")
            ax = None
            return False, reason
        ok, msg = ax.connect(server, int(port or DEFAULT_RDP_PORT), user or "",
                             pwd or "", int(width), int(height))
        if not ok:
            ax.close()
            return False, msg
        self._ax = ax
        self._hwnd = int(ax.hwnd)
        self._embed = True
        self._floating = False
        self._topmost = False
        self._used_rdp = False
        self._used_cred = bool(getattr(ax, "_cred_ok", False))
        self._deadline = time.time() + 35.0
        self.set_state("starting", "正在连接 {} ...".format(server))
        return True, "正在连接分身桌面（内嵌画面）"

    def connect_rdp(self, port: int, width: int, height: int, embed: bool = True,
                    rdp_file: str = "") -> tuple:
        """启动 mstsc 连 127.0.0.2。返回 (ok, 提示文本)。

        给了 rdp_file 就用 .rdp 连接（内含 DPAPI 加密密码，mstsc 免输密码）；
        否则退回 /v: 命令行，需要在弹出的登录框里手输 Windows 账户密码
        （PIN / 指纹 / 人脸都不可用）。
        """
        if self._proc is not None and self._proc.poll() is None:
            return False, "画面进程已在运行"
        before = set(_enum_rdp_windows().keys())
        target = "127.0.0.2:{}".format(int(port or DEFAULT_RDP_PORT))
        # 记录本次是否走了免密 .rdp：进程自行退出时据此判断要不要清凭据
        self._used_rdp = bool(rdp_file) and os.path.isfile(rdp_file)
        # 本次是否用了带密码的 .rdp（关闭自动登录时生成的是无密码文件，
        # 这种情况下连不上不能当成"凭据失效"去清掉已保存密码）
        self._used_cred = False
        if self._used_rdp:
            try:
                with open(rdp_file, "r", encoding="utf-16") as f:
                    self._used_cred = "password 51:b:" in f.read()
            except Exception:
                self._used_cred = False
        # 不带 /admin：/admin 会连到管理会话而不是子会话
        if rdp_file and os.path.isfile(rdp_file):
            cmd = ["mstsc", rdp_file, "/w:{}".format(int(width)),
                   "/h:{}".format(int(height))]
        else:
            cmd = ["mstsc", "/v:{}".format(target), "/w:{}".format(int(width)),
                   "/h:{}".format(int(height))]
        try:
            flags = 0x00000010  # CREATE_NEW_CONSOLE
            self._proc = subprocess.Popen(cmd, creationflags=flags)
        except Exception as e:
            self.set_state("idle", "启动 mstsc 失败：{}".format(e))
            return False, "启动 mstsc 失败：{}".format(e)
        self._before = before
        self._embed = bool(embed)
        self._floating = False
        self._topmost = False
        self._deadline = time.time() + 35.0
        self.set_state("starting", "正在连接 {} ...".format(target))
        if self._used_cred:
            return True, "正在连接分身桌面 {}（使用已保存凭据免密登录）".format(target)
        if self._used_rdp:
            return True, "正在连接分身桌面 {}（窗口模式），需在弹出的窗口里输入 Windows 账户密码".format(target)
        return True, "正在连接分身桌面 {}，需在弹出的窗口里输入 Windows 账户密码".format(target)

    def _poll_ax(self):
        """内嵌控件的连接态轮询。"""
        ax = self._ax
        if ax is None:
            return None
        if self._state == "live":
            # 已连上后控件掉线（子会话被注销 / 会话被踢），要收回状态，
            # 否则页面一直显示「已连接」，置顶/小窗等按钮继续对着死句柄操作
            if not ax.connected():
                self.set_state("idle", "分身画面已断开")
                return "dropped"
            return None
        if self._state != "starting":
            return None
        if ax.connected():
            self._hwnd = int(ax.hwnd)
            self.set_state("live", "已连接")
            # 连上后先按 16:9 摆一次：控件创建时用的是宿主当前尺寸，
            # 窗口若是被拖成非 16:9，画面会被非等比拉扁
            self._sync_geometry()
            self._repaint_child(self._hwnd)
            return None
        if time.time() > getattr(self, "_deadline", 0):
            why = ax.error_text()
            self.set_state("idle", "连接未成功{}".format(
                "（{}）".format(why) if why else ""))
            return "exited"
        return None

    def poll_attach(self):
        """由页面定时器调用：等待画面出现并接管。"""
        if self._ax is not None:
            return self._poll_ax()
        if self._state != "starting":
            return
        # mstsc 自己退了：多半是凭据错误（Windows 会直接关掉登录窗口）
        if self._proc is not None and self._proc.poll() is not None:
            try:
                code = self._proc.returncode
            except Exception:
                code = None
            self._proc = None
            self.set_state("idle", "连接进程已退出（返回码 {}）".format(code))
            return "exited"
        now = time.time()
        if now > getattr(self, "_deadline", 0):
            self.set_state("detached", "未检测到分身画面窗口（可能被取消登录）")
            return
        cur = _enum_rdp_windows()
        new = [h for h in cur if h not in getattr(self, "_before", set())]
        if not new:
            return
        hwnd = new[0]
        if not self._embed:
            # 独立窗口模式也要记住句柄，否则置顶 / 小窗 / 最大化 全部退化成
            # “没有分身画面窗口”，用户只能自己去任务栏里找 mstsc 窗口
            self._hwnd = hwnd
            self.set_state("detached", "画面已在独立窗口打开")
            return
        ok = self._embed_hwnd(hwnd)
        if ok:
            self._hwnd = hwnd
            self.set_state("live", "已连接")
        else:
            self.set_state("detached", "画面窗口嵌入失败，已保留独立窗口")

    def _embed_hwnd(self, hwnd: int) -> bool:
        """把 mstsc 顶层窗口托管为本控件的子窗口。

        重影修复要点：
          1. 先隐藏再改父级与样式，避免窗口带着旧屏幕坐标闪一帧；
          2. 改完样式必须带 SWP_FRAMECHANGED，否则新尺寸/边框不生效；
          3. 必须清掉子窗口可能残留的 WS_EX_LAYERED——那是父窗口还是分层透明
             窗口时的兼容手段；主窗口改回不透明后，带 LAYERED 的子窗口会被 DWM
             单独合成一张浮在页面上，正是"画面区又多出一层"的来源；
          4. 嵌入完成后强制 RedrawWindow，清掉残留的上一帧。
        """
        try:
            parent = int(self.winId())
            _USER32.ShowWindow(hwnd, 0)
            _USER32.SetParent(hwnd, parent)
            style = _USER32.GetWindowLongW(hwnd, _GWL_STYLE)
            style = (style & ~(_WS_POPUP | _WS_CAPTION | _WS_THICKFRAME)) | _WS_CHILD | _WS_VISIBLE
            _USER32.SetWindowLongW(hwnd, _GWL_STYLE, style)
            try:
                ex = _USER32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
                if ex & _WS_EX_LAYERED:
                    _USER32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex & ~_WS_EX_LAYERED)
            except Exception:
                pass
            _pw, _ph = self._px_size()
            _USER32.SetWindowPos(hwnd, 0, 0, 0, _pw, _ph,
                                 _SWP_FRAMECHANGED | _SWP_SHOWWINDOW)
            _USER32.ShowWindow(hwnd, 5)
            self._repaint_child(hwnd)
            self._install_wheel_hook(hwnd)
            return True
        except Exception:
            return False

    @staticmethod
    def _repaint_child(hwnd: int):
        if not hwnd:
            return
        try:
            _USER32.RedrawWindow(hwnd, None, None,
                                 _RDW_INVALIDATE | _RDW_ALLCHILDREN | _RDW_UPDATENOW)
        except Exception:
            pass

    def _install_wheel_hook(self, hwnd: int):
        """把画面窗口及其全部原生子窗口的滚轮接过来，转给页面滚动区。"""
        if _COMCTL32 is None or _WHEEL_SUBCLASS_PROC is None:
            return
        try:
            root = int(hwnd)
        except Exception:
            return
        targets = [root]
        try:
            kids = []

            def _cb(ch, lp):
                try:
                    kids.append(int(ch))
                except Exception:
                    pass
                return True

            cb = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)(_cb)
            _USER32.EnumChildWindows(root, cb, 0)
            targets.extend(kids)
            _WHEEL_KEEPALIVE.append(cb)
        except Exception:
            pass
        for t in targets:
            try:
                _WHEEL_TARGETS[t] = self
                _COMCTL32.SetWindowSubclass(t, _WHEEL_SUBCLASS_PROC,
                                            _SUBCLASS_ID, 0)
            except Exception:
                pass

    def forward_wheel(self, wparam: int) -> bool:
        """把子窗口收到的滚轮换算成页面滚动区的位移。"""
        # 画面进了独立窗口后没有"页面滚动"可转，滚轮原样留给 RDP 控件；
        # 只有画面还挂在页面里时才需要替它翻页
        page = getattr(self, "_page", None)
        if page is None or not page.isAncestorOf(self):
            return False
        scroll = getattr(page, "scroll", None)
        if scroll is None:
            return False
        d = (int(wparam) >> 16) & 0xFFFF
        if d >= 0x8000:
            d -= 0x10000
        if not d:
            return False
        sb = scroll.verticalScrollBar()
        if sb is None:
            return False
        # Windows 一格 120 → Qt 习惯 3×singleStep
        step = max(1, sb.singleStep()) * 3
        sb.setValue(sb.value() - int(round(d / 120.0 * step)))
        return True

    def _ratio_locked(self) -> bool:
        """画面是否按 16:9 等比缩放（占满窗口也是 16:9，不是自由拉伸）。"""
        page = getattr(self, "_page", None)
        if page is None:
            return True
        try:
            return bool(getattr(page, "_win_16_9", True))
        except Exception:
            return True

    @staticmethod
    def _fit_rect(w: int, h: int) -> tuple:
        """把 16:9 画面等比放大到 w×h 内并居中，返回 (宽, 高, x, y)。

        SmartSizing 只在控件自身的客户区里缩放远端桌面，控件本身必须是
        16:9 且居中，多出来的方向才不会把画面挤成非等比（窗口拉成方形时
        以前是直接把控件拉满，画面就被非等比拉扁）。
        """
        w = max(1, int(w))
        h = max(1, int(h))
        if w * 9 >= h * 16:      # 容器比 16:9 更宽 → 高度顶满，左右留边
            fw, fh = int(round(h * 16 / 9.0)), h
        else:                    # 容器比 16:9 更高 → 宽度顶满，上下留边
            fw, fh = w, int(round(w * 9 / 16.0))
        fw = max(1, min(w, fw))
        fh = max(1, min(h, fh))
        return fw, fh, (w - fw) // 2, (h - fh) // 2

    def _px_size(self, w=None, h=None) -> tuple:
        """Qt 逻辑像素 → Win32 物理像素。

        高 DPI（125% / 150%）下 Qt 的 width()/height() 是设备无关像素，
        而 SetWindowPos / MoveWindow 收的是物理像素。直接拿逻辑值去摆，
        画面控件只会占住 1/dpr 的区域，剩下右下角露出一条宿主背景，
        看起来就是"画面没铺满窗口"。这里统一换算。
        """
        try:
            dpr = float(self.devicePixelRatioF() or 1.0)
        except Exception:
            dpr = 1.0
        w = self.width() if w is None else w
        h = self.height() if h is None else h
        return (max(1, int(round(int(w) * dpr))),
                max(1, int(round(int(h) * dpr))))

    def _sync_geometry(self):
        pw, ph = self._px_size()
        if self._ax is not None:
            try:
                if self._ratio_locked():
                    fw, fh, fx, fy = self._fit_rect(pw, ph)
                    self._ax.resize(fw, fh, fx, fy)
                else:
                    self._ax.resize(pw, ph, 0, 0)
            except Exception:
                pass
        if self._hwnd:
            try:
                _USER32.MoveWindow(self._hwnd, 0, 0, pw, ph, True)
                self._repaint_child(self._hwnd)
            except Exception:
                pass

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._sync_geometry()

    # ---------- 窗口姿态：浮窗 / 置顶 / 小窗 / 还原 / 最大化 / 16:9 ----------
    @property
    def hwnd(self) -> int:
        """当前画面窗口句柄（内嵌控件优先，未连接返回 0）。"""
        ax = getattr(self, "_ax", None)
        if ax is not None and ax.hwnd:
            try:
                if _USER32.IsWindow(int(ax.hwnd)):
                    return int(ax.hwnd)
            except Exception:
                return int(ax.hwnd)
        h = int(getattr(self, "_hwnd", 0) or 0)
        try:
            if h and _USER32.IsWindow(h):
                return h
        except Exception:
            pass
        return h if h else 0

    def toggle_float(self) -> tuple:
        """嵌入 ↔ 独立浮窗互转。返回 (ok, 提示, 是否浮窗)。"""
        if self._ax is not None:
            return (False, "内嵌画面是本进程里的控件，不能解绑成浮窗；"
                           "需要浮窗请关闭画面后切到独立窗口模式再打开", self._floating)
        hwnd = self.hwnd
        if not hwnd:
            return False, "没有分身画面窗口，请先打开画面", self._floating
        if not self._floating:
            try:
                _USER32.ShowWindow(hwnd, _SW_HIDE)
                _USER32.SetParent(hwnd, None)
                style = _USER32.GetWindowLongW(hwnd, _GWL_STYLE)
                style = (style & ~_WS_CHILD) | _WS_OVERLAPPEDWINDOW | _WS_VISIBLE
                _USER32.SetWindowLongW(hwnd, _GWL_STYLE, style)
                # 去掉嵌入时补的 WS_EX_LAYERED，否则独立窗口会变成一块不刷新
                # 的透明层（画面卡在第一帧）
                try:
                    ex = _USER32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
                    _USER32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex & ~_WS_EX_LAYERED)
                except Exception:
                    pass
                _sw, _sh = self._px_size(960, 540)
                _USER32.SetWindowPos(hwnd, 0, 120, 120, _sw, _sh,
                                     _SWP_FRAMECHANGED | _SWP_SHOWWINDOW)
                _USER32.ShowWindow(hwnd, _SW_SHOW)
                self._repaint_child(hwnd)
                self._floating = True
                self.set_state("detached", "画面已解绑为独立浮窗")
                return True, "画面已切成独立浮窗", True
            except Exception as e:
                return False, "切换浮窗失败：{}".format(e), self._floating
        ok = self._embed_hwnd(hwnd)
        if ok:
            self._floating = False
            self._topmost = False
            self.set_state("live", "已连接")
            return True, "画面已嵌回本页", False
        return False, "嵌回本页失败，保留独立窗口", self._floating

    def toggle_topmost(self) -> tuple:
        if self._ax is not None:
            return (False, "内嵌画面就在本页里，不需要置顶；"
                           "需要置顶请改用独立窗口模式", self._topmost)
        hwnd = self.hwnd
        if not hwnd:
            return False, "没有分身画面窗口，请先打开画面", self._topmost
        want = not self._topmost
        z = ctypes.c_void_p((_HWND_TOPMOST if want else _HWND_NOTOPMOST) &
                            0xFFFFFFFFFFFFFFFF)
        try:
            _USER32.SetWindowPos(hwnd, z, 0, 0, 0, 0,
                                 _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
            self._topmost = want
            return True, "画面已{}置顶".format("" if want else "取消"), want
        except Exception as e:
            return False, "设置置顶失败：{}".format(e), self._topmost

    def set_small(self, w: int = 500, h: int = 281) -> tuple:
        """小窗：置顶 + 指定尺寸贴右上角（BetterGI 的 500×500 思路，按 16:9 取高）。"""
        if self._ax is not None:
            return False, "内嵌画面不支持小窗；需要小窗请改用独立窗口模式"
        hwnd = self.hwnd
        if not hwnd:
            return False, "没有分身画面窗口，请先打开画面"
        try:
            scr = QApplication.primaryScreen()
            geo = scr.availableGeometry() if scr else None
            x = (geo.right() - w - 24) if geo else 100
            y = (geo.top() + 24) if geo else 100
            z = ctypes.c_void_p(_HWND_TOPMOST & 0xFFFFFFFFFFFFFFFF)
            _USER32.SetWindowPos(hwnd, z, int(x), int(y), int(w), int(h),
                                 _SWP_SHOWWINDOW)
            self._topmost = True
            return True, "已切到小窗 {}×{}".format(w, h)
        except Exception as e:
            return False, "切小窗失败：{}".format(e)

    def resize_window(self, w: int, h: int) -> tuple:
        hwnd = self.hwnd
        if not hwnd:
            return False, "没有分身画面窗口，请先打开画面"
        try:
            pw, ph = self._px_size(w, h)
            _USER32.SetWindowPos(hwnd, 0, 0, 0, pw, ph, _SWP_NOMOVE |
                                 _SWP_NOZORDER | _SWP_SHOWWINDOW)
            return True, "画面尺寸已还原为 {}×{}".format(w, h)
        except Exception as e:
            return False, "调整画面尺寸失败：{}".format(e)

    def maximize_window(self) -> tuple:
        hwnd = self.hwnd
        if not hwnd:
            return False, "没有分身画面窗口，请先打开画面"
        try:
            if self._floating or not self._embed:
                _USER32.ShowWindow(hwnd, _SW_MAXIMIZE)
                return True, "画面已最大化"
            # 嵌入态："最大化"= 撑满宿主区域，窗口本身受宿主尺寸约束
            return self.resize_window(max(320, self.width()), max(180, self.height()))
        except Exception as e:
            return False, "最大化失败：{}".format(e)

    def fix_ratio(self) -> tuple:
        """把画面窗口高度纠正到 16:9（宽不变）。返回 (ok, 提示)。"""
        hwnd = self.hwnd
        if not hwnd:
            return False, "没有分身画面窗口"
        r = wt.RECT()
        if not _USER32.GetWindowRect(hwnd, ctypes.byref(r)):
            return False, "取画面尺寸失败"
        w = int(r.right - r.left)
        h = int(r.bottom - r.top)
        if w < 64 or h < 64:
            return False, "画面尺寸过小，跳过比例纠正"
        want = int(round(w * 9.0 / 16.0))
        if abs(h - want) <= 2:
            return True, ""
        _USER32.SetWindowPos(hwnd, 0, int(r.left), int(r.top), w, want,
                             _SWP_NOMOVE | _SWP_NOZORDER | _SWP_NOACTIVATE)
        return True, "已按 16:9 纠正为 {}×{}".format(w, want)

    def disconnect(self) -> tuple:
        """断开：先解绑再关窗口（内嵌控件走控件自己的 Disconnect）。"""
        closed = False
        ax = self._ax
        if ax is not None:
            # close() 内部已经 DestroyWindow，句柄立刻失效；这里必须马上把
            # _hwnd 清掉，否则下面会拿一个已销毁（甚至已被系统复用给别的窗口）
            # 的句柄去 SetParent / PostMessage(WM_CLOSE)，可能误关别人的窗口
            self._ax = None
            try:
                ax.close()
                closed = True
            except Exception:
                pass
            self._hwnd = 0
        if self._hwnd:
            try:
                if _USER32.IsWindow(self._hwnd):
                    _USER32.SetParent(self._hwnd, 0)
                    _USER32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
                    closed = True
            except Exception:
                pass
        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    closed = True
            except Exception:
                pass
        self._hwnd = 0
        self._proc = None
        self.set_state("idle", "已断开")
        return closed, "已断开分身画面"

    # ---------- 绘制 ----------
    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        # 只画一层圆角画面底。之前还叠了方块 palette 底色 + 1px 半透明描边，
        # 三层边界在卡片里会显出"又套了一层"的分层感，这里一并去掉。
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["C_DIS_BG"]))
        p.drawRoundedRect(r, 8, 8)
        if self._state == "live":
            return
        p.setPen(QColor(t["C_HINT"]))
        f = self.font()
        f.setPixelSize(12)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, self._msg)


class _ConfirmDialog(QDialog):
    """跟随主题的自绘确认框。

    不用 QMessageBox：系统弹窗只认系统调色板，在深色界面上会弹出一张白底黑字、
    灰蓝系统按钮的框，跟本页 _Card / _Btn 两套皮肤。这里按同一份 token 重画。
    """

    def __init__(self, parent, title, text, hint="", ok_text="确定",
                 cancel_text="取消", danger=False, default_cancel=True):
        super().__init__(parent)
        self._ok = False
        self._danger = bool(danger)
        self._drag = None
        self.setWindowFlags(Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setModal(True)
        self.setFixedWidth(400)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 16, 14)
        lay.setSpacing(6)
        self.lb_title = _Label(title, 12, True)
        lay.addWidget(self.lb_title)
        self.lb_text = _Label(text, 11, False, "C_TEXT_DIM", True)
        lay.addWidget(self.lb_text)
        self.lb_hint = _Label(hint, 10, False, "C_HINT", True) if hint else None
        if self.lb_hint is not None:
            lay.addWidget(self.lb_hint)
        lay.addSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        self.btn_cancel = _Btn(cancel_text, "plain", self, pad_x=16, h=28)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok = _Btn(ok_text, "danger" if self._danger else "primary",
                           self, pad_x=16, h=28)
        self.btn_ok.clicked.connect(self._on_ok)
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_ok)
        lay.addLayout(row)
        (self.btn_cancel if default_cancel else self.btn_ok).setFocus()

    # ---------- 结果 ----------
    def _on_ok(self):
        self._ok = True
        self.accept()

    def chosen(self) -> bool:
        return bool(self._ok)

    # ---------- 交互 ----------
    def keyPressEvent(self, e):
        if e.key() in (Qt.Key_Return, Qt.Key_Enter):
            w = self.focusWidget()
            (w if isinstance(w, _Btn) else self.btn_ok).click()
            return
        super().keyPressEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = (e.globalPosition().toPoint()
                          - self.frameGeometry().topLeft())
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag is not None and (e.buttons() & Qt.LeftButton):
            self.move(e.globalPosition().toPoint() - self._drag)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag = None
        super().mouseReleaseEvent(e)

    def showEvent(self, e):
        super().showEvent(e)
        self.adjustSize()
        p = self.parentWidget()
        if p is not None:
            g = p.frameGeometry()
            self.move(g.center().x() - self.width() // 2,
                      g.center().y() - self.height() // 2)

    # ---------- 绘制 ----------
    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["C_MAIN"]))
        p.drawRoundedRect(r, 10, 10)
        p.setPen(QPen(QColor(t["C_LINE"]), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, 10, 10)
        # 标题左侧竖色条：危险操作走 C_DEL，普通提示走 C_ACC
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["C_DEL"] if self._danger else t["C_ACC"]))
        p.drawRoundedRect(QRectF(10, 22, 3, 12), 1.5, 1.5)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
class _ScreenWindow(QWidget):
    """独立画面窗口：顶部功能栏 + 下方画面，两段铺满。

    主窗口是分层窗口（WA_TranslucentBackground + 自绘阴影），原生 RDP 控件
    作为它的子窗口会和合成层互相打架：重影、错位、以及把滚动区撑变形。
    独立顶层窗口没有这些问题，还能直接最大化 / 置顶 / 小窗挂机。

    布局照搬 BetterGI 的桌面分身：顶部一条功能栏放画面操作，下面是画面本体；
    窗口高度 = 功能栏 + 宽度×9/16，画面永远顶满，不靠等比居中补黑边。
    关窗只是隐藏，不断开会话（真断开走页面上的"断开画面"）。
    """

    BAR_H = 34          # 顶部功能栏高度
    MIN_W = 560         # 再窄功能栏就挤不下了

    RESIZE_M = 6        # 无边框后自绘的缩放热区宽度（逻辑像素，按 DPI 折算成物理）

    def __init__(self, page, parent=None):
        # 无系统标题栏/边框：功能栏直接顶到窗口上沿，不留白条
        super().__init__(parent, Qt.Window | Qt.FramelessWindowHint)
        self._page = page
        self._force_close = False
        self._lock_guard = False
        self._drag_armed = False
        self.setWindowTitle("分身画面 — AutoPilotKit")
        self.setMinimumSize(self.MIN_W, 270 + self.BAR_H)
        try:
            self.setStyleSheet("QWidget{background:%s;}" % _tk()["C_DIS_BG"])
        except Exception:
            pass
        self.bar = self._build_bar()
        self._install_bar_drag(self.bar)
        # 提示浮层：功能栏本身很挤（状态标签只有 30px 宽），flash 直接写进
        # lb_state 会被裁成一两个像素点，用户看到的就是"按了没反应"。
        # 这里单独铺一条压在功能栏上的横条：字号正常、宽度够、9 秒后自动收。
        self._flash_pop = QLabel(self)
        self._flash_pop.setObjectName("flashPop")
        self._flash_pop.setAlignment(Qt.AlignCenter)
        self._flash_pop.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._flash_pop.setVisible(False)

    # ---------- 无边框窗口：拖动 / 双击最大化 / 边缘缩放 ----------
    def _in_bar(self, obj) -> bool:
        """obj 是否位于顶部功能栏内（按钮除外，按钮自己处理点击）。"""
        try:
            w = obj
            while w is not None and w is not self.bar:
                w = w.parentWidget()
            return w is self.bar
        except Exception:
            return False

    def _install_bar_drag(self, bar):
        """功能栏及栏内非按钮控件接收拖动（等价系统标题栏）。"""
        try:
            bar.installEventFilter(self)
            for w in bar.findChildren(QWidget):
                cls = type(w).__name__
                if cls in ("_BarBtn", "_Btn", "_IconBtn"):
                    continue
                if isinstance(w, QAbstractButton):
                    continue
                w.installEventFilter(self)
        except Exception:
            pass

    def _resizable(self) -> bool:
        try:
            return not (self.isMaximized() or self.isFullScreen())
        except Exception:
            return True

    def eventFilter(self, obj, ev):
        try:
            t = ev.type()
            if t in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
                # 功能栏上的按钮自己吃点击，不能当成标题栏拖动
                if isinstance(obj, QAbstractButton):
                    return super().eventFilter(obj, ev)
                if getattr(ev, "button", lambda: None)() == Qt.LeftButton and self._in_bar(obj):
                    if t == QEvent.MouseButtonDblClick:
                        self._on_max()
                        return True
                    if self._resizable():
                        wh = self.windowHandle()
                        if wh is not None and wh.startSystemMove():
                            return True
        except Exception:
            pass
        return super().eventFilter(obj, ev)

    def _dpr(self) -> float:
        """窗口所在屏的 DPI 缩放（125% → 1.25）。"""
        try:
            return float(self.devicePixelRatioF() or 1.0)
        except Exception:
            return 1.0

    def nativeEvent(self, etype, message):
        # WM_NCHITTEST：无边框窗口自己还回八个方向的缩放热区
        try:
            if etype == b"windows_generic_MSG":
                msg = wt.MSG.from_address(int(message))
                # 拖动缩放期间别在 resizeEvent 里改高度：Windows 正按鼠标移动
                # 反复发 WM_SIZING，程序再自己 resize 一次会跟系统抢控制权，
                # 表现为拖左边缘时窗口底部乱跑。松手（WM_EXITSIZEMOVE）再吸附回 16:9。
                if msg.message == 0x0231:              # WM_ENTERSIZEMOVE
                    self._in_sizing = True
                    return super().nativeEvent(etype, message)
                if msg.message == 0x0232:              # WM_EXITSIZEMOVE
                    self._in_sizing = False
                    try:
                        self.apply_ratio_lock()
                        # 用户手动拖过宽度后，面板上的百分比要按实际宽度反算，
                        # 否则标签一直写 50%，跟眼前的窗口比例对不上
                        self._sync_scale_from_width()
                        self.refresh_bar()
                    except Exception:
                        pass
                    return super().nativeEvent(etype, message)
                if msg.message == 0x0084 and self._resizable():
                    # 关键：WM_NCHITTEST 的 lParam 是「屏幕物理像素」，
                    # 而 Qt 的 frameGeometry() 是「逻辑像素」。125% 缩放下两者差 1.25 倍，
                    # 拿逻辑矩形去比物理坐标会让热区整体右移/下移：
                    # 左边缘和上边缘永远判不到（拖不动），窗口右侧 1/4 反而全是
                    # 缩放热区（鼠标一进窗口就变成拉伸），看起来就是"边缘拉伸异常"。
                    # 这里统一用 GetWindowRect 的物理像素，与 lParam 同一坐标系。
                    x = ctypes.c_short(msg.lParam & 0xFFFF).value
                    y = ctypes.c_short((msg.lParam >> 16) & 0xFFFF).value
                    r = wt.RECT()
                    if not _USER32.GetWindowRect(int(self.winId()),
                                                 ctypes.byref(r)):
                        return super().nativeEvent(etype, message)
                    m = max(3, int(round(self.RESIZE_M * self._dpr())))
                    left = x < r.left + m
                    right = x >= r.right - m
                    top = y < r.top + m
                    bottom = y >= r.bottom - m
                    lock = False
                    try:
                        lock = bool(getattr(self._page, "_win_16_9", False))
                    except Exception:
                        lock = False
                    if lock:
                        # 高度由 16:9 锁死，只有左右可拖
                        top = bottom = False
                    ht = 0
                    if top and left:
                        ht = 13          # HTTOPLEFT
                    elif top and right:
                        ht = 14          # HTTOPRIGHT
                    elif bottom and left:
                        ht = 16          # HTBOTTOMLEFT
                    elif bottom and right:
                        ht = 17          # HTBOTTOMRIGHT
                    elif left:
                        ht = 10          # HTLEFT
                    elif right:
                        ht = 11          # HTRIGHT
                    elif top:
                        ht = 12          # HTTOP
                    elif bottom:
                        ht = 15          # HTBOTTOM
                    if ht:
                        return True, ht
        except Exception:
            pass
        return super().nativeEvent(etype, message)

    # ---------- 顶部功能栏 ----------
    @staticmethod
    def _sep_color(c_bg, c_line):
        """功能栏分隔线颜色：深色主题压到贴近背景的暗线，浅色主题沿用主题线色。"""
        try:
            bg = QColor(c_bg)
            if not bg.isValid():
                return c_line
            if _theme_dark():
                return bg.lighter(132).name()
            ln = QColor(c_line)
            if ln.isValid():
                return ln.name()
        except Exception:
            pass
        return c_line

    def _build_bar(self):
        tk = {}
        try:
            tk = _tk()
        except Exception:
            pass
        c_bg = (tk.get("C_CARD") or tk.get("C_PANEL")
                or tk.get("C_DIS_BG") or "#1b1b1f")
        c_txt = tk.get("C_TXT") or tk.get("C_TEXT") or "#e6e6e6"
        c_hint = tk.get("C_HINT") or "#8a8a92"
        c_line = tk.get("C_LINE") or tk.get("C_BORDER") or "#2c2c33"
        c_ok = tk.get("C_OK") or "#3fbf5f"
        # 分隔线不能直接用 C_LINE：深色主题里它常是 #7A7A7A 这类亮灰，
        # 1px 铺在功能栏下缘就是用户眼里的"白条"，这里压成贴近背景的暗线
        c_sep = self._sep_color(c_bg, c_line)

        bar = QWidget(self)
        bar.setObjectName("screenBar")
        bar.setFixedHeight(self.BAR_H)
        bar.setStyleSheet(
            "QWidget#screenBar{background:%s;border:0px;"
            "border-bottom:1px solid %s;}" % (c_bg, c_sep))
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(10, 0, 0, 0)
        lay.setSpacing(4)

        self.dot = QLabel(bar)
        self.dot.setFixedSize(8, 8)
        self.dot.setStyleSheet("background:%s;border-radius:4px;" % c_hint)
        lay.addWidget(self.dot, 0, Qt.AlignVCenter)

        self.lb_title = QLabel("分身画面", bar)
        self.lb_title.setStyleSheet(
            "color:%s;font-size:11px;font-weight:600;"
            "background:transparent;" % c_txt)
        lay.addWidget(self.lb_title, 0, Qt.AlignVCenter)

        self.lb_state = QLabel("未连接", bar)
        self._state_style = "color:%s;font-size:10px;background:transparent;" % c_hint
        self.lb_state.setStyleSheet(self._state_style)
        # 这一格是功能栏唯一的"回话窗口"：按钮为什么被拒、做完有没有生效，
        # 全靠它说。原来按 sizeHint 收紧（"未连接"三个字约 30px），flash 塞
        # 长文本进去直接被压成一条细缝 —— 用户看到的就是"点了没反应"。
        # 这里给它 stretch=1 吃掉栏里剩下的空白（宽窗口能完整显示提示），
        # 允许被压缩到 0；窄窗口放不下时由 _pop_flash 浮层兜底。
        self.lb_state.setMinimumWidth(0)
        self.lb_state.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay.addWidget(self.lb_state, 1, Qt.AlignVCenter)
        lay.addWidget(self._vline(bar, c_sep))

        # ---- 对齐 BetterGI 的按钮组：启动 / 隐藏 / 切换窗口 / 普通鼠标 ----
        # 顺序照它的标题栏排：先能干活（把程序投进分身），再把窗口收起来，
        # 然后是窗口内切换与鼠标模式，最后才是我自己加的画面工具。
        self.btn_launch = self._bar_icon(
            lay, "start.png", self._on_launch,
            "把当前启动目标投进分身（等同控制中心→启动）")

        self.btn_hide = self._bar_icon(
            lay, "hide_window.png", self._on_hide,
            "收起画面窗口，会话与连接都保留")

        self.btn_switch = self._bar_icon(
            lay, "list.png", self._on_switch_win,
            "在分身里切换前台窗口（Alt+Tab）")

        self.btn_mouse = self._bar_icon(lay, "mouse.png", self._on_mouse_mode,
                                        "点一下在普通鼠标 / 游戏鼠标之间切换")

        lay.addStretch(1)

        # ---- 控制中心：分身里没有它，用户就只能干看着画面 ----
        # 对齐 BetterGI 的「控制中心 → 启动 BetterGI」：分身窗口右上角必须有
        # 一个能把程序投进分身里的入口，否则"打开了分身却启动不了"。
        self.btn_ctl = self._bar_icon(
            lay, "control_center.png", self._on_ctl,
            "启动程序 / 小窗 / 观看模式 / 分辨率 / 窗口 / 快捷键 / 更多")
        # 窗口变窄把主按钮收走后，得有个地方点得到（BetterGI 是同一个折叠下拉）
        self.btn_more = self._bar_icon(lay, "down_arrow.png", self._on_more,
                                       "启动 / 隐藏 / 切换窗口 / 鼠标模式 / 静音")
        self.btn_more.setVisible(False)
        # 音量：对齐 BetterGI 标题栏的喇叭按钮（静音 / 在本机播放）
        self.btn_audio = self._bar_icon(lay, "audio_off.png", self._on_audio,
                                        "关闭桌面分身声音，不影响主桌面的其他程序；"
                                        "切换后会自动重连画面生效")
        lay.addWidget(self._vline(bar, c_sep))

        # ---- 画面工具组：比例锁定 + 缩放 ----
        self.btn_ratio = self._bar_btn(lay, "16:9", self._toggle_ratio, 46, 8)
        self.btn_scale_dn = self._bar_icon(
            lay, "minus.png", lambda: self._call("_step_scale", -0.1), "缩小画面")
        self.lb_scale = QLabel("", bar)
        self.lb_scale.setAlignment(Qt.AlignCenter)
        self.lb_scale.setFixedWidth(38)
        self.lb_scale.setStyleSheet(
            "color:%s;font-size:10px;background:transparent;" % c_txt)
        lay.addWidget(self.lb_scale, 0, Qt.AlignVCenter)
        self.btn_scale_up = self._bar_icon(
            lay, "add.png", lambda: self._call("_step_scale", 0.1), "放大画面")
        lay.addWidget(self._vline(bar, c_sep))

        # ---- 窗口工具组：置顶 / 最小化 / 最大化 / 关闭（贴右边）----
        # 小窗挂机按钮已移除：控制中心下拉菜单里的「小窗模式 / 还原窗口」是唯一入口，
        # 顶栏不再重复放一个小窗按钮（那格改回系统语义的最小化到任务栏）。
        self.btn_top = self._bar_icon(lay, "pin_off.png", self._on_top, "置顶",
                                      active_icon="pin_on.png")
        self.btn_min = self._bar_icon(lay, "minimize.png", self._on_min, "最小化")
        self.btn_max = self._bar_icon(lay, "maximize.png", self._on_max, "最大化")
        self.btn_close = self._bar_icon(lay, "close.png", self.close, "关闭画面窗口",
                                        tone="danger", w=38)
        self.refresh_bar()
        return bar

    def _vline(self, parent, color):
        """功能栏分组之间的竖分隔线。"""
        f = QFrame(parent)
        f.setObjectName("barSep")  # 切主题时按对象名找回，重设分隔线颜色
        f.setFixedSize(1, 14)
        f.setStyleSheet("background:%s;border:0;" % color)
        return f

    def apply_theme(self):
        """切主题：整条功能栏与窗口底色按新色板重建 QSS。

        画面窗口是独立顶层窗口，不在主窗口 findChildren 的 retheme 扫描范围内，
        构建时烘焙的 QSS（窗口底、功能栏、标题/状态/缩放文字、分隔线、点位）
        不会自动跟随主题——切到浅色后就是白字压白底。这里统一重建一遍，
        自绘按钮（_IconBtn/_Btn/_Switch）的 paintEvent 动态读 token，update 即可。
        """
        tk = {}
        try:
            tk = _tk()
        except Exception:
            pass
        c_bg = (tk.get("C_CARD") or tk.get("C_PANEL")
                or tk.get("C_DIS_BG") or "#1b1b1f")
        c_txt = tk.get("C_TXT") or tk.get("C_TEXT") or "#e6e6e6"
        c_hint = tk.get("C_HINT") or "#8a8a92"
        c_line = tk.get("C_LINE") or tk.get("C_BORDER") or "#2c2c33"
        c_sep = self._sep_color(c_bg, c_line)
        try:
            self.setStyleSheet("QWidget{background:%s;}" % tk["C_DIS_BG"])
        except Exception:
            traceback.print_exc()
        bar = getattr(self, "bar", None)
        if bar is not None:
            try:
                bar.setStyleSheet(
                    "QWidget#screenBar{background:%s;border:0px;"
                    "border-bottom:1px solid %s;}" % (c_bg, c_sep))
            except Exception:
                traceback.print_exc()
            try:
                for f in bar.findChildren(QFrame):
                    if f.objectName() == "barSep":
                        f.setStyleSheet("background:%s;border:0;" % c_sep)
            except Exception:
                traceback.print_exc()
        try:
            self.dot.setStyleSheet("background:%s;border-radius:4px;" % c_hint)
        except Exception:
            pass
        try:
            self.lb_title.setStyleSheet(
                "color:%s;font-size:11px;font-weight:600;"
                "background:transparent;" % c_txt)
        except Exception:
            pass
        # 状态标签的常规样式按新色重算：flash 结束后 _flash_end 回落到这里
        self._state_style = ("color:%s;font-size:10px;background:transparent;"
                             % c_hint)
        try:
            self.lb_state.setStyleSheet(self._state_style)
        except Exception:
            pass
        try:
            self.lb_scale.setStyleSheet(
                "color:%s;font-size:10px;background:transparent;" % c_txt)
        except Exception:
            pass
        # 提示浮层是临时态，切主题直接收掉，避免留一条旧色横条压在功能栏上
        self._flash_active = False
        try:
            self._flash_pop.setVisible(False)
        except Exception:
            pass
        # 自绘按钮按新 token 重绘
        try:
            for b in (bar.findChildren(QAbstractButton) if bar is not None
                      else []):
                b.update()
        except Exception:
            pass
        # 未连接占位面板同样烘焙了 QSS，交给页面统一重刷
        try:
            self._page._apply_ph_theme()
        except Exception:
            traceback.print_exc()
        self.update()

    def _bar_icon(self, lay, icon_name, slot, tip, tone="normal", w=30,
                  active_icon=None):
        """功能栏图标按钮：图标直接取项目 src/assets，点击转发给页面动作。"""
        b = _IconBtn(_asset_icon(icon_name), tip=tip, tone=tone, w=w,
                     h=self.BAR_H - 8)
        b._icon_name = icon_name
        b._icon_active = active_icon or icon_name
        if tone == "danger":
            # 悬停红底时换白色图标，避免深色图标压红底看不清
            b._white_icon = _asset_icon(icon_name, "#FFFFFF")
        b.clicked.connect(lambda _c=False: slot())
        lay.addWidget(b, 0, Qt.AlignVCenter)
        return b

    def _bar_btn(self, lay, text, slot, width, pad):
        b = _Btn(text, kind="plain", pad_x=pad, h=22)
        b.setFixedWidth(width)
        b.clicked.connect(slot)
        lay.addWidget(b, 0, Qt.AlignVCenter)
        return b

    def refresh_bar(self):
        """把页面状态（连接 / 置顶 / 16:9 / 缩放）回写到功能栏。"""
        try:
            pg = self._page
            ratio_on = bool(getattr(pg, "_win_16_9", True))
            self.btn_ratio.set_kind("primary" if ratio_on else "plain")
            self.lb_scale.setText("{:.0f}%".format(
                float(getattr(pg, "_scale", 1.0) or 1.0) * 100))
            top_on = bool(getattr(pg, "_win_topmost", False))
            self.btn_top.setIcon(_asset_icon(
                getattr(self.btn_top, "_icon_active", "pin_on.png") if top_on
                else getattr(self.btn_top, "_icon_name", "pin_off.png")))
            self.btn_top.set_active(top_on)
            self.btn_top.setToolTip("取消置顶" if top_on else "置顶")
            maxed = False
            try:
                maxed = bool(self.isMaximized())
            except Exception:
                maxed = False
            self.btn_max.setIcon(_restore_icon() if maxed
                                 else _asset_icon("maximize.png"))
            self.btn_max.setToolTip("还原窗口" if maxed else "最大化")
            hwnd = int(getattr(getattr(pg, "host", None), "hwnd", 0) or 0)
            if not getattr(self, "_flash_active", False):
                self.lb_state.setText("已连接" if hwnd else "未连接")
            self.dot.setStyleSheet("background:%s;border-radius:4px;"
                                   % ("#3fbf5f" if hwnd else "#8a8a92"))
            # 鼠标模式：BetterGI 平时显示「普通鼠标」，开了游戏鼠标显示「游戏鼠标」
            armed = bool(getattr(pg, "_mouse_armed", False))
            self.btn_mouse.set_active(armed)
            self.btn_mouse.setToolTip("当前是游戏鼠标，点一下切回普通鼠标" if armed
                                      else "点一下切到游戏鼠标（按住 Alt 临时释放）")
            # 音量：静音时不亮，开声时点亮，图标跟着在喇叭静音/有声之间切换
            muted = bool(pg.cfg.get("audio_muted", True))
            self.btn_audio.setIcon(_asset_icon(
                "audio_off.png" if muted else "audio_on.png"))
            self.btn_audio.set_active(not muted)
            self.btn_audio.setToolTip(
                "开启桌面分身声音（在本机播放），不影响主桌面的其他程序；"
                "切换后会自动重连画面生效" if muted else
                "关闭桌面分身声音；切换后会自动重连画面生效")
            self._fit_bar()
            if hasattr(pg, "refresh_ph"):
                pg.refresh_ph()
        except Exception:
            pass

    def _fit_bar(self):
        """窗口变窄时先收次要按钮，保证标题、状态和主力按钮不被压没。"""
        w = int(self.width() or 0)
        # 按钮换成图标后整体窄了约 180px，折叠阈值跟着下调，窄窗口能多留几个
        groups = ((760, ("btn_switch",)), (700, ("btn_scale_dn", "lb_scale",
                                                 "btn_scale_up")),
                  (650, ("btn_ratio",)), (610, ("btn_audio",)),
                  (590, ("btn_mouse",)))
        # 主按钮被收走后必须留一个「更多」入口，否则窄窗口里点不到启动 / 隐藏
        folded = False
        for limit, names in groups:
            for n in names:
                wd = getattr(self, n, None)
                if wd is not None:
                    try:
                        vis = w >= limit
                        wd.setVisible(vis)
                        if not vis and n in ("btn_switch", "btn_mouse",
                                             "btn_audio"):
                            folded = True
                    except Exception:
                        pass
        try:
            self.btn_more.setVisible(folded)
        except Exception:
            pass

    def flash(self, text, level="info"):
        """功能栏临时提示。

        页面里的 toast 只画在页面自己的标签上，画面窗口是独立顶层窗口，
        用户在分身里操作时根本看不见——控制中心点了没反应就是这样来的。
        """
        try:
            self._flash_seq = int(getattr(self, "_flash_seq", 0)) + 1
            seq = self._flash_seq
            self._flash_active = True
            s = str(text or "").strip()
            col = {"err": "#ff5c5c", "ok": "#3fbf5f",
                   "warn": "#e6a23c"}.get(level or "info", "#d9d9e0")
            self.lb_state.setText(s)
            self.lb_state.setStyleSheet(
                "color:%s;font-size:10px;background:transparent;" % col)
            # 宽窗口：状态标签吃掉空白，能完整显示；窄窗口：浮层兜底
            self._pop_flash(s, col, seq)
            QTimer.singleShot(9000, lambda: self._flash_end(seq))
        except Exception:
            pass

    def _pop_flash(self, text, col, seq):
        """提示放不下时压成一条横条：保证"点了没反应"能说清原因。

        状态标签平时只有几十像素（按钮把栏占满了），长提示会被裁掉。
        这里量一下实际可用宽度，真的放不下才铺浮层，避免无谓挡住按钮。
        """
        pop = getattr(self, "_flash_pop", None)
        if pop is None:
            return
        try:
            s = str(text or "")
            fm = QFontMetrics(pop.font())
            need = fm.horizontalAdvance(s) + 26
            have = int(self.lb_state.width()) - 4
            if not s or need <= have:
                pop.setVisible(False)
                return
            bg = _tk()["C_DIS_BG"]
            pop.setText(s)
            pop.setStyleSheet(
                "color:%s;font-size:11px;background:%s;"
                "border:1px solid %s;border-radius:4px;padding:0 10px;"
                % (col, bg, col))
            pop.setGeometry(6, 2, max(80, int(self.bar.width()) - 12),
                            max(18, int(self.BAR_H) - 4))
            pop.raise_()
            pop.setVisible(True)
            # 浮层会挡住按钮，看 4 秒就收；状态标签那一路仍留到 9 秒
            QTimer.singleShot(4000, lambda: self._hide_flash_pop(seq))
        except Exception:
            pass

    def _hide_flash_pop(self, seq):
        try:
            if seq == int(getattr(self, "_flash_seq", 0)):
                self._flash_pop.setVisible(False)
        except Exception:
            pass

    def _flash_end(self, seq):
        if seq != int(getattr(self, "_flash_seq", 0)):
            return
        self._flash_active = False
        try:
            self.lb_state.setStyleSheet(self._state_style)
        except Exception:
            pass
        try:
            self._flash_pop.setVisible(False)
        except Exception:
            pass
        self.refresh_bar()

    # ---------- 与页面动作对接 ----------
    def _call(self, name, *args):
        fn = getattr(self._page, name, None)
        if fn is None:
            return None
        try:
            return fn(*args)
        except Exception:
            return None

    def _call_r(self, name, *args):
        """同 _call，但把真实结果带回来：(ok, 文本)。

        控制中心菜单点完就消失，只剩功能栏一句话回执；如果这里静默吞掉
        异常或「方法不存在」，菜单就会稳定回报成功而实际什么都没做。
        """
        fn = getattr(self._page, name, None)
        if fn is None:
            return False, "主界面缺少 {}".format(name)
        try:
            r = fn(*args)
        except Exception as exc:
            return False, str(exc)
        if isinstance(r, tuple) and r and isinstance(r[0], bool):
            return r[0], (str(r[1]) if len(r) > 1 and r[1] else "")
        return True, ""

    def _page_hwnd(self) -> int:
        try:
            return int(getattr(self._page.host, "hwnd", 0) or 0)
        except Exception:
            return 0

    def _ensure_conn(self, action: str) -> bool:
        """需要画面在线的动作：没连就先替用户连一次，连不上如实说原因。

        原来这些按钮在未连接时只闪一句"先点打开画面"，而那句提示又被功能栏
        挤没了 —— 用户看到的就是按钮是死的。现在按一下就顺手把画面连上
        （等同点页面「打开画面」），连上接着做原动作。
        """
        if self._page_hwnd():
            return True
        self.flash("画面未连接，正在连接…", "warn")
        self._call("_open_screen")
        try:
            QApplication.processEvents()
        except Exception:
            pass
        if self._page_hwnd():
            return True
        self.flash("{}需要先连上画面：请点页面「打开画面」".format(action), "warn")
        return False

    def _toggle_ratio(self):
        self._call("_on_ratio_changed", not self._ratio_on())

    # ---------- BetterGI 同款按钮：启动 / 隐藏 / 切换窗口 / 鼠标模式 ----------
    def _on_launch(self):
        """「启动」：把当前目标程序投进分身（页面里有全套环境检查与兜底）。"""
        if not self._ensure_conn("启动程序"):
            return
        self._call("_launch_target", False)
        self.flash("已发起启动，结果见页面「运行记录」", "ok")

    def _on_hide(self):
        """「隐藏」：收窗口不断会话 —— 与关窗（X）行为一致，但入口更明白。"""
        self._call("_release_input_control")
        self.hide()

    def _on_switch_win(self):
        """「切换窗口」：往分身里发 Alt+Tab，换前台的窗口。"""
        pg = self._page
        if not self._ensure_conn("切换窗口"):
            return
        try:
            hwnd = int(getattr(pg.host, "hwnd", 0) or 0)
        except Exception:
            hwnd = 0
        if not hwnd:
            self.flash("画面句柄还没就绪，等一秒再点一次", "warn")
            return
        pg._send_combo([0x09], "Alt+Tab", win_down=False)
        self.flash("已向分身发送 Alt+Tab", "ok")

    def _on_mouse_mode(self):
        """「普通鼠标」：点一下切到游戏鼠标，再点切回普通鼠标。"""
        if not self._ensure_conn("切换鼠标模式"):
            return
        self._call("_toggle_mouse")
        self.refresh_bar()
        armed = bool(getattr(self._page, "_mouse_armed", False))
        self.flash("鼠标模式：{}".format("游戏鼠标" if armed else "普通鼠标"), "ok")

    # ---------- 控制中心：往分身里启动程序 ----------
    # ---------- 菜单基建：控制中心 / 更多 共用一套外观 ----------
    def _mk_menu(self):
        try:
            tk = _tk()
        except Exception:
            tk = {}
        c_bg = (tk.get("C_CARD") or tk.get("C_PANEL")
                or tk.get("C_DIS_BG") or "#1b1b1f")
        c_txt = tk.get("C_TXT") or tk.get("C_TEXT") or "#e6e6e6"
        c_line = tk.get("C_LINE") or tk.get("C_BORDER") or "#2c2c33"
        c_acc = tk.get("C_ACC") or "#3a7bfd"
        sep = self._sep_color(c_bg, c_line)
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu{background:%s;color:%s;border:1px solid %s;padding:4px;}"
            "QMenu::item{padding:6px 20px;border-radius:4px;}"
            "QMenu::item:selected{background:%s;color:#FFFFFF;}"
            "QMenu::separator{height:1px;background:%s;margin:4px 8px;}"
            "QMenu::indicator:checked{width:10px;height:10px;}"
            % (c_bg, c_txt, sep, c_acc, sep))
        return menu

    def _pop_menu(self, menu, btn=None):
        btn = btn if btn is not None else getattr(self, "btn_ctl", None)
        try:
            pos = (btn.mapToGlobal(QPoint(0, btn.height()))
                   if isinstance(btn, QWidget)
                   else self.mapToGlobal(QPoint(0, getattr(self, "BAR_H", 34))))
        except Exception:
            pos = self.mapToGlobal(QPoint(0, getattr(self, "BAR_H", 34)))
        menu.exec(pos)

    def _on_more(self):
        """「更多」：窗口变窄把主按钮收进来后的入口（对齐 BetterGI 的折叠下拉）。"""
        menu = self._mk_menu()
        menu.addAction("启动", self._on_launch)
        menu.addAction("隐藏", self._on_hide)
        menu.addAction("切换窗口", self._on_switch_win)
        armed = bool(getattr(self._page, "_mouse_armed", False))
        menu.addAction("切回普通鼠标" if armed else "切到游戏鼠标",
                       self._on_mouse_mode)
        menu.addSeparator()
        muted = bool(self._page.cfg.get("audio_muted", True))
        menu.addAction("开启分身声音" if muted else "关闭分身声音", self._on_audio)
        self._pop_menu(menu, getattr(self, "btn_more", None))

    def _on_audio(self):
        """音量：切换分身会话的声音（对齐 BetterGI 标题栏的喇叭按钮）。"""
        if not self._ensure_conn("切换声音"):
            return
        self._call("_toggle_audio")
        self.refresh_bar()
        self.flash("分身声音：{}".format(
            "静音" if bool(self._page.cfg.get("audio_muted", True))
            else "有声"), "ok")

    def _on_diag(self):
        """诊断与修复：跑一遍环境自检，把没通过的项直接说在功能栏上。"""
        pg = self._page
        try:
            res = probe_all()
        except Exception as exc:
            self.flash("自检执行失败：{}".format(exc), "err")
            return
        bad = []
        for r in res or []:
            if r.get("status") == "fail" or (r.get("block")
                                             and r.get("status") != "ok"):
                bad.append(r.get("name") or r.get("key") or "")
        try:
            pg._probe_apply()
        except Exception:
            pass
        if bad:
            self.flash("自检未通过：{}（页面「环境自检」里有修复入口）"
                       .format("、".join([b for b in bad if b][:3])), "warn")
        else:
            self.flash("环境自检通过；逐项结果见页面「环境自检」", "ok")

    def _set_fit(self, adaptive):
        """窗口 → 自适应 / 1:1（对齐 BetterGI 的 UseAdaptive / UseOneToOne）。"""
        self._call("_set_fit", adaptive)
        self.refresh_bar()

    def _act(self, slot, msg):
        """菜单项通用包装：跑完在功能栏回一句话。

        菜单点下去就消失，用户只剩一条没有任何反馈的画面 —— 这里统一补回执，
        成功说做了什么，失败把异常原话说出来（不吞）。

        slot 返回 (ok, 文本) 时以真实结果为准：_call_r 报失败就不再打成功文案，
        否则「没有分身画面窗口」这类错误会被一句「已发送」盖掉。
        """
        r = None
        try:
            r = slot()
        except Exception as exc:
            self.flash("操作失败：{}".format(exc), "err")
            return
        try:
            self.refresh_bar()
        except Exception:
            pass
        if isinstance(r, tuple) and r and isinstance(r[0], bool):
            if not r[0]:
                self.flash("操作未完成：{}".format(r[1] if len(r) > 1 else ""), "err")
                return
            if len(r) > 1 and r[1]:
                self.flash(str(r[1]), "ok")
                return
        self.flash(msg, "ok")

    def _on_ctl(self):
        """控制中心：逐项对齐 BetterGI 的 ChildSessionWindow 控制中心下拉。

        画面窗口是独立顶层窗口，页面里那套「确认执行」按钮在这里根本不可见，
        所以启动不再走页内确认条——用户在这个菜单里点下具体程序，就是授权本身。
        """
        pg = self._page
        menu = self._mk_menu()

        # —— 启动：BetterGI 只有「运行 BetterGI」，这里保留本程序三个启动目标
        menu.addAction("启动 BetterGI",
                       lambda: self._call("launch_to_session", "bettergi"))
        menu.addAction("启动 原神",
                       lambda: self._call("launch_to_session", "game"))
        menu.addAction("启动 原神 + BetterGI",
                       lambda: self._call("launch_to_session", "both"))
        menu.addAction("启动自定义程序…", self._on_launch_custom)
        menu.addSeparator()

        # —— 窗口模式 / 观看模式（BetterGI：WindowSizeMode / WatchMode）
        small = bool(getattr(pg, "_win_small", False))
        act = menu.addAction("还原窗口" if small else "小窗模式", self._on_small)
        act.setToolTip("把桌面分身窗口还原到默认大小" if small
                       else "把桌面分身窗口缩到 560×315，并按 16:9 置顶挂机")
        # 文案与禁用态都读窗口真实状态，不看本地 _cap_on，避免「明明能点却说是观看模式」
        try:
            _hwnd = pg._screen_hwnd()
        except Exception:
            _hwnd = 0
        watch = (not screen_input_state(_hwnd)) if _hwnd else True
        act = menu.addAction("控制模式" if watch else "观看模式",
                             lambda: self._act(
                                 lambda: self._call_r("_toggle_watch_view"),
                                 "已切换观看 / 控制模式"))
        act.setToolTip("退出观看模式，键鼠恢复生效" if watch
                       else "桌面分身画面仅可观看，键鼠不会生效")
        menu.addSeparator()

        # —— 桌面分辨率（BetterGI：SelectDefaultResolution，勾选当前值）
        res_menu = menu.addMenu("桌面分辨率")
        cur = (int(pg.cfg.get("session_w", 1920) or 1920),
               int(pg.cfg.get("session_h", 1080) or 1080))
        for rw, rh in _RES_LIST:
            a = res_menu.addAction("{} × {}".format(rw, rh))
            a.setCheckable(True)
            a.setChecked((rw, rh) == cur)
            a.triggered.connect(
                lambda _c=False, rw=rw, rh=rh: self._act(
                    lambda: self._call("_set_res", rw, rh),
                    "桌面分辨率已选 {}×{}，重新连接画面后生效".format(rw, rh)))

        # —— 窗口（BetterGI：UseAdaptive / UseOneToOne / KeepAspectRatio）
        win_menu = menu.addMenu("窗口")
        fit = bool(pg.cfg.get("fit_mode", True))
        a = win_menu.addAction("自适应")
        a.setCheckable(True)
        a.setChecked(fit)
        a.triggered.connect(lambda _c=False: self._act(
            lambda: self._set_fit(True), "窗口模式：自适应"))
        a = win_menu.addAction("1:1")
        a.setCheckable(True)
        a.setChecked(not fit)
        a.triggered.connect(lambda _c=False: self._act(
            lambda: self._set_fit(False), "窗口模式：1:1"))
        win_menu.addSeparator()
        a = win_menu.addAction("保持宽高比")
        a.setCheckable(True)
        a.setChecked(bool(getattr(pg, "_win_16_9", True)))
        a.setToolTip("锁死 16:9，画面不变形；关掉后可自由拖拽窗口")

        def _flip_ratio(_c=False):
            self._act(self._toggle_ratio,
                      "保持宽高比：{}".format(
                          "已关闭，可自由拖拽窗口" if self._ratio_on() else "已开启 16:9"))

        a.triggered.connect(_flip_ratio)

        # —— 快捷键（BetterGI：ToggleSendSystemShortcutsToRemote + Win+D / Win+Tab）
        key_menu = menu.addMenu("快捷键")
        a = key_menu.addAction("系统组合键发送到桌面分身")
        a.setCheckable(True)
        a.setChecked(bool(pg.cfg.get("send_sys_keys", True)))
        a.setToolTip("开启后 Alt+Tab、Windows 键等直接发到分身里；改完重新连接画面生效")

        def _flip_keys(_c=False):
            self._act(lambda: self._call("_toggle_sys_keys"),
                      "系统组合键发送设置已切换，重新连接画面后生效")

        a.triggered.connect(_flip_keys)
        key_menu.addSeparator()
        key_menu.addAction("发送 Win+D（显示桌面）",
                           lambda: self._act(lambda: self._call_r("_send_win_d"),
                                             "已向分身发送 Win+D"))
        key_menu.addAction("发送 Win+Tab（切换窗口）",
                           lambda: self._act(lambda: self._call_r("_send_win_tab"),
                                             "已向分身发送 Win+Tab"))

        # —— 更多（BetterGI：LaunchExecutable / SaveCredential /
        #             ClearSavedCredential / OpenDiagnostics）
        more = menu.addMenu("更多")
        more.addAction("以管理员权限启动…", self._on_launch_exe)
        more.addSeparator()
        more.addAction("保存登录密码…", self._on_save_cred)
        more.addAction("清除已保存的登录密码", self._on_clear_cred)
        more.addSeparator()
        more.addAction("诊断与修复…", self._on_diag)

        self._pop_menu(menu, self.btn_ctl)

    # ---- 更多子菜单：确认框必须开在画面窗口自己身上 ----
    def _on_launch_custom(self):
        """启动自定义程序…：选完文件要按真实结果回执，取消不能装成已启动。"""
        ok, text = self._call_r("pick_and_launch_to_session")
        if ok:
            self.flash(text or "已发起启动，结果见页面「运行记录」", "ok")
            return
        if text in ("cancel", "connecting"):
            self.flash("已取消，没有选择程序" if text == "cancel"
                       else "正在连接分身，连上后再选一次程序即可", "warn")
            return
        self.flash("启动未完成：{}".format(text), "err")

    def _on_launch_exe(self):
        """以管理员权限启动：确认框开在画面窗口里。

        主界面那套 _ask_inline 是页内确认条（页面按钮），画面窗口是独立顶层
        窗口，看不到它，点了只会觉得没反应；这里改成自己的确认框。
        """
        path, _f = QFileDialog.getOpenFileName(
            self, "选择要在分身里启动的程序", "", "程序 (*.exe)")
        if not path:
            self.flash("已取消，没有选择程序", "warn")
            return
        dlg = _ConfirmDialog(
            self,
            "以管理员权限启动",
            "将通过一次性计划任务（/IT 交互式 + 最高权限）把 {} 启动到分身会话，"
            "启动后自动删除该任务。".format(os.path.basename(path)),
            "需要分身会话已经存在（画面已连接且登录过）。",
            ok_text="启动",
            cancel_text="取消",
        )
        dlg.exec()
        if not dlg.chosen():
            self.flash("已取消，未启动程序", "warn")
            return
        ok, text = self._call_r("_launch_exe_confirmed", path)
        self.flash(text if text else ("已投递到分身" if ok else "启动失败"),
                   "ok" if ok else "err")

    def _on_save_cred(self):
        """保存登录密码：画面窗口里没有账号密码输入框，把人送回主界面凭据卡。"""
        ok, _t = self._call_r("_focus_cred_card")
        self.flash("请在主界面「登录凭据」填写账户与密码后点保存" if ok
                   else "请打开主界面「桌面分身」页，在登录凭据里填写账户密码",
                   "ok" if ok else "warn")

    def _on_clear_cred(self):
        """清除已保存的登录密码：删凭据 + 删免密 .rdp，先在画面窗口里问一次。"""
        dlg = _ConfirmDialog(
            self,
            "清除已保存的登录密码",
            "将删除 Windows 凭据管理器里保存的分身登录凭据，"
            "并删除配套的免密 .rdp 文件。",
            "删除后下次连接画面需要手动输入账户密码。",
            ok_text="清除",
            cancel_text="取消",
            danger=True,
        )
        dlg.exec()
        if not dlg.chosen():
            self.flash("已取消，凭据未改动", "warn")
            return
        ok, text = self._call_r("_clear_cred")
        self.flash(text if text else ("已清除保存的登录密码" if ok else "清除失败"),
                   "ok" if ok else "err")

    def _on_top(self):
        self._call("_toggle_topmost")
        self.refresh_bar()
        on = bool(getattr(self._page, "_win_topmost", False))
        self.flash("窗口已{}置顶".format("设为" if on else "取消"), "ok")

    def _on_small(self):
        """小窗 / 还原：已经在小窗模式时再点一次就是还原（与 BetterGI 的菜单同义）。"""
        if bool(getattr(self._page, "_win_small", False)):
            self._call("_restore_window")
            self.refresh_bar()
            self.flash("画面窗口已还原", "ok")
        else:
            self._call("_small_window")
            self.refresh_bar()
            self.flash("已切到小窗 560×315（置顶挂机）", "ok")

    def _on_max(self):
        self._call("_max_window")
        self.refresh_bar()
        self.flash("画面窗口已最大化", "ok")

    def _on_min(self):
        """最小化到任务栏。会话不断开，点任务栏图标即可还原。"""
        self.showMinimized()
        self.refresh_bar()

    # ---------- 16:9 高度联动 ----------
    def _ratio_on(self):
        try:
            return bool(getattr(self._page, "_win_16_9", True))
        except Exception:
            return True

    def content_h(self, w):
        """宽度 w 下画面应有的高度（16:9）。"""
        return int(round(max(1, w) * 9 / 16.0))

    def _sync_scale_from_width(self):
        """手动拖过窗口后，把面板上的百分比按实际宽度反算回来。

        原来百分比只在点加减号时更新，用户自己拖窗口时标签仍写着 50%，
        看起来就是"显示的百分比和窗口实际大小根本不对应"。
        """
        pg = getattr(self, "_page", None)
        if pg is None:
            return
        try:
            base_w = int(pg.cfg.get("session_w", 1920) or 1920)
            if base_w <= 0:
                return
            s = max(0.3, min(1.5, round(float(self.width()) / float(base_w), 2)))
            if abs(s - float(getattr(pg, "_scale", s) or s)) < 0.01:
                return
            pg._scale = s
            try:
                pg._set_cfg("screen_scale", s)
            except Exception:
                pass
            pg._refresh_screen_bar()
        except Exception:
            pass

    def apply_ratio_lock(self):
        """锁住高度 = 功能栏 + 宽度×9/16：只能横向拖拽，画面始终顶满。"""
        if (getattr(self, "_in_sizing", False)
                or self._lock_guard or not self._ratio_on()
                or self.isMaximized() or self.isFullScreen()):
            return
        w = max(self.MIN_W, self.width())
        th = self.BAR_H + self.content_h(w)
        self._lock_guard = True
        try:
            self.setMinimumHeight(th)
            self.setMaximumHeight(th)
            if self.width() != w or self.height() != th:
                self.resize(w, th)
        finally:
            self._lock_guard = False

    def unlock_ratio(self):
        """撤销高度锁（最大化 / 关掉 16:9 / 改最小尺寸前用）。"""
        self._lock_guard = True
        try:
            self.setMinimumSize(self.MIN_W, 270)
            self.setMaximumHeight(16777215)
        finally:
            self._lock_guard = False

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self._ratio_on():
            self.apply_ratio_lock()
        self._sync_ph()
        self._fit_bar()

    def _sync_ph(self):
        """占位面板不吃布局，自己贴着功能栏下沿铺满（否则会撑高窗口）。"""
        ph = getattr(self._page, "ph_screen", None)
        try:
            if ph is not None and ph.parent() is self:
                ph.setGeometry(0, self.BAR_H, self.width(),
                               max(0, self.height() - self.BAR_H))
        except Exception:
            pass

    def showEvent(self, e):
        super().showEvent(e)
        self.apply_ratio_lock()
        self.refresh_bar()
        self._sync_ph()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.WindowStateChange:
            if self.isMinimized():
                # 最小化不参与比例锁：否则按宽度反算高度会搅乱还原后的尺寸
                self.refresh_bar()
                return
            if self.isMaximized() or self.isFullScreen():
                self.unlock_ratio()
            else:
                self.apply_ratio_lock()
            # 最大化 / 还原后按钮图标与提示要跟着换（最大化 ↔ 还原）
            self.refresh_bar()

    def closeEvent(self, e):
        # 关闭画面窗口 = 本次分身结束：确认后断画面 + 注销分身会话，不留残留。
        # 只想收窗口不收会话时用功能栏的「隐藏」；那里走 hide，不进这里。
        if getattr(self, "_force_close", False):
            e.accept()
            self._teardown_close()
            return
        # 注销会连带杀掉分身里的游戏与工具，误触代价大：先二次确认
        e.ignore()
        if not self._confirm_close():
            return
        self._force_close = True
        self._teardown_close()

    def _confirm_close(self) -> bool:
        sid = 0
        try:
            sid = int(wts_child_session_id() or 0)
        except Exception:
            sid = 0
        dlg = _ConfirmDialog(
            self,
            "关闭画面窗口",
            "关闭画面窗口会注销分身会话{}，"
            "里面正在运行的游戏和工具会被强制结束。".format(
                " {}".format(sid) if sid else ""),
            "只想收起窗口、让分身继续跑请点「取消」，"
            "再用功能栏的「隐藏」。",
            ok_text="注销并关闭",
            cancel_text="取消",
            danger=True,
        )
        dlg.exec()
        return dlg.chosen()

    def _teardown_close(self):
        """真正落地关闭：还输入控制权 → 断画面 → 注销分身 → 收窗口。"""
        try:
            self._page._release_input_control()
        except Exception:
            pass
        if not getattr(self, "_logoff_on_close_done", False):
            self._logoff_on_close_done = True
            try:
                self._page._logoff_on_close()
            except Exception:
                pass
        self.hide()



class DesktopSessionPage(QWidget):
    """桌面分身 + 失败重试 合并页。"""

    sig_tip = Signal(str, str)   # 子线程 → 页面提示(text, level)

    # ---------- 绘制 ----------
    def paintEvent(self, _e):
        """自绘不透明底色。

        重影修复：本页原先全链路 WA_TranslucentBackground（页面 / QScrollArea /
        viewport / content 均透明且 viewport 不铺底），父窗口又是分层透明窗口，
        滚动或局部重绘时旧像素不会被擦除，新帧叠在旧帧上就表现为"画了两遍"。
        这里自己按主题色铺满，彻底切断对父级重绘的依赖。
        """
        t = _tk()
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(t["C_MAIN"]))

    # 页内小工具行
    @staticmethod
    def _row(parent_layout, spacing=8, margins=(0, 0, 0, 0)):
        w = QWidget()
        w.setAttribute(Qt.WA_TranslucentBackground, True)
        lay = QHBoxLayout(w)
        lay.setContentsMargins(*margins)
        lay.setSpacing(spacing)
        parent_layout.addWidget(w)
        return lay

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cfg = load_cfg()
        # 旧配置迁移：v1 时代画面塞在本页里；v2 时代误判成"弹独立窗口才像
        # BetterGI"，结果变成每次开一个 mstsc 外部窗口、页面里只剩一个空框。
        # v3 起改用 ActiveX 控件（MsRdpClient10 + ConnectToChildSession）把
        # 子会话画面真正嵌进本页，这也是 BetterGI / AUTO-MAS 的做法。
        _ver = int(self.cfg.get("_ui_ver", 1) or 1)
        if _ver < 3:
            self.cfg["embed_screen"] = True
            self.cfg["_ui_ver"] = 3
            save_cfg(self.cfg)
        self._probe = []
        self._env_rows = {}
        self._tail_path = ""
        self._tail_pos = 0
        self._account_hint = ""   # 日志里最近一次「切换账号」，仅用于失败推送提示
        self._fail_count = 0
        self._retry_used = 0
        self._pending = None
        self._verify_queue = []
        self._last_export = ""
        self._rec_buf = []
        self._log_buf = []
        self._notifier = None
        self._fail_seen = {}
        self._last_fail_ts = 0.0
        self._last_retry_ts = 0.0
        self._probed_once = False
        self._cap_on = False
        # 游戏鼠标（Raw Input 转发）与独立浮窗状态
        self.mouse = _GameMouse(self._screen_rect, lambda: self.host)
        self._mouse_armed = False
        self._win_16_9 = bool(self.cfg.get("win_16_9", True))
        self._scale = float(self.cfg.get("screen_scale", 0.6) or 0.6)
        self._rdp_file = os.path.join(os.path.dirname(_RECORD_DIR),
                                      "child_session.rdp")
        self._cred_warned = False
        self.sig_tip.connect(self._toast)

        # 切页不刷新修复：本页零 QSS 且自绘 paintEvent，不能再挂 WA_StyledBackground
        # （样式表不画背景时会被当半透明，分层主窗口切页后保留上一页旧帧）。
        # 改为显式不透明绘制，切页立即整块覆盖。
        self.setAttribute(Qt.WA_StyledBackground, False)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.scroll = _PageScroll(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setAttribute(Qt.WA_StyledBackground, False)
        self.scroll.setAutoFillBackground(True)
        self.scroll.viewport().setAttribute(Qt.WA_StyledBackground, False)
        root.addWidget(self.scroll, 1)

        self.content = QWidget()
        # 滚动底色与页面一致：不透明窗口下原生滚动会先刷底再贴内容，
        # 用默认调色板会闪出浅色底
        _bg = QColor(_tk()["C_MAIN"])
        for _w in (self.scroll.viewport(), self.content):
            _pal = _w.palette()
            _pal.setColor(QPalette.Window, _bg)
            _w.setPalette(_pal)
            _w.setAutoFillBackground(True)
        self.v = QVBoxLayout(self.content)
        self.v.setContentsMargins(16, 14, 16, 16)
        self.v.setSpacing(11)
        self.scroll.setWidget(self.content)

        self._build_head()
        self._build_hero()
        # 简易模式：下面这些配置项全部收进「更多设置」，默认收起。
        # 小白只需要看到上面一个按钮，不再被一堆开关和姿态按钮吓到。
        self.adv = QWidget()
        self.adv.setAttribute(Qt.WA_TranslucentBackground, True)
        self.adv_lay = QVBoxLayout(self.adv)
        self.adv_lay.setContentsMargins(0, 0, 0, 0)
        self.adv_lay.setSpacing(11)
        self.v.addWidget(self.adv)
        self._main_v = self.v
        self.v = self.adv_lay
        self._build_env()
        self._build_ctrl()
        self._build_cred()
        self._build_screen()
        self._build_notes()
        self._build_watch()
        self._build_records()
        self._build_log()
        self.v = self._main_v
        self.adv.setVisible(False)
        self.v.addStretch(1)
        self._apply_bg_palette()
        self._refresh_cred_state()
        self._apply_child_instance_ui()

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        # 游戏鼠标需要比状态刷新更快的前台判定（200ms），否则切出窗口后
        # 光标仍被钉在画面区里，用户会觉得"鼠标卡住了"
        self.mouse_timer = QTimer(self)
        self.mouse_timer.setInterval(200)
        self.mouse_timer.timeout.connect(self._tick_mouse)
        self.mouse_timer.start()

        self._install_shortcuts()
        QTimer.singleShot(60, self._do_probe)

    # ---------------- 实例身份：分身版界面 ----------------
    def _apply_child_instance_ui(self):
        """分身版界面不提供「再开分身」的入口（对齐 BetterGI 的实例类型语义）。

        分身版本体就是被投递进子会话的那个实例，它再去创建/连接子会话就是
        分身里开分身，一层套一层。所以这里直接把入口置灰并说清原因。
        """
        self._is_child_instance = in_child_instance()
        if not self._is_child_instance:
            return
        try:
            for b in (getattr(self, "btn_hero", None), getattr(self, "btn_connect", None)):
                if b is None:
                    continue
                b.setEnabled(False)
                b.setText("分身版：不能再开分身")
                b.setToolTip("当前程序运行在分身会话里。分身里不能再打开分身（防止嵌套），"
                             "要开分身请回本体的主窗口操作。")
            sw = getattr(self, "sw_autostart", None)
            if sw is not None:
                sw.setEnabled(False)
                sw.setToolTip("分身版里不会再投递第二个分身实例")
        except Exception:
            pass
        self._append_log("[分身版] 当前是分身版实例（会话 {}）：已禁用「打开分身」入口，"
                         "防止分身嵌套".format(current_session_id()))

    # ---------------- 构建：标题 ----------------
    def _build_head(self):
        lay = self._row(self.v, spacing=8)
        self.lb_title = _Label("桌面分身", size=15, bold=True)
        lay.addWidget(self.lb_title)
        self.lb_state = _Label("状态：未检测", size=11, color_key="C_TEXT_DIM")
        lay.addWidget(self.lb_state)
        lay.addStretch(1)
        self.btn_confirm = _Btn("确认执行", kind="primary", pad_x=12)
        self.btn_confirm.clicked.connect(self._do_confirm)
        self.btn_confirm.hide()
        lay.addWidget(self.btn_confirm)
        self.btn_probe = _Btn("重新检测", kind="plain")
        self.btn_probe.clicked.connect(self._do_probe)
        lay.addWidget(self.btn_probe)

        self.lb_tip = _Label("", size=11, color_key="C_HINT", wrap=True)
        self.lb_tip.hide()
        self.v.addWidget(self.lb_tip)

    # ---------------- 构建：一键区（默认可见） ----------------
    def _build_hero(self):
        """极简主区：一句人话 + 一个大按钮。其余配置全部藏在「更多设置」里。"""
        self.card_hero = _Card("开始使用")
        bl = self.card_hero.body_layout
        lay = self._row(bl, spacing=10)
        self.btn_hero = _Btn("打开分身画面", kind="primary", pad_x=18, h=40)
        self.btn_hero.setToolTip("首次使用会自动检查并修好远程桌面，然后弹出独立画面窗口")
        self.btn_hero.clicked.connect(self._one_click_open)
        lay.addWidget(self.btn_hero)
        self.btn_hero_close = _Btn("关闭画面", kind="plain", pad_x=14, h=40)
        self.btn_hero_close.setToolTip("断开分身画面，分身里的程序仍在运行")
        self.btn_hero_close.clicked.connect(self._close_screen)
        lay.addWidget(self.btn_hero_close)
        lay.addStretch(1)
        self.btn_adv = _Btn("更多设置", kind="plain", pad_x=12, h=26)
        self.btn_adv.setToolTip("环境自检、登录凭据、分辨率、键鼠、日志等，平时不用管")
        self.btn_adv.clicked.connect(self._toggle_adv)
        lay.addWidget(self.btn_adv)
        self.lb_hero_hint = _Label("", size=11, color_key="C_HINT", wrap=True)
        self.lb_hero_hint.hide()
        bl.addWidget(self.lb_hero_hint)
        self.v.addWidget(self.card_hero)

    def _toggle_adv(self):
        self._adv_open = not getattr(self, "_adv_open", False)
        self.adv.setVisible(self._adv_open)
        self.btn_adv.setText("收起设置" if self._adv_open else "更多设置")
        # 画面已经搬进独立窗口，收起「更多设置」不再影响画面显示


    def _screen_window(self):
        """画面独立窗口（懒创建）：把画面宿主搬进顶层窗口。

        注意顺序：host 必须先挂到已经显示过的顶层窗口上，connect_ax 用
        self.host.winId() 创建 RDP 控件，窗口没就位时那个句柄是无效的。
        """
        win = getattr(self, "_screen_win", None)
        if win is not None:
            return win
        win = _ScreenWindow(self, None)
        # 别让这个窗口参与"最后一个窗口关掉就退出"的判定：主窗口才是主角
        win.setAttribute(Qt.WA_QuitOnClose, False)
        self.host.setParent(win)
        self.host.setMinimumHeight(0)
        self.host.setMaximumHeight(16777215)
        lay = QVBoxLayout(win)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(win.bar, 0)
        lay.addWidget(self.host, 1)
        self.host.show()
        # 未连接时的占位面板：浮在画面宿主之上，连上就自动让开。
        # 旧版这里是块纯黑留白，用户点开窗口只看到一片黑，根本不知道下一步要干嘛。
        self._build_ph(win)
        self._screen_win = win
        # 初始尺寸必须按配置里的缩放算：原来这里写死 1440×810，面板上却显示
        # 配置里的百分比（比如 50%），用户看到的就是"写着 50%、窗口却有 75%
        # 那么大"，不动一下加减号永远对不上。
        self._fix_ratio()
        win._sync_ph()
        return win

    # ---------------- 未连接占位面板：启动并连接 ----------------
    def _build_ph(self, win):
        tk = {}
        try:
            tk = _tk()
        except Exception:
            pass
        c_bg = tk.get("C_DIS_BG") or tk.get("C_CARD") or "#1b1b1f"
        c_txt = tk.get("C_TXT") or tk.get("C_TEXT") or "#e6e6e6"
        c_hint = tk.get("C_HINT") or "#8a8a92"
        c_acc = tk.get("C_ACC") or "#3a7bfd"

        ph = QWidget(win)
        ph.setObjectName("screenPh")
        ph.setStyleSheet(
            "QWidget#screenPh{background:%s;border:0;}" % c_bg)
        v = QVBoxLayout(ph)
        v.setContentsMargins(24, 24, 24, 24)
        v.setSpacing(8)
        v.addStretch(1)

        t1 = QLabel("桌面分身已启动，等待连接", ph)
        t1.setAlignment(Qt.AlignCenter)
        t1.setStyleSheet("color:%s;font-size:15px;font-weight:600;"
                         "background:transparent;" % c_txt)
        v.addWidget(t1)
        self._ph_t1 = t1

        t2 = QLabel("桌面分身会话仍在运行，点击「启动并连接」可重新建立 RDP 连接。", ph)
        t2.setAlignment(Qt.AlignCenter)
        t2.setWordWrap(True)
        t2.setStyleSheet("color:%s;font-size:11px;background:transparent;" % c_hint)
        v.addWidget(t2)
        self._ph_t2 = t2

        self.lb_ph_state = QLabel("RDP 未连接", ph)
        self.lb_ph_state.setAlignment(Qt.AlignCenter)
        self.lb_ph_state.setStyleSheet(
            "color:%s;font-size:11px;font-weight:600;background:transparent;" % c_acc)
        v.addWidget(self.lb_ph_state)
        v.addSpacing(6)

        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_ph_connect = _Btn("启动并连接", kind="primary", pad_x=22, h=32)
        self.btn_ph_connect.setFixedWidth(148)
        self.btn_ph_connect.clicked.connect(self._one_click_open)
        row.addWidget(self.btn_ph_connect)
        row.addStretch(1)
        v.addLayout(row)

        self.lb_ph_help = QLabel(
            '<a href="help" style="color:%s;text-decoration:none;">查看帮助文档</a>' % c_acc,
            ph)
        self.lb_ph_help.setAlignment(Qt.AlignCenter)
        self.lb_ph_help.setStyleSheet("background:transparent;font-size:11px;")
        self.lb_ph_help.setCursor(Qt.PointingHandCursor)
        self.lb_ph_help.linkActivated.connect(self._ph_help)
        v.addWidget(self.lb_ph_help)

        t3 = QLabel("连接成功后，此处会自动切换为桌面分身画面。", ph)
        t3.setAlignment(Qt.AlignCenter)
        t3.setStyleSheet("color:%s;font-size:10px;background:transparent;" % c_hint)
        v.addWidget(t3)
        self._ph_t3 = t3
        v.addSpacing(10)

        t4 = QLabel("游戏鼠标模式下，按住 Alt 可临时释放并显示本地鼠标。", ph)
        t4.setAlignment(Qt.AlignCenter)
        t4.setStyleSheet("color:%s;font-size:10px;background:transparent;" % c_hint)
        v.addWidget(t4)
        self._ph_t4 = t4
        v.addStretch(1)

        self.ph_screen = ph
        ph.hide()
        self.refresh_ph()
        return ph

    def _apply_ph_theme(self):
        """占位面板的 QSS 是构建时烘焙的，切主题后按新色板重写一遍。

        占位面板挂在独立的画面窗口里，主程序 retheme 扫不到；不重写就会出现
        浅色主题下"白底 + 白字标题"整个面板只剩空白的问题。
        """
        ph = getattr(self, "ph_screen", None)
        if ph is None:
            return
        tk = {}
        try:
            tk = _tk()
        except Exception:
            return
        c_bg = (tk.get("C_DIS_BG") or tk.get("C_CARD")
                or tk.get("C_PANEL") or "#1b1b1f")
        c_txt = tk.get("C_TXT") or tk.get("C_TEXT") or "#e6e6e6"
        c_hint = tk.get("C_HINT") or "#8a8a92"
        c_acc = tk.get("C_ACC") or "#3a7bfd"
        try:
            ph.setStyleSheet("QWidget#screenPh{background:%s;border:0;}" % c_bg)
        except Exception:
            traceback.print_exc()
        pairs = (
            (getattr(self, "_ph_t1", None),
             "color:%s;font-size:15px;font-weight:600;background:transparent;"
             % c_txt),
            (getattr(self, "_ph_t2", None),
             "color:%s;font-size:11px;background:transparent;" % c_hint),
            (getattr(self, "lb_ph_state", None),
             "color:%s;font-size:11px;font-weight:600;background:transparent;"
             % c_acc),
            (getattr(self, "_ph_t3", None),
             "color:%s;font-size:10px;background:transparent;" % c_hint),
            (getattr(self, "_ph_t4", None),
             "color:%s;font-size:10px;background:transparent;" % c_hint),
        )
        for w, css in pairs:
            if w is None:
                continue
            try:
                w.setStyleSheet(css)
            except Exception:
                traceback.print_exc()
        lb = getattr(self, "lb_ph_help", None)
        if lb is not None:
            try:
                lb.setText('<a href="help" style="color:%s;text-decoration:none;">'
                           '查看帮助文档</a>' % c_acc)
                lb.setStyleSheet("background:transparent;font-size:11px;")
            except Exception:
                traceback.print_exc()
        # 面板里的按钮是自绘控件（paintEvent 动态读 token），重绘即可
        for w in ph.findChildren(QWidget):
            try:
                w.update()
            except Exception:
                pass

    def _ph_help(self, _href=None):
        """占位面板里的「查看帮助文档」：有本地文档就打开，没有就给出操作要点。"""
        cand = []
        try:
            base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            cand = [os.path.join(base, "README.md"),
                    os.path.join(base, "docs", "desktop_session.md")]
        except Exception:
            cand = []
        for p in cand:
            try:
                if os.path.isfile(p):
                    os.startfile(p)
                    return
            except Exception:
                pass
        self._toast("要点：先点「启用子会话」并保持管理员运行，再点「启动并连接」；"
                    "进入画面后用 Windows 账户密码登录（PIN / 指纹不行）", "info")

    def refresh_ph(self):
        """占位面板随连接状态显隐：有画面就让开，没画面就顶上来。"""
        ph = getattr(self, "ph_screen", None)
        if ph is None:
            return
        try:
            hwnd = int(getattr(self.host, "hwnd", 0) or 0)
        except Exception:
            hwnd = 0
        try:
            if hwnd:
                ph.hide()
                return
            sid = int(wts_child_session_id() or 0)
            txt = ("RDP 未连接 · 桌面分身会话 {}".format(sid) if sid
                   else "RDP 未连接 · 尚未建立桌面分身会话")
            self.lb_ph_state.setText(txt)
            ph.show()
            ph.raise_()
        except Exception:
            pass

    def _show_screen_window(self):
        win = self._screen_window()
        # 上次关闭置上的标记要复位，否则这一轮关窗既不会确认也不会注销
        win._force_close = False
        win._logoff_on_close_done = False
        if not win.isVisible():
            win.show()
            # 分身画面拉起不再发手机通知（事件已从通知表移除）
        win.raise_()
        win.activateWindow()
        return win

    def _show_screen_area(self):
        """画面在独立窗口里：这里只负责把那个窗口摆到眼前。"""
        try:
            if self.host.hwnd or getattr(self, "_screen_win", None) is not None:
                self._show_screen_window()
        except Exception:
            pass


    def _one_click_open(self):
        """一个按钮走完全程：已开着就提到前台；没启用就先问再启用；环境没修就先修。"""
        hwnd = self.host.hwnd if hasattr(self, "host") else 0
        if hwnd:
            # 画面在独立窗口里：把那个窗口提到前台即可
            self._show_screen_area()
            self._toast("画面窗口已在运行，已切到前台", "info")
            return

        # 远程桌面 / 服务没开：先一键修，再连
        bad = [r for r in (self._probe or [])
               if r.get("key") in ("rdp", "termservice", "hello")
               and r.get("status") == "fail"]
        if bad:
            names = "、".join(r.get("value", "") or r.get("key", "") for r in bad)
            self._ask_inline("远程桌面还没准备好（{}）。点确认会先自动修好再打开画面。"
                             "（本程序当前：{}）".format(names, admin_state_text()),
                             self._fix_env_then_open)
            return
        # 分身能力没就绪：交给 _open_screen 里的 _ensure_child_sessions 处理
        # （它会在连接前真正调 WTSEnableChildSessions 打开系统开关，失败就明说原因）。
        # 以前这里用 API 存在性当判据，几乎恒真 → 检查形同虚设，直接放行去连，
        # 结果就是画面永远卡在「正在连接」。
        self._open_screen()

    def _fix_env_then_open(self):
        self._enable_rdp()
        self._start_termservice()
        self._fix_password_login()
        QTimer.singleShot(2500, self._one_click_open)

    def _enable_then_open(self):
        self._apply_session(True)
        QTimer.singleShot(2500, self._one_click_open)


    def _build_env(self):
        self.card_env = _Card("环境自检（发布前必须全绿）")
        bl = self.card_env.body_layout
        for key, name, _fn, block in _PROBES:
            lay = self._row(bl, spacing=8)
            dot = _Dot("idle")
            lay.addWidget(dot, 0, Qt.AlignVCenter)
            lb = _Label(name, size=11)
            lb.setFixedWidth(96)
            lay.addWidget(lb)
            val = _Label("待检测", size=11, color_key="C_TEXT_DIM", wrap=True)
            lay.addWidget(val, 1)
            fix = _Btn("修复", kind="plain", pad_x=9, h=22)
            fix.setVisible(False)
            lay.addWidget(fix)
            self._env_rows[key] = {"dot": dot, "name": lb, "val": val, "fix": fix, "block": block}
            if key == "rdp":
                fix.clicked.connect(lambda: self._enable_rdp())
            elif key == "termservice":
                fix.clicked.connect(lambda: self._start_termservice())
            elif key == "child":
                fix.clicked.connect(lambda: self._toggle_session(True, from_fix=True))
            elif key == "hello":
                fix.clicked.connect(lambda: self._fix_password_login())
        self.lb_env_sum = _Label("", size=11, color_key="C_HINT", wrap=True)
        bl.addWidget(self.lb_env_sum)
        self.v.addWidget(self.card_env)

    # ---------------- 构建：分身控制 ----------------
    def _build_ctrl(self):
        self.card_ctrl = _Card("分身控制")
        bl = self.card_ctrl.body_layout

        lay = self._row(bl, spacing=8)
        lay.addWidget(_Label("启用子会话", size=11))
        self.sw_session = _Switch(bool(self.cfg.get("session_on")))
        self.sw_session.toggled.connect(self._toggle_session)
        lay.addWidget(self.sw_session)
        self.lb_sid = _Label("", size=11, color_key="C_TEXT_DIM")
        lay.addWidget(self.lb_sid)
        lay.addStretch(1)
        self.lb_priv = _Label("已具备管理员权限" if is_admin() else "需管理员权限",
                              size=10, color_key="C_HINT")
        self.lb_priv.setToolTip(
            "本程序当前以管理员权限运行，可直接写入 HKLM" if is_admin()
            else "本程序未提权，写入 HKLM 会被拒绝，请以管理员身份重新启动")
        lay.addWidget(self.lb_priv)

        lay = self._row(bl, spacing=8)
        lay.addWidget(_Label("启动目标", size=11))
        self.btn_target = _Btn(self._target_text(), kind="plain", pad_x=10)
        self.btn_target.clicked.connect(self._cycle_target)
        lay.addWidget(self.btn_target)
        self.btn_launch = _Btn("启动到分身", kind="plain", pad_x=10)
        self.btn_launch.clicked.connect(lambda: self._launch_target(combo=False))
        lay.addWidget(self.btn_launch)
        self.btn_tasklaunch = _Btn("计划任务启动", kind="plain", pad_x=10)
        self.btn_tasklaunch.clicked.connect(self._launch_via_task)
        lay.addWidget(self.btn_tasklaunch)
        lay.addStretch(1)
        self.btn_logoff = _Btn("注销分身", kind="danger", pad_x=10)
        self.btn_logoff.clicked.connect(self._logoff)
        lay.addWidget(self.btn_logoff)

        # 定时任务执行权：本体与分身共用同一份 scheduler_config，两边各起引擎
        # 会把同一条任务跑两遍。打开后只由跑在子会话里的分身实例执行，本体
        # 照常改配置/看列表但不触发。开发态默认关（方便本机调试），打包后默认开。
        lay = self._row(bl, spacing=8)
        lay.addWidget(_Label("定时任务仅分身执行", size=11))
        self.sw_sched_owner = _Switch(self._sched_owner_on())
        self.sw_sched_owner.toggled.connect(self._on_sched_owner_changed)
        lay.addWidget(self.sw_sched_owner)
        self.lb_sched_owner = _Label(self._sched_owner_text(), size=10,
                                     color_key="C_HINT")
        lay.addWidget(self.lb_sched_owner)
        lay.addStretch(1)

        self.v.addWidget(self.card_ctrl)

    # ---------------- 构建：登录凭据 ----------------
    def _build_cred(self):
        self.card_cred = _Card("分身登录凭据（免手输密码）")
        bl = self.card_cred.body_layout

        lay = self._row(bl, spacing=8)
        lay.addWidget(_Label("账户", size=11))
        self.ed_cred_user = QLineEdit()
        self.ed_cred_user.setFixedWidth(150)
        self.ed_cred_user.setFixedHeight(26)
        self.ed_cred_user.setPlaceholderText("Windows 账户名")
        self._style_edit(self.ed_cred_user)
        lay.addWidget(self.ed_cred_user)
        lay.addWidget(_Label("密码", size=11))
        self.ed_cred_pwd = QLineEdit()
        self.ed_cred_pwd.setEchoMode(QLineEdit.Password)
        self.ed_cred_pwd.setFixedWidth(180)
        self.ed_cred_pwd.setFixedHeight(26)
        self.ed_cred_pwd.setPlaceholderText("Windows 账户密码（PIN 不可用）")
        self._style_edit(self.ed_cred_pwd)
        lay.addWidget(self.ed_cred_pwd)
        self.btn_cred_save = _Btn("保存凭据", kind="primary", pad_x=10)
        self.btn_cred_save.clicked.connect(self._save_cred)
        lay.addWidget(self.btn_cred_save)
        self.btn_cred_clear = _Btn("清除凭据", kind="plain", pad_x=10)
        self.btn_cred_clear.clicked.connect(self._clear_cred)
        lay.addWidget(self.btn_cred_clear)
        lay.addStretch(1)

        lay = self._row(bl, spacing=8)
        self.sw_autologin = _Switch(bool(self.cfg.get("auto_login", True)))
        self.sw_autologin.toggled.connect(self._on_autologin_changed)
        lay.addWidget(_Label("连接画面时免密登录", size=11))
        lay.addWidget(self.sw_autologin)
        self.lb_cred = _Label("", size=11, color_key="C_TEXT_DIM", wrap=True)
        lay.addWidget(self.lb_cred, 1)

        self.v.addWidget(self.card_cred)

    # ---------------- 构建：画面 ----------------
    def _build_screen(self):
        self.card_screen = _Card("分身画面")
        bl = self.card_screen.body_layout
        lay = self._row(bl, spacing=8)
        self.btn_connect = _Btn("打开画面", kind="primary", pad_x=10)
        self.btn_connect.clicked.connect(self._open_screen)
        lay.addWidget(self.btn_connect)
        self.btn_disconnect = _Btn("断开画面", kind="plain", pad_x=10)
        self.btn_disconnect.clicked.connect(self._close_screen)
        lay.addWidget(self.btn_disconnect)
        # 画面固定开在独立窗口里：主窗口是分层窗口 + 自绘阴影，原生 RDP 控件
        # 嵌进来会和合成层打架（重影、错位、把页面撑变形），所以这里不再提供
        # "内嵌 / 独立"二选一的开关，省得界面上出现两套互相矛盾的说法。

        # 分身桌面分辨率：决定 mstsc 会话的桌面尺寸，影响游戏窗口
        self.btn_res = _Btn(self._res_text(), kind="plain", pad_x=10)
        # 固定宽度：分辨率文本在 1920×1080 / 2560×1440 之间切换时，
        # 按钮若按文本自适应宽度，同行后续控件会跟着左右跳动
        self.btn_res.setFixedWidth(96)
        self.btn_res.setToolTip("分身桌面分辨率，下次连接画面生效")
        self.btn_res.clicked.connect(self._cycle_res)
        lay.addWidget(_Label("分辨率", size=11))
        lay.addWidget(self.btn_res)

        # 观看 / 控制模式：控制模式下键鼠进分身，观看模式只看不给操作
        self.btn_cap = _Btn("开启输入捕获", kind="plain", pad_x=10)
        self.btn_cap.setToolTip("切换观看 / 控制模式：观看模式画面照常刷新，但键鼠不会进分身")
        self.btn_cap.clicked.connect(self._toggle_capture)
        lay.addWidget(self.btn_cap)
        lay.addStretch(1)
        self.lb_screen = _Label("", size=10, color_key="C_HINT")
        lay.addWidget(self.lb_screen)

        # ---- 第 2 行：游戏鼠标（Raw Input 转发）与画面缩放 ----
        lay = self._row(bl, spacing=8)
        self.btn_mouse = _Btn("开启游戏鼠标", kind="plain", pad_x=10)
        self.btn_mouse.setToolTip(
            "BetterGI 同款：把硬件相对位移转发进分身，分身内视角/准心跟手；"
            "按住 Alt 可临时把鼠标交还本机桌面")
        self.btn_mouse.clicked.connect(self._toggle_mouse)
        lay.addWidget(self.btn_mouse)
        self.lb_mouse = _Label("游戏鼠标：未启用", size=10, color_key="C_HINT")
        lay.addWidget(self.lb_mouse)
        lay.addStretch(1)
        lay.addWidget(_Label("画面缩放", size=11))
        self.btn_scale_dn = _Btn("-", kind="plain", pad_x=8, h=26)
        self.btn_scale_dn.setFixedWidth(28)
        self.btn_scale_dn.clicked.connect(lambda: self._step_scale(-0.1))
        lay.addWidget(self.btn_scale_dn)
        self.lb_scale = _Label("{:.0f}%".format(self._scale * 100), size=11)
        lay.addWidget(self.lb_scale)
        self.btn_scale_up = _Btn("+", kind="plain", pad_x=8, h=26)
        self.btn_scale_up.setFixedWidth(28)
        self.btn_scale_up.clicked.connect(lambda: self._step_scale(0.1))
        lay.addWidget(self.btn_scale_up)

        # ---- 第 3 行：独立画面窗口的姿态（置顶 / 小窗 / 还原 / 最大化） ----
        lay = self._row(bl, spacing=8)
        self.btn_show_win = _Btn("画面窗口", kind="plain", pad_x=10)
        self.btn_show_win.setToolTip("把独立画面窗口提到前台（画面不在本页里）")
        self.btn_show_win.clicked.connect(self._show_screen_area)
        lay.addWidget(self.btn_show_win)
        self.btn_top = _Btn("置顶", kind="plain", pad_x=10)
        self.btn_top.clicked.connect(self._toggle_topmost)
        lay.addWidget(self.btn_top)
        self.btn_small = _Btn("小窗", kind="plain", pad_x=10)
        self.btn_small.setToolTip("500×281 置顶小窗，挂机时只占角落")
        self.btn_small.clicked.connect(self._small_window)
        lay.addWidget(self.btn_small)
        self.btn_rest = _Btn("还原", kind="plain", pad_x=10)
        self.btn_rest.clicked.connect(self._restore_window)
        lay.addWidget(self.btn_rest)
        self.btn_max = _Btn("最大化", kind="plain", pad_x=10)
        self.btn_max.clicked.connect(self._max_window)
        lay.addWidget(self.btn_max)
        lay.addStretch(1)
        self.lb_win = _Label("", size=10, color_key="C_HINT")
        lay.addWidget(self.lb_win)

        # ---- 第 4 行：比例锁定 / 适应方式 / 系统组合键 ----
        lay = self._row(bl, spacing=8)
        self.sw_ratio = _Switch(self._win_16_9)
        self.sw_ratio.toggled.connect(self._on_ratio_changed)
        lay.addWidget(_Label("保持 16:9", size=11))
        lay.addWidget(self.sw_ratio)
        self.sw_fit = _Switch(bool(self.cfg.get("fit_mode", True)))
        self.sw_fit.toggled.connect(self._on_fit_changed)
        lay.addWidget(_Label("自适应缩放", size=11))
        lay.addWidget(self.sw_fit)
        lay.addStretch(1)
        for text, slot, tip in (
            ("发送 Win+D", self._send_win_d, "把 Win+D 送进分身（需先切浮窗）"),
            ("Win+Tab", self._send_win_tab, "把 Win+Tab 送进分身（需先切浮窗）"),
            ("Ctrl+Alt+End", self._send_cad, "等效分身内的 Ctrl+Alt+Del"),
        ):
            b = _Btn(text, kind="plain", pad_x=10)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            lay.addWidget(b)

        # ---- 第 5 行：分身内以管理员身份启动任意程序 ----
        lay = self._row(bl, spacing=8)
        self.btn_launch_exe = _Btn("分身内启动程序…", kind="plain", pad_x=10)
        self.btn_launch_exe.setToolTip(
            "选一个 exe，用计划任务（交互令牌 + 最高权限）启动到分身会话，"
            "解决分身内不能直接提权的问题")
        self.btn_launch_exe.clicked.connect(self._pick_launch_exe)
        lay.addWidget(self.btn_launch_exe)
        self._exe_path = str(self.cfg.get("launch_exe") or "")
        _exe_name = os.path.basename(self._exe_path) if self._exe_path else ""
        self.lb_exe = _Label(_exe_name or "未选择程序", size=10, color_key="C_HINT")
        self.lb_exe.setToolTip(self._exe_path or "")
        lay.addWidget(self.lb_exe)
        lay.addStretch(1)
        self.sw_hide = _Switch(bool(self.cfg.get("keep_session", True)))
        self.sw_hide.setToolTip("开：点「断开画面」只收窗口，分身会话与游戏继续跑；"
                               "关：断开画面的同时注销分身会话")
        self.sw_hide.toggled.connect(self._on_keep_session_changed)
        lay.addWidget(_Label("断开时只隐藏不关会话", size=10, color_key="C_HINT"))
        lay.addWidget(self.sw_hide)

        # ---- 第 6 行：打开画面后自动在分身里启动本程序 ----
        lay = self._row(bl, spacing=8)
        self.sw_autostart = _Switch(bool(self.cfg.get("child_auto_launch", True)))
        self.sw_autostart.setToolTip(
            "开：画面连上并登录后，自动在分身会话里再起一个本程序（分身里也有完整界面），"
            "省得每次手动进分身里点图标；关：不自动启动")
        self.sw_autostart.toggled.connect(self._on_child_autostart_changed)
        lay.addWidget(_Label("打开画面自动在分身启动本程序", size=10, color_key="C_HINT"))
        lay.addWidget(self.sw_autostart)
        lay.addStretch(1)

        # ---- 第 7 行：分身里不跟着跑一堆开机自启动 ----
        lay = self._row(bl, spacing=8)
        self.sw_prune = _Switch(bool(self.cfg.get("child_prune_autostart", True)))
        self.sw_prune.setToolTip(
            "开：分身登录后自动关掉本机开机自启动的那批程序（聊天、音乐、启动器等），"
            "分身里只留本程序；关：不动，跟主机一样该起什么起什么")
        self.sw_prune.toggled.connect(self._on_prune_autostart_changed)
        lay.addWidget(_Label("分身里不跑其它开机自启动", size=10, color_key="C_HINT"))
        lay.addWidget(self.sw_prune)
        lay.addStretch(1)

        # 画面宿主不进页面布局：它只挂在独立画面窗口里（见 _screen_window）。
        # 之前 addWidget(self.host, 1) 会把一块 16:9 的画面塞进卡片，
        # 页面被撑高、其它卡片被挤走，看着就是"UI 乱七八糟"。
        self.host = _ScreenHost(self)
        self.host.hide()
        self._screen_win = None
        self._win_topmost = False    # 画面窗口是否已置顶
        self._win_small = False      # 画面窗口是否处于小窗模式（控制中心菜单据此显示还原）
        self.v.addWidget(self.card_screen)

    # ---------------- 构建：使用前提 ----------------
    def _build_notes(self):
        self.card_notes = _Card("使用前提与限制")
        bl = self.card_notes.body_layout
        for text in _NOTES:
            text = text.replace("{admin_state}", admin_state_text())
            lb = _Label("· " + text, size=11, color_key="C_TEXT_DIM", wrap=True)
            bl.addWidget(lb)
        self.v.addWidget(self.card_notes)

    # ---------------- 构建：失败判定与重试 ----------------
    def _build_watch(self):
        self.card_watch = _Card("失败判定与重试")
        bl = self.card_watch.body_layout

        lay = self._row(bl, spacing=8)
        lay.addWidget(_Label("监控 BetterGI 日志", size=11))
        self.sw_watch = _Switch(bool(self.cfg.get("watch_on")))
        self.sw_watch.toggled.connect(self._toggle_watch)
        lay.addWidget(self.sw_watch)
        self.lb_logpath = _Label("", size=10, color_key="C_HINT")
        self.lb_logpath.setWordWrap(False)
        lay.addWidget(self.lb_logpath, 1)

        lay = self._row(bl, spacing=8)
        lay.addWidget(_Label("最多重试", size=11))
        self.lb_retry_max = _Label(str(int(self.cfg.get("retry_max", 2))), size=11)
        self.lb_retry_max.setFixedWidth(22)
        self.lb_retry_max.setAlignment(Qt.AlignCenter)
        b1 = _Btn("-", kind="plain", pad_x=8, h=22)
        b1.setFixedWidth(28)
        b1.clicked.connect(lambda: self._step_cfg("retry_max", -1, 0, 5))
        b2 = _Btn("+", kind="plain", pad_x=8, h=22)
        b2.setFixedWidth(28)
        b2.clicked.connect(lambda: self._step_cfg("retry_max", 1, 0, 5))
        lay.addWidget(b1)
        lay.addWidget(self.lb_retry_max)
        lay.addWidget(b2)
        lay.addSpacing(10)
        lay.addWidget(_Label("重试间隔", size=11))
        self.lb_delay = _Label("{}s".format(int(self.cfg.get("retry_delay", 20))), size=11)
        self.lb_delay.setFixedWidth(34)
        self.lb_delay.setAlignment(Qt.AlignCenter)
        b3 = _Btn("-", kind="plain", pad_x=8, h=22)
        b3.setFixedWidth(28)
        b3.clicked.connect(lambda: self._step_cfg("retry_delay", -10, 5, 120))
        b4 = _Btn("+", kind="plain", pad_x=8, h=22)
        b4.setFixedWidth(28)
        b4.clicked.connect(lambda: self._step_cfg("retry_delay", 10, 5, 120))
        lay.addWidget(b3)
        lay.addWidget(self.lb_delay)
        lay.addWidget(b4)
        lay.addStretch(1)
        self.lb_retry_used = _Label("", size=10, color_key="C_HINT")
        lay.addWidget(self.lb_retry_used)

        lay = self._row(bl, spacing=8)
        self.sw_auto = _Switch(bool(self.cfg.get("auto_restart")))
        self.sw_auto.toggled.connect(lambda v: self._set_cfg("auto_restart", bool(v)))
        # 顺序统一：文字在前、开关在后（原先三个开关都在文字左侧，与页内其他行相反）
        lay.addWidget(_Label("失败自动重启 BetterGI", size=11))
        lay.addWidget(self.sw_auto)
        lay.addSpacing(10)
        self.sw_safe = _Switch(bool(self.cfg.get("safe_only")))
        self.sw_safe.toggled.connect(lambda v: self._set_cfg("safe_only", bool(v)))
        lay.addWidget(_Label("只重试安全环节", size=11))
        lay.addWidget(self.sw_safe)
        lay.addSpacing(10)
        self.sw_notify = _Switch(bool(self.cfg.get("notify_on")))
        self.sw_notify.toggled.connect(lambda v: self._set_cfg("notify_on", bool(v)))
        lay.addWidget(_Label("失败推送通知", size=11))
        lay.addWidget(self.sw_notify)
        lay.addStretch(1)

        self.v.addWidget(self.card_watch)

    # ---------------- 构建：运行记录 ----------------
    def _build_records(self):
        self.card_rec = _Card("运行记录")
        bl = self.card_rec.body_layout
        lay = self._row(bl, spacing=8)
        self.btn_export = _Btn("导出记录", kind="plain", pad_x=10)
        self.btn_export.clicked.connect(self._export_records)
        lay.addWidget(self.btn_export)
        self.btn_clear = _Btn("清空", kind="plain", pad_x=10)
        self.btn_clear.clicked.connect(self._clear_records)
        lay.addWidget(self.btn_clear)
        lay.addStretch(1)
        self.lb_rec_sum = _Label("", size=10, color_key="C_HINT")
        lay.addWidget(self.lb_rec_sum)

        self.tx_rec = QPlainTextEdit()
        self.tx_rec.setReadOnly(True)
        self.tx_rec.setFixedHeight(120)
        self.tx_rec.setFrameShape(QFrame.NoFrame)
        self._style_edit(self.tx_rec)
        bl.addWidget(self.tx_rec)
        self.v.addWidget(self.card_rec)

    # ---------------- 构建：实时命中 ----------------
    def _build_log(self):
        self.card_log = _Card("实时判定输出")
        bl = self.card_log.body_layout
        self.tx_log = QPlainTextEdit()
        self.tx_log.setReadOnly(True)
        self.tx_log.setFixedHeight(110)
        self.tx_log.setFrameShape(QFrame.NoFrame)
        self._style_edit(self.tx_log)
        bl.addWidget(self.tx_log)
        self.v.addWidget(self.card_log)

    @staticmethod
    def _style_edit(w: QPlainTextEdit):
        """只改 QPalette，不用 QSS。"""
        t = _tk()
        p = w.palette()
        p.setColor(QPalette.Base, QColor(t["C_INPUT"]))
        p.setColor(QPalette.Text, QColor(t["C_TEXT"]))
        p.setColor(QPalette.Window, QColor(t["C_INPUT"]))
        p.setColor(QPalette.WindowText, QColor(t["C_TEXT"]))
        p.setColor(QPalette.Highlight, QColor(t["C_EDIT"]))
        p.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        w.setPalette(p)
        # QPlainTextEdit/QTextEdit 由 viewport 实际绘制背景与文字：viewport 有
        # 独立调色板，不随 w.setPalette 同步（浅色态会残留构建期深色 #646464，
        # 造成白字深底），必须显式设置。— 修复运行记录/实时判定输出不随主题
        vp = getattr(w, "viewport", None)
        if callable(vp):
            vp = vp()
        if vp is not None:
            vp.setPalette(p)
            vp.setAutoFillBackground(True)
            vp.update()
        f = w.font()
        f.setPixelSize(11)
        w.setFont(f)
        w.setAutoFillBackground(True)
        w.update()

    # ---------------- 主题 ----------------
    def _apply_bg_palette(self):
        """页面 / 滚动区 / viewport / 内容区 统一铺主题底色（重影修复配套）。"""
        t = _tk()
        bg = QColor(t["C_MAIN"])
        for w in (self, self.scroll, self.scroll.viewport(), self.content):
            p = w.palette()
            p.setColor(QPalette.Window, bg)
            p.setColor(QPalette.Base, bg)
            w.setPalette(p)
        host = getattr(self, "host", None)
        if host is not None:
            try:
                host._apply_host_bg()
            except Exception:
                pass

    def refresh_theme(self):
        """主程序切主题时回调：本页 palette / 自绘控件 / 独立窗口一起换色。

        本页遵守「零 QSS」约定（自绘 + palette），但独立顶层窗口——画面窗口
        的功能栏、未连接占位面板——构建时确实烘焙过 QSS，且不在主窗口
        findChildren 的扫描范围内，必须在这里单独重铺。
        """
        _TK_CACHE["dark"] = None
        _TK_CACHE["tokens"] = None
        t = _tk()
        for lb in self.findChildren(_Label):
            lb._apply()
        for name in ("tx_rec", "tx_log", "ed_cred_user", "ed_cred_pwd"):
            w = getattr(self, name, None)
            if w is not None:
                try:
                    self._style_edit(w)
                except Exception:
                    traceback.print_exc()
        bg = QColor(t["C_MAIN"])
        p = self.palette()
        p.setColor(QPalette.Window, bg)
        self.setPalette(p)
        self._apply_bg_palette()
        # 画面窗口 / 占位面板：独立的顶层窗口，单独按新色板重铺
        win = getattr(self, "_screen_win", None)
        if win is not None:
            fn = getattr(win, "apply_theme", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    traceback.print_exc()
        else:
            try:
                self._apply_ph_theme()
            except Exception:
                traceback.print_exc()
        for w in self.findChildren(QWidget):
            w.update()
        self._sync_state_labels()
        # 本模块的其它顶层窗口（画面窗口二次确认框等）同样按新 token 重绘
        try:
            for w in QApplication.topLevelWidgets():
                if w is self or type(w).__module__ != __name__:
                    continue
                fn = getattr(w, "apply_theme", None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        traceback.print_exc()
                else:
                    w.update()
        except Exception:
            traceback.print_exc()

    def _sync_state_labels(self):
        cfg = self.cfg
        # 状态文案写死成一眼能看懂的结论：用户最怕的是"不知道分身是否已经启用"。
        _cs = wts_child_session_id()
        self.lb_sid.setText("当前会话 {} / 分身{}".format(
            current_session_id(),
            "运行中（子会话 {}）".format(_cs) if _cs else "未运行"))
        self.lb_retry_used.setText("本轮已重试 {}/{}".format(
            self._retry_used, int(cfg.get("retry_max", 2))))

    # ---------------- 配置小工具 ----------------
    def _set_cfg(self, key, value, save=True):
        self.cfg[key] = value
        if save:
            save_cfg(self.cfg)

    def _on_keep_session_changed(self, on):
        """「断开时只隐藏不关会话」落盘，关掉后点断开画面会顺带注销分身。"""
        self._set_cfg("keep_session", bool(on))


    def _on_child_autostart_changed(self, on):
        self._set_cfg("child_auto_launch", bool(on))
        append_record({"type": "setting", "key": "child_auto_launch",
                       "on": bool(on)})
        self._toast("打开画面时{}自动在分身里启动本程序".format(
            "会" if on else "不会再"), "info")

    def _on_prune_autostart_changed(self, on):
        """「分身里不跑其它开机自启动」落盘；开着且当前就在分身里，立刻清一次。"""
        self._set_cfg("child_prune_autostart", bool(on))
        append_record({"type": "setting", "key": "child_prune_autostart", "on": bool(on)})
        self._toast("分身里{}跟着跑其它开机自启动程序".format("不会再" if on else "会"), "info")
        if on:
            self.maybe_prune_child_autostart()

    def maybe_prune_child_autostart(self):
        """本程序跑在分身里时，把随登录自启动的其它程序关掉。
        只在自己不在主会话时生效，主桌面一次都不动。
        """
        try:
            if not bool(self.cfg.get("child_prune_autostart", True)):
                return
            sid = int(session_id_of_pid(os.getpid()) or 0)
            con = int(console_session_id() or 0)
        except Exception:
            return
        if sid <= 0 or sid == con:
            return          # 主会话（或判断不出）不动手
        self._prune_sid = sid
        self._prune_seq = 7
        QTimer.singleShot(2500, self._prune_autostart_tick)

    def _prune_autostart_tick(self):
        """自启动程序是陆续起来的，隔 3 秒扫一遍，扫 7 轮约 20 秒。"""
        sid = int(getattr(self, "_prune_sid", 0) or 0)
        if sid <= 0:
            return
        try:
            killed = prune_autostart_in_session(sid)
        except Exception:
            killed = []
        if killed:
            names = [n for n, _p in killed]
            append_record({"type": "autostart", "action": "prune", "sid": sid,
                           "procs": names[:30]})
            try:
                self._append_log("[分身] 关掉随登录自启动的 {} 个程序：{}".format(
                    len(names), "、".join(names[:12])))
            except Exception:
                pass
        self._prune_seq = int(getattr(self, "_prune_seq", 0) or 0) - 1
        if self._prune_seq > 0:
            QTimer.singleShot(3000, self._prune_autostart_tick)

    def _auto_launch_child(self):
        """画面连上后，自动在分身会话里起一个「分身版」本程序（对齐 BetterGI）。

        直接 subprocess 起的进程只会落在本进程所在的会话（主会话），要进分身
        只有一条路：注册一次性计划任务，再用 IRegisteredTask.RunEx(null,
        TASK_RUN_USE_SESSION_ID, childSessionId, null) 把进程投进指定会话。
        投递时带上 --instance childSession，子会话里那个实例就是分身版；
        源码态则投递 pythonw.exe + main.py 绝对路径，同样带这个参数。
        复用页面上「启动到分身」的那套投递逻辑，不再另写一份。
        """
        try:
            if in_child_instance():
                return          # 分身版里不再投递，杜绝分身嵌套
            if not bool(self.cfg.get("child_auto_launch", True)):
                return
            name, exe, args = self_child_launch()
            if not exe or not os.path.isfile(exe):
                self._append_log("[分身] 自动启动本程序失败：找不到可执行文件 {}".format(exe or ""))
                return
            self._auto_name, self._auto_exe, self._auto_args = name, exe, args
            # BetterGI 的分身登录初始化最长按 60 秒计，这里 1.5 秒 × 40 次
            self._auto_wait = 40
            QTimer.singleShot(1500, lambda: self._auto_launch_poll(exe))
        except Exception:
            pass

    def _auto_launch_poll(self, exe):
        """等子会话真正就绪再投递，别在登录过程中抢跑。"""
        try:
            sid = int(wts_child_session_id() or 0)
        except Exception:
            sid = 0
        if sid:
            self._auto_launch_push(exe, sid)
            return
        self._auto_wait = int(getattr(self, "_auto_wait", 0) or 0) - 1
        if self._auto_wait > 0:
            QTimer.singleShot(1500, lambda: self._auto_launch_poll(exe))

    def _auto_launch_push(self, exe, sid):
        name = getattr(self, "_auto_name", "") or os.path.basename(exe)
        args = getattr(self, "_auto_args", "") or ""
        base = os.path.basename(exe).lower()
        # 分身里已经跑着一个就别再开第二个
        try:
            have = {str(n).lower() for n, _p in list_session_processes(sid)}
        except Exception:
            have = set()
        running = base in have
        if running and not getattr(sys, "frozen", False):
            # 源码态的进程名是 pythonw.exe，与别的解释器同名，只能按 main.py 命令行确认
            running = bool(_child_main_py_pids(sid))
        if running:
            append_record({"type": "launch", "action": "auto_child",
                           "sid": sid, "ok": True, "msg": "already running"})
            self._append_log("[分身] 分身版已在运行（会话 {}），跳过自动启动".format(sid))
            return
        self._toast("正在分身里启动 {}…".format(name), "info")
        append_record({"type": "launch", "action": "auto_child", "sid": sid})
        try:
            threading.Thread(target=self._task_launch_worker,
                             args=([(name, exe, args)], sid), daemon=True).start()
        except Exception as e:
            self._append_log("[分身] 自动启动本程序失败：{}".format(e))

    def _step_cfg(self, key, delta, lo, hi):
        v = int(self.cfg.get(key, 0)) + delta
        v = max(lo, min(hi, v))
        self.cfg[key] = v
        save_cfg(self.cfg)
        if key == "retry_max":
            self.lb_retry_max.setText(str(v))
        else:
            self.lb_delay.setText("{}s".format(v))
        self._sync_state_labels()

    def _target_text(self):
        return {"bettergi": "启动 BetterGI", "game": "启动原神",
                "both": "启动原神+BetterGI"}.get(self.cfg.get("launch_target"), "启动 BetterGI")

    def _cycle_target(self):
        order = ["bettergi", "game", "both"]
        cur = self.cfg.get("launch_target", "bettergi")
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        self._set_cfg("launch_target", nxt)
        self.btn_target.setText(self._target_text())

    def _toast(self, text, level="info"):
        self.lb_tip.setText(text)
        self.lb_tip.set_color_key("C_DEL" if level == "err" else
                                  ("C_ADD" if level == "ok" else "C_TEXT_DIM"))
        self.lb_tip.show()
        QTimer.singleShot(9000, self.lb_tip.hide)
        # 画面在独立窗口里：页面这条提示用户看不见，必须同步到画面窗口功能栏
        win = getattr(self, "_screen_win", None)
        if win is not None:
            try:
                win.flash(text, level)
            except Exception:
                pass

    # ---------------- 宿主注入 ----------------
    def set_notifier(self, fn):
        """主程序注入托盘通知通道：fn(text) -> bool。"""
        self._notifier = fn

    # ---------------- 定时任务执行权 ----------------
    def _sched_owner_on(self) -> bool:
        """「定时任务仅分身执行」开关状态。

        未落盘过该键时按运行形态给默认值：打包成 exe 视为正式发布，默认
        只让分身执行；源码直接跑视为开发态，两边都能跑，省得调试还要先
        开分身。用户手动改过一次之后就以配置为准。
        """
        sw = getattr(self, "sw_sched_owner", None)
        if sw is not None:
            return bool(sw.isChecked())
        default = bool(getattr(sys, "frozen", False))
        try:
            return bool(self.cfg.get("sched_virtual_only", default))
        except Exception:
            return default

    def _sched_owner_text(self, on=None) -> str:
        """按开关状态 + 本进程所在会话，说明本进程到底跑不跑定时任务。"""
        if on is None:
            on = self._sched_owner_on()
        if not on:
            return "本体与分身都会执行（调试用）"
        cur, con = current_session_id(), console_session_id()
        if cur < 0 or con < 0:
            return "会话判据不可用，按本体处理"
        return ("本进程是分身 → 由它执行" if cur != con
                else "本进程是本体 → 分身实例在跑时让位")

    def _on_sched_owner_changed(self, v):
        """开关切换：落盘，刷新旁注，并通知宿主即时生效（不必重启）。"""
        self._set_cfg("sched_virtual_only", bool(v))
        lb = getattr(self, "lb_sched_owner", None)
        if lb is not None:
            lb.setText(self._sched_owner_text(bool(v)))
        hook = getattr(self, "on_sched_owner_change", None)
        if callable(hook):
            try:
                hook(bool(v))
            except Exception:
                pass

    def _sync_wrap_heights(self):
        """按当前宽度给换行标签锁定最小高度。

        滚动区空间不足时，QVBoxLayout 会把换行 QLabel 压到一行高（15~16px），
        多行说明文字整段被裁掉。这里用 heightForWidth 得到的完整高度做下限，
        溢出交给竖滚动条。宽度变化超过 2px 才重算，避免与滚动条出现/消失
        互相触发导致反复重排。
        """
        try:
            w = self.content.width()
        except Exception:
            return
        if w <= 0 or abs(w - getattr(self, "_wrap_w", -1)) < 2:
            return
        self._wrap_w = w
        for lb in self.content.findChildren(_Label):
            if not lb.wordWrap():
                continue
            lw = lb.width() if lb.width() > 60 else w
            h = lb.heightForWidth(lw)
            if h > 0 and lb.minimumHeight() != h:
                lb.setMinimumHeight(h)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._sync_wrap_heights()
        # 画面高度按 16:9 跟着窗口宽度走，否则拉伸窗口后画面比例就歪了
        self._apply_host_height()

    def showEvent(self, e):
        """每次切到本页刷新主题并重探一次环境，避免主题切换后仍用旧色板。"""
        super().showEvent(e)
        try:
            self.refresh_theme()
        except Exception:
            pass
        # 首次显示时按最终宽度回填换行标签高度：构建期的 resizeEvent 早于
        # 内容成型，宽度可能还是默认值；这里清缓存后重算一次，再延时补一帧
        # 兜住竖滚动条出现造成的宽度变化。
        self._wrap_w = -1
        QTimer.singleShot(0, self._sync_wrap_heights)
        QTimer.singleShot(120, self._sync_wrap_heights)
        # hideEvent 里停过高频轮询，切回来要恢复（未接管时 _tick_mouse 直接返回）
        try:
            if not self.mouse_timer.isActive():
                self.mouse_timer.start()
        except Exception:
            pass
        if not getattr(self, "_probed_once", False):
            self._probed_once = True
            # 环境自检放到首次绘制之后，避免切页瞬间被 subprocess 探测拖住
            QTimer.singleShot(350, self._do_probe)

    def _release_input_control(self) -> list:
        """把本页夺走的输入控制权还回本机桌面。

        ClipCursor 是全局光标状态：游戏鼠标接管中直接切页/关窗，光标会被
        一直钉在画面矩形里，用户只会觉得「鼠标坏了」。这里做兜底释放。
        """
        released = []
        if getattr(self, "_mouse_armed", False):
            try:
                self.mouse.disarm()
            except Exception:
                pass
            self._mouse_armed = False
            released.append("游戏鼠标")
        try:
            # 只在确实占用过光标时才解除裁剪，避免无谓地动全局光标状态
            if getattr(self.mouse, "active", False) or getattr(self.mouse, "armed", False):
                self.mouse.release_clip()
            self.mouse.active = False
        except Exception:
            pass
        if getattr(self, "_cap_on", False) or screen_input_state(self._screen_hwnd()):
            try:
                set_input_capture(False, self._screen_hwnd())
            except Exception:
                pass
            self._cap_on = False
            released.append("输入捕获")
        try:
            self.btn_mouse.setText("开启游戏鼠标")
            self.lb_mouse.setText("游戏鼠标：未启用")
            self.btn_cap.setText("开启输入捕获")
        except Exception:
            pass
        if released:
            try:
                append_record({"type": "mouse", "action": "auto_release",
                               "why": ",".join(released)})
            except Exception:
                pass
        return released

    def hideEvent(self, e):
        """切走本页：一边释放光标裁剪与输入接管，一边停掉高频轮询。"""
        super().hideEvent(e)
        self._release_input_control()
        try:
            self.mouse_timer.stop()
        except Exception:
            pass

    def closeEvent(self, e):
        self._release_input_control()
        # 程序真要退出时把独立画面窗口一起带走，否则它会挂着不放；
        # 顺带把分身会话注销掉，不在系统里留后台会话。
        win = getattr(self, "_screen_win", None)
        if win is not None:
            try:
                win._force_close = True
                win.close()
            except Exception:
                pass
        else:
            try:
                self._logoff_on_close()
            except Exception:
                pass
        for _name in ("timer", "mouse_timer"):
            try:
                getattr(self, _name).stop()
            except Exception:
                pass
        super().closeEvent(e)

    # ---------------- 环境检测 ----------------
    def _do_probe(self):
        """「重新检测」入口：先给出可见反馈，再把实际探测推到事件循环下一拍。

        原先直接同步执行，探测结果与上次完全一致时界面文本一字不变，
        用户侧表现为“点了没反应”；此处补上进行中状态与完成时间戳。
        """
        if getattr(self, "_probing", False):
            return
        self._probing = True
        try:
            self.btn_probe.setEnabled(False)
            self.lb_env_sum.setText("正在检测环境…")
        except Exception:
            pass
        QTimer.singleShot(0, self._do_probe_run)

    def _do_probe_run(self):
        try:
            self._probe_apply()
        finally:
            self._probing = False
            try:
                self.btn_probe.setEnabled(True)
            except Exception:
                pass

    def _probe_apply(self):
        self._probe = probe_all()
        blocks_ok = True
        for r in self._probe:
            row = self._env_rows.get(r["key"])
            if not row:
                continue
            row["dot"].set_status(r["status"])
            txt = r.get("value", "")
            det = r.get("detail", "")
            row["val"].setText(txt + ("　|　" + det if det else ""))
            row["val"].set_color_key({
                "ok": "C_TEXT_DIM", "warn": "C_TEXT", "fail": "C_DEL",
            }.get(r["status"], "C_TEXT_DIM"))
            need_fix = r["status"] == "fail" and r.get("fix")
            row["fix"].setVisible(bool(need_fix))
            row["fix"].setText(r.get("fix", "修复"))
            if r["status"] == "fail" and r.get("block"):
                blocks_ok = False
            if r["status"] == "fail" and not r.get("fix"):
                row["fix"].setVisible(False)

        fails = [r["name"] for r in self._probe if r["status"] == "fail"]
        warns = [r["name"] for r in self._probe if r["status"] == "warn"]
        self._env_blocked = not blocks_ok
        if not blocks_ok:
            self.lb_state.setText("状态：不满足启用条件（{} 项未通过）".format(len(fails)))
            self.lb_state.set_color_key("C_DEL")
            self.lb_env_sum.setText("未通过：{}　→　请先处理后再启用分身".format("、".join(fails)))
            self.btn_connect.setEnabled(False)
            self.btn_launch.setEnabled(False)
        elif warns:
            self.lb_state.setText("状态：可用（{} 项建议处理）".format(len(warns)))
            self.lb_state.set_color_key("C_TEXT")
            self.lb_env_sum.setText("建议处理：{}".format("、".join(warns)))
            self.btn_connect.setEnabled(True)
            self.btn_launch.setEnabled(True)
        else:
            self.lb_state.setText("状态：全部通过")
            self.lb_state.set_color_key("C_ADD")
            self.lb_env_sum.setText("6 项检测全部通过，可以启用桌面分身。")
            self.btn_connect.setEnabled(True)
            self.btn_launch.setEnabled(True)
        port = self._rdp_port()
        self._set_cfg("rdp_port", port, save=False)
        self._sync_state_labels()
        logd = find_log_dir(self.cfg.get("log_path", ""))
        self.lb_logpath.setText(logd or "未找到 BetterGI 日志目录（请先在启动游戏页配置 BetterGI 路径）")
        self._load_records()
        # 追加完成时间：探测结果与上次完全相同也能看出“确实重新检测过”
        try:
            self.lb_env_sum.setText("{}　·　检测于 {}".format(
                self.lb_env_sum.text(), time.strftime("%H:%M:%S")))
            self._wrap_w = -1  # 文本变长，强制重算换行高度，避免末行被裁
            self._sync_wrap_heights()
        except Exception:
            pass
        self._refresh_hero()

    def _refresh_hero(self):
        """主区一句话状态：有了它，小白不用看下面的自检表也知道还差什么。"""
        try:
            live = bool(getattr(self.host, "hwnd", 0))
            if live:
                # 画面是嵌在本页「更多设置」里的：说"切到窗口"会让人去找一个
                # 根本不存在的窗口，按点击后发生的事照实写
                want = "画面已连接，点按钮会把画面窗口提到前台。"
            else:
                bad = [r for r in (self._probe or [])
                       if r.get("status") == "fail"
                       and r.get("key") in ("rdp", "termservice", "hello", "child")]
                if bad:
                    names = "、".join(r.get("name", "") or r.get("key", "") for r in bad)
                    want = "还差：{}。点上面的按钮会自动修好。".format(names)
                else:
                    want = ""
            if want != self.lb_hero_hint.text():
                self.lb_hero_hint.setText(want)
            if bool(want) != self.lb_hero_hint.isVisibleTo(self):
                self.lb_hero_hint.setVisible(bool(want))
            btn_txt = "回到画面" if live else "打开分身画面"
            if btn_txt != self.btn_hero.text():
                self.btn_hero.setText(btn_txt)
        except Exception:
            pass

    def _rdp_port(self) -> int:
        for r in self._probe:
            if r["key"] == "port":
                m = re.search(r"端口\s*(\d+)", r.get("value", ""))
                if m:
                    return int(m.group(1))
        return DEFAULT_RDP_PORT

    # ---------------- 修复动作 ----------------
    def _enable_rdp(self):
        if not is_admin():
            self._toast(admin_fail_text("开启远程桌面"), "err")
            return
        ok, err = reg_set_dword(_TS_REG, "fDenyTSConnections", 0)
        append_record({"type": "fix", "action": "enable_rdp", "ok": ok, "err": err})
        if ok:
            self._toast("已开启远程桌面（fDenyTSConnections=0），立即重新检测", "ok")
            QTimer.singleShot(300, self._do_probe)
        else:
            self._toast("开启远程桌面失败：{}".format(err), "err")

    def _fix_password_login(self):
        """把"仅允许 Windows Hello 登录"改回允许账户密码登录。

        与 BetterGI ChildSessionEnvironmentFixer 的 hello-only 修复同一件事：
        不放开这一项，远程登录一律返回密码错误，用户只会以为是密码填错了。
        """
        if not is_admin():
            self._toast(admin_fail_text("允许密码登录"), "err")
            return
        path = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device"
        ok, err = (False, "winreg 不可用")
        if winreg is not None:
            ok, err = reg_set_dword(path, "DevicePasswordLessBuildVersion", 0)
            if not ok:
                try:
                    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0,
                                            winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY) as k:
                        winreg.SetValueEx(k, "DevicePasswordLessBuildVersion", 0,
                                          winreg.REG_DWORD, 0)
                    ok, err = True, ""
                except Exception as e:
                    ok, err = False, str(e)
        append_record({"type": "fix", "action": "allow_password_login",
                       "ok": ok, "err": err})
        if ok:
            self._toast("已允许账户密码登录（DevicePasswordLessBuildVersion=0），立即重新检测", "ok")
            QTimer.singleShot(300, self._do_probe)
        else:
            self._toast("放开密码登录失败：{}".format(err), "err")

    def _start_termservice(self):
        """启动 Remote Desktop Services（TermService）。

        对照 BetterGI 的 FixTermServiceStopped + FixTermServiceDisabled：
        服务启动类型被「禁用」时 net start 必然失败，所以先把启动类型改回手动
        再拉起来；另外 net start 对"已在运行"的服务返回 2，不能当失败上报，
        否则用户会看到明明服务正常却一直提示启动失败。
        """
        if not is_admin():
            self._toast(admin_fail_text("启动远程桌面服务"), "err")
            return
        cfg_ok, cfg_err = True, ""
        try:
            r0 = subprocess.run(["sc", "config", "TermService", "start=", "demand"],
                                capture_output=True, text=True, encoding="utf-8", errors="ignore",
                                timeout=20, creationflags=0x08000000)
            if r0.returncode != 0:
                cfg_ok, cfg_err = False, (r0.stdout or r0.stderr or "").strip()
        except Exception as e:
            cfg_ok, cfg_err = False, str(e)
        ok, err = False, ""
        try:
            r = subprocess.run(["net", "start", "TermService"], capture_output=True,
                               text=True, encoding="utf-8", errors="ignore", timeout=25,
                               creationflags=0x08000000)
            text = ((r.stdout or "") + (r.stderr or "")).strip()
            low = text.lower()
            ok = (r.returncode == 0 or "已经启动" in text
                  or "already been started" in low or "服务正在启动" in text)
            err = "" if ok else text
        except Exception as e:
            ok, err = False, str(e)
        append_record({"type": "fix", "action": "start_termservice", "ok": ok,
                       "err": err, "starttype_ok": cfg_ok, "starttype_err": cfg_err})
        if ok:
            self._toast("已启动 TermService" if cfg_ok
                        else "TermService 已运行，但启动类型改手动失败：{}".format(cfg_err),
                        "ok" if cfg_ok else "warn")
        else:
            self._toast("启动失败：{}".format(err or cfg_err or "未知原因"), "err")
        QTimer.singleShot(600, self._do_probe)

    # ---------------- 内联二次确认 ----------------
    def _ask_inline(self, text, action, level="warn"):
        """中风险动作：页内二次确认，不弹系统框。"""
        self._pending = action
        # 每次确认带自增令牌：连续触发两次确认时，第一次的 10 秒超时
        # 不能把第二次刚显示出来的待确认动作清掉（否则点「确认执行」没反应）。
        self._pending_token = getattr(self, "_pending_token", 0) + 1
        token = self._pending_token
        self.btn_confirm.setText("确认执行")
        self.btn_confirm.set_kind("primary")
        self.btn_confirm.show()
        self._toast("{}　→　点「确认执行」继续（10 秒内有效）".format(text), level)
        QTimer.singleShot(10000, lambda: self._clear_pending(token))

    def _clear_pending(self, token=None):
        if token is not None and token != getattr(self, "_pending_token", 0):
            return
        self._pending = None
        try:
            self.btn_confirm.hide()
        except Exception:
            pass

    def _do_confirm(self):
        fn = getattr(self, "_pending", None)
        self._clear_pending()
        if callable(fn):
            fn()

    # ---------------- 子会话开关 ----------------
    def _toggle_session(self, on, from_fix=False):
        on = bool(on)
        if on:
            self._ask_inline(
                "启用桌面分身会写入 HKLM\\{} 的 fEnableChildSessions=1（{}，可随时关闭）"
                .format(_TS_REG, "当前已是管理员" if is_admin()
                        else "需管理员权限"),
                lambda: self._apply_session(True))
        else:
            sid = wts_child_session_id()
            self._ask_inline(
                "关闭桌面分身会注销子会话{}，分身里未保存的工作会丢失".format(
                    "（会话 {}）".format(sid) if sid else ""),
                lambda: self._apply_session(False))

    def _apply_session(self, on: bool):
        if not is_admin():
            self._toast(admin_fail_text("修改子会话"), "err")
            self._revert_switch(self.sw_session, not on)
            return
        ok, err = wts_enable_child_sessions(on)
        append_record({"type": "session", "enable": bool(on), "ok": ok, "err": err})
        if ok:
            self.cfg["session_on"] = bool(on)
            save_cfg(self.cfg)
            if not on:
                sid = wts_child_session_id()
                if sid:
                    wts_logoff_session(sid)
            self.sw_session.blockSignals(True)
            self.sw_session.setChecked(bool(on))
            self.sw_session.blockSignals(False)
            self._toast("桌面分身已{}".format("启用" if on else "关闭"),
                        "ok")
            QTimer.singleShot(800, self._do_probe)
        else:
            self._toast("操作失败：{}".format(err), "err")
            self._revert_switch(self.sw_session, not on)

    @staticmethod
    def _revert_switch(sw, value):
        sw.blockSignals(True)
        sw.setChecked(bool(value))
        sw.blockSignals(False)
        sw.update()

    def _logoff(self):
        sid = wts_child_session_id()
        if not sid:
            sid = int(getattr(self, "_last_child_sid", 0) or 0)
        if not sid:
            self._toast("当前没有可注销的分身会话", "err")
            return
        self._ask_inline("注销分身会话 {}，其中运行的游戏与工具会被强制结束".format(sid),
                         lambda: self._do_logoff(sid))

    def _do_logoff(self, sid):
        ok, msg = self._end_child_session(sid, by="button")
        append_record({"type": "logoff", "sid": sid, "ok": ok, "err": "" if ok else msg})
        if ok:
            try:
                self.host.disconnect()
            except Exception:
                pass
            self._toast(msg, "ok")
            # 分身关闭不再发手机通知（事件已从通知表移除）
        else:
            self._toast(msg, "err")
        try:
            self._append_log("[分身] " + msg)
        except Exception:
            pass
        QTimer.singleShot(700, self._do_probe)

    # ---------------- 画面 ----------------
    def _prepare_rdp_file(self, port: int, w: int, h: int) -> str:
        """按当前端口/分辨率准备免密 .rdp，返回可用路径（不可用返回空串）。

        .rdp 里写死了 desktopwidth/desktopheight 与地址，改过分辨率或端口后
        必须重写，否则连上去还是旧尺寸；分辨率和文件对不上时 mstsc 会出滚动条。
        """
        d = cred_read(_CRED_NAME) or {}
        user, pwd = d.get("user") or "", d.get("pwd") or ""
        # 未保存凭据时也生成 .rdp：mstsc 用 /v: 命令行启动会以全屏会话打开，
        # 全屏 mstsc 独占键盘（keyboardhook:i:2），本机键盘与远程控制软件会
        # 完全收不到按键，表现就是"开了分身就控制不了电脑"。走 .rdp 文件
        # （screen mode id:i:1 窗口模式）只弹登录框，不再抢键。
        if not (self.cfg.get("auto_login", True) and user and pwd):
            user = ""
            pwd = ""
        path = self._rdp_file
        stale = True
        try:
            if path and os.path.isfile(path):
                with open(path, "r", encoding="utf-16") as f:
                    txt = f.read()
                stale = ("desktopwidth:i:{}".format(int(w)) not in txt
                         or "desktopheight:i:{}".format(int(h)) not in txt
                         or "full address:s:127.0.0.2:{}".format(int(port)) not in txt)
        except Exception:
            stale = True
        if stale:
            ok, msg = write_rdp_file(path, "127.0.0.2", int(port), user, pwd,
                                     int(w), int(h))
            if not ok:
                self._append_log("[画面] 生成免密 .rdp 失败：{}".format(msg))
                append_record({"type": "cred", "action": "rdp_write",
                               "ok": False, "err": msg})
                return ""
        return path

    def _ensure_child_sessions(self) -> bool:
        """连接画面前，确保系统的子会话能力真的打开了；打不开就明确报错，不放行。

        为什么每次连接都要调：微软文档写明「在系统上使用子会话之前，必须通过调用
        WTSEnableChildSessions 函数来启用子会话功能」，BetterGI 也是每次启动、连
        之前先调一遍。以前我们只在用户手动拨「启用子会话」开关的那一下才调，于是
        从没拨过开关的机器直接去连 —— 控件把 ConnectToChildSession 写进去但没人
        应答，就退化成一次普通 RDP 连接去连 localhost，表现就是画面永远停在
        「正在连接分身桌面…」，或者弹出「你的凭据不工作（连接到 localhost）」。
        用户只要先在 BetterGI 里开一次分身，系统开关被它打开了，再回本程序就正常
        —— 这正是这个 bug 最典型的症状。
        """
        if child_sessions_enabled():
            return True
        ok, err = wts_enable_child_sessions(True)
        append_record({"type": "session", "action": "auto_enable",
                       "ok": ok, "err": err})
        if ok:
            return True
        tail = ("请以管理员身份重新启动本程序" if not is_admin()
                else "本程序已是管理员，请检查系统是否被优化/精简工具改过")
        self._toast("打开桌面分身失败：{}（{}）".format(
            err or "系统未接受子会话开关", tail), "err")
        return False

    def _open_screen(self):
        # 分身版（跑在子会话里）绝不能再开分身：对齐 BetterGI 的实例类型，
        # 创建/连接/注销子会话只属于主会话里的根实例，分身里再开就是无限嵌套。
        if in_child_instance():
            _sid = current_session_id()
            self._toast("当前是分身版：分身里不能再打开分身（防止嵌套）", "warn")
            self._append_log("[分身版] 已拒绝再次打开分身（当前会话 {}）".format(_sid))
            return
        # 注意判据：连接前子会话还不存在（它是 Connect 时才创建的），所以不能
        # 拿 wts_child_session_id()==0 当"没启用"，要看系统真实开关。
        if not self._ensure_child_sessions():
            return
        # 已经连上了就别重复建连：重复 ConnectToChildSession 会把画面重挂一遍，
        # 用户看到的就是"窗口闪一下、画面像被拉伸后重绘"。
        try:
            if self.host.hwnd:
                self._show_screen_area()
                return
        except Exception:
            pass
        # 一次点击直达：旧版把"摆出窗口"和"建立 RDP 连接"拆成两次点击，
        # 用户点一下只弹出个空窗，看起来就像"按钮点了没反应"。现在同一次里
        # 走完 —— 先把窗口摆出来拿到原生句柄，紧接着连接。
        self._show_screen_window()
        port = self._rdp_port()
        w = int(self.cfg.get("session_w", 1920) or 1920)
        h = int(self.cfg.get("session_h", 1080) or 1080)
        # 只走进程内 RDP 控件（BetterGI / AUTO-MAS 同一条路径）。
        # 为什么不再退回 mstsc：mstsc 没有 ConnectToChildSession 这个能力，
        # 它对 127.0.0.2:3389 发起的是普通 RDP 连接，只会撞到本机的 RDP 监听，
        # 轻则弹登录框、重则把当前控制台会话顶掉，而且永远看不到分身画面。
        # 所以内嵌失败时如实报错，让用户去修控件环境，绝不做"看起来能用"的回退。
        # 画面固定开在独立窗口：先把窗口摆出来并让它拿到原生句柄，
        # 再交给控件连（connect_ax 用 self.host.winId() 建控件，窗口没显示
        # 时那个句柄还没成型，连上去就是一块空白）。
        d = {}
        if self.cfg.get("auto_login", True):
            d = cred_read(_CRED_NAME) or {}
        user, pwd = d.get("user") or "", d.get("pwd") or ""
        # 控制中心里的「音量」「快捷键」两项要在建连前落到宿主上，控件才吃得到
        try:
            self.host.audio_muted = bool(self.cfg.get("audio_muted", True))
            self.host.send_sys_keys = bool(self.cfg.get("send_sys_keys", True))
        except Exception:
            pass
        ok, msg = self.host.connect_ax(port, w, h, user, pwd)
        append_record({"type": "screen", "action": "connect_ax",
                       "port": port, "ok": ok, "msg": msg,
                       "cred": bool(user and pwd)})
        if ok:
            # 按当前音量设置立即应用一次（静音状态要跟着画面的新音频会话走）
            try:
                self._apply_local_audio(bool(self.cfg.get("audio_muted", True)))
                if bool(self.cfg.get("audio_muted", True)):
                    self._start_audio_keep()
            except Exception:
                pass
            # 分身里自动起一个本程序（可在控制中心关掉）
            try:
                self._auto_launch_child()
            except Exception:
                pass
            # 记下当前分身会话号：画面断开后枚举不到它，注销时还要靠它兜底
            try:
                _sid_now = int(wts_child_session_id() or 0)
                if _sid_now > 0:
                    self._last_child_sid = _sid_now
            except Exception:
                pass
            if not (user and pwd):
                # 子会话正常情况下是控件自动登录、根本不弹登录框（微软文档：
                # Connect 会自动登录子会话，不提示凭据）。只有父会话用 PIN/指纹
                # 登录过时才会冒出「你的凭据不工作」框，而且那是 Windows 安全中心
                # 的弹框，不是画面里的输入框，用户会找不到地方输。所以这里直接
                # 指到本页的凭据卡片，而不是让用户去画面里找输入框。
                msg = ("正在连接分身桌面；若弹出「你的凭据不工作」，请在本页"
                       "「分身登录凭据」保存账户密码后重开画面（PIN / 指纹不行）")
            # 连上只是控件内部 Connected=1，得把独立窗口顶到眼前，
            # 否则用户会以为"点了打开画面却什么都没有"。
            self._show_screen_area()
            self.refresh_ph()
            self._toast(msg, "ok")
            return
        self._append_log("[画面] 画面控件连接失败：{}".format(msg))
        self.refresh_ph()
        self._toast("画面打开失败：{}".format(msg), "err")

    def _wait_session_gone(self, sid, timeout=8.0) -> bool:
        """等会话真正消失（注销是异步的，发完命令进程不会立刻没）。"""
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                QApplication.processEvents()
            except Exception:
                pass
            if not wts_session_exists(sid):
                return True
            time.sleep(0.15)
        return not wts_session_exists(sid)

    def _end_child_session(self, sid, by="", wait=8.0, force_wait=4.0) -> tuple:
        """把分身会话彻底关掉，返回 (ok, 给人看的说明)。

        只发一次 WTSLogoffSession 是不够的：注销本身是异步的，分身里只要有
        程序拦着（游戏全屏、未响应的窗口），会话就会一直挂在那里，用户看到
        的就是"点了注销，任务管理器里进程还在"。这里补三步：
          1. 发注销，然后轮询等会话真的消失；
          2. 还在就按会话号强制结束里面的进程（taskkill /FI "SESSION eq N"）；
          3. 再等一轮，仍不消失就如实报告残留进程名和权限原因。
        """
        try:
            sid = int(sid)
        except Exception:
            sid = 0
        if sid <= 0:
            return False, "当前没有可注销的分身会话"
        if getattr(self, "_ending_sid", 0) == sid:
            return False, "正在关闭分身会话 {}，请稍候".format(sid)
        self._ending_sid = sid
        try:
            ok, err = wts_logoff_session(sid)
            append_record({"type": "logoff", "sid": sid, "ok": ok, "err": err,
                           "by": by})
            self._toast("正在注销分身会话 {}…".format(sid), "info")
            if self._wait_session_gone(sid, wait):
                self._last_child_sid = 0
                return True, "已注销分身会话 {}".format(sid)
            # 会话还在：里面必然仍有程序，按会话号强制结束
            left = list_session_processes(sid)
            ko, kerr = kill_session_processes(sid)
            append_record({"type": "logoff", "sid": sid, "ok": ko,
                           "action": "force_kill",
                           "procs": [p[0] for p in left][:20], "err": kerr,
                           "by": by})
            if self._wait_session_gone(sid, force_wait):
                self._last_child_sid = 0
                return True, "分身会话 {} 已强制关闭".format(sid)
            rest = [p[0] for p in list_session_processes(sid)]
            names = "、".join(rest[:5]) or "未知"
            if not is_admin():
                return False, ("会话 {} 没关掉，残留 {}。需要以管理员身份运行本程序"
                               "才能强制结束".format(sid, names))
            return False, "会话 {} 仍在运行，残留进程：{}".format(sid, names)
        finally:
            self._ending_sid = 0

    def _logoff_on_close(self):
        """关窗 / 退出程序时的收尾：断画面 + 注销分身会话，不留残留。

        与「隐藏」区分开：隐藏只收窗口，会话与游戏继续跑；关闭语义是本次分身结束。
        注销前必须先断开画面，否则宿主会挂在一个已消失的会话上。
        """
        try:
            self._close_screen(logoff_if_needed=False)
        except Exception as e:
            self._append_log("[分身] 关闭画面时断开异常：{}".format(e))
            append_record({"type": "screen", "action": "disconnect_close",
                           "ok": False, "err": str(e)})
        self._logoff_session_now("close")

    def _logoff_session_now(self, by="close"):
        """注销当前分身子会话（不含断画面），并等它真的从系统里消失。

        以前这里只发一次 WTSLogoffSession 就当完成，还要求程序必须是管理员：
        普通权限下直接弹一句红字什么都不做；就算发出去了，注销是异步的，
        分身里若有程序拦着，会话会一直挂着，任务管理器里进程还在。
        现在统一走 _end_child_session：注销 → 等 → 还在就按会话号强杀 → 如实报告。
        """
        try:
            sid = int(wts_child_session_id() or 0)
        except Exception:
            sid = 0
        if not sid:
            # 画面已断开时子会话可能枚举不到，用上次连上时记下的会话号兜底
            sid = int(getattr(self, "_last_child_sid", 0) or 0)
        if not sid:
            append_record({"type": "logoff", "sid": 0, "ok": False,
                           "err": "no session", "by": by})
            return
        if not wts_session_exists(sid) and not list_session_processes(sid):
            append_record({"type": "logoff", "sid": sid, "ok": True,
                           "err": "already gone", "by": by})
            self._last_child_sid = 0
            return
        ok, msg = self._end_child_session(sid, by=by, wait=3.0, force_wait=2.0)
        try:
            self._toast(msg, "ok" if ok else "err")
            self._append_log("[分身] " + msg)
        except Exception:
            pass
        # 分身关闭不再发手机通知（事件已从通知表移除）

    def _close_screen(self, logoff_if_needed=True):
        _hwnd = self._screen_hwnd()
        if self._cap_on or screen_input_state(_hwnd):
            # 断开前先把键鼠交回主桌面，否则输入会落在一个已断开的会话里
            ok, msg = set_input_capture(False, _hwnd)
            self._cap_on = False
            try:
                self.btn_cap.setText("开启输入捕获")
            except Exception:
                pass
            append_record({"type": "input", "action": "release", "ok": ok, "msg": msg})
        _c, msg = self.host.disconnect()
        # 断开就把独立窗口收起来，别留一个空白窗在那儿
        win = getattr(self, "_screen_win", None)
        if win is not None:
            win.hide()
        self.refresh_ph()
        self._toast(msg, "ok")
        append_record({"type": "screen", "action": "disconnect"})
        # 「断开时只隐藏不关会话」关掉时，断开画面就等于本次分身结束，顺带注销会话
        if logoff_if_needed and not bool(self.cfg.get("keep_session", True)):
            try:
                self._logoff_session_now("disconnect")
            except Exception as e:
                self._append_log("[分身] 断开画面后注销会话异常：{}".format(e))

    def _res_text(self) -> str:
        return "{}×{}".format(int(self.cfg.get("session_w", 1920) or 1920),
                              int(self.cfg.get("session_h", 1080) or 1080))

    def _cycle_res(self):
        cur = (int(self.cfg.get("session_w", 1920) or 1920),
               int(self.cfg.get("session_h", 1080) or 1080))
        try:
            i = _RES_LIST.index(cur)
        except ValueError:
            i = -1
        w, h = _RES_LIST[(i + 1) % len(_RES_LIST)]
        self._set_cfg("session_w", w)
        self._set_cfg("session_h", h)
        self.btn_res.setText(self._res_text())
        self._toast("分身分辨率改为 {}×{}，下次连接画面生效".format(w, h), "info")

    def _set_res(self, w, h):
        """控制中心 → 桌面分辨率：直选具体分辨率（BetterGI 是同一个勾选项）。"""
        try:
            w, h = int(w), int(h)
        except Exception:
            return
        self._set_cfg("session_w", w)
        self._set_cfg("session_h", h)
        try:
            self.btn_res.setText(self._res_text())
        except Exception:
            pass
        self._toast("分身分辨率改为 {}×{}，下次连接画面生效".format(w, h), "info")
        append_record({"type": "screen", "action": "set_res", "w": w, "h": h})

    # ---- 输入捕获 ----
    def _screen_hwnd(self) -> int:
        """当前承载分身画面的窗口 hwnd（未连接返回 0）。"""
        try:
            return int(getattr(self.host, "hwnd", 0) or 0)
        except Exception:
            return 0

    def _apply_input_state(self, target: bool):
        """把画面窗口切到目标输入状态，返回 (ok, msg)。失败不改本地状态。"""
        hwnd = self._screen_hwnd()
        if not hwnd:
            msg = "画面还没连上，等画面出来再切观看 / 控制模式"
            self._toast(msg, "warn")
            return False, msg
        ok, msg = set_input_capture(bool(target), hwnd)
        if ok:
            self._cap_on = bool(target)
            try:
                self.btn_cap.setText("关闭输入捕获" if target else "开启输入捕获")
            except Exception:
                pass
            # 观看模式下游戏鼠标也要让出，否则光靠画面窗口禁用仍会被它接管
            mouse = getattr(self, "mouse", None)
            armed = bool(getattr(self, "_mouse_armed", False))
            if mouse is not None:
                try:
                    if not target and (armed or getattr(mouse, "active", False)):
                        mouse.disarm()
                        self._mouse_armed = False
                        mouse.active = False
                        self.btn_mouse.setText("开启游戏鼠标")
                        self.lb_mouse.setText("游戏鼠标：未启用")
                except Exception:
                    pass
        self._toast(msg, "ok" if ok else "warn")
        append_record({"type": "input", "action": "capture",
                       "on": bool(target), "ok": ok, "msg": msg})
        return ok, msg

    def _toggle_capture(self):
        hwnd = self._screen_hwnd()
        if not hwnd:
            return self._apply_input_state(False)     # 统一走提示分支
        return self._apply_input_state(not screen_input_state(hwnd))

    def _toggle_watch_view(self):
        """观看模式：画面只给看不给操作（对齐 BetterGI 的 WatchMode）。

        目标状态从窗口真实启用态取反，不看本地 _cap_on —— 本地变量与实际不一致时
        （比如画面重连、嵌入重建），取反旧变量会出现「点了没反应」的死循环。
        """
        hwnd = self._screen_hwnd()
        if not hwnd:
            return self._apply_input_state(False)
        return self._apply_input_state(not screen_input_state(hwnd))

    # ---------------- 登录凭据 ----------------
    def _refresh_cred_state(self):
        d = cred_read(_CRED_NAME)
        has = bool(d.get("pwd"))
        user = d.get("user") or ""
        try:
            if user and not self.ed_cred_user.text().strip():
                self.ed_cred_user.setText(user)
        except Exception:
            pass
        rdp_ok = bool(self._rdp_file) and os.path.isfile(self._rdp_file)
        if has:
            self.lb_cred.setText("凭据：已保存（账户 {}）｜{}".format(
                user or "未记录", "免密 .rdp 已就绪" if rdp_ok else "免密 .rdp 待生成"))
        else:
            self.lb_cred.setText("凭据：未保存，连接画面时需手输 Windows 账户密码")

    def _focus_cred_card(self):
        """控制中心「保存登录密码」：画面窗口没有输入框，切回主界面凭据卡。

        返回 (ok, 说明)，供画面窗口拿真实结果做回执。
        """
        try:
            w = self.window()
            w.showNormal()
            w.raise_()
            w.activateWindow()
        except Exception:
            pass
        try:
            self.scroll.ensureWidgetVisible(self.ed_cred_user, 0, 120)
        except Exception:
            pass
        try:
            self.ed_cred_user.setFocus(Qt.OtherFocusReason)
        except Exception:
            return False, "没有找到登录凭据输入框"
        return True, "已切到主界面「登录凭据」，填写账户密码后点保存"

    def _save_cred(self):
        user = self.ed_cred_user.text().strip()
        pwd = self.ed_cred_pwd.text()
        if not user:
            self._toast("请先填写 Windows 账户名", "err")
            return
        if not pwd:
            self._toast("请先填写密码（PIN / 指纹 / 人脸都不能用于远程登录）", "err")
            return
        ok, msg = cred_write(_CRED_NAME, user, pwd)
        if ok:
            w = int(self.cfg.get("session_w", 1920) or 1920)
            h = int(self.cfg.get("session_h", 1080) or 1080)
            ok_r, m_r = write_rdp_file(self._rdp_file, "127.0.0.2", self._rdp_port(),
                                       user, pwd, w, h)
            msg += "；" + ("已生成免密 .rdp" if ok_r else "生成 .rdp 失败：{}".format(m_r))
        # 明文密码用完立刻清空控件，避免截屏 / 录屏泄漏
        self.ed_cred_pwd.setText("")
        append_record({"type": "cred", "action": "save", "user": user, "ok": ok})
        self._refresh_cred_state()
        self._toast(msg, "ok" if ok else "err")

    def _clear_cred(self):
        ok, msg = cred_delete(_CRED_NAME)
        try:
            if self._rdp_file and os.path.isfile(self._rdp_file):
                os.remove(self._rdp_file)
                msg += "；已删除免密 .rdp"
        except Exception as e:
            msg += "；删除 .rdp 失败：{}".format(e)
        self.ed_cred_pwd.setText("")
        append_record({"type": "cred", "action": "clear", "ok": ok})
        self._refresh_cred_state()
        self._toast(msg, "ok" if ok else "warn")
        return bool(ok), msg

    def _after_connect_exited(self):
        """mstsc 进程自行退出：多半是保存的凭据已失效。

        只在本次确实走了免密 .rdp 时才清凭据，避免用户手工取消登录
        也被当成「密码错误」清掉（那样下次连会莫名其妙要重输）。
        """
        if not getattr(self.host, "_used_cred", False):
            self._toast("连接未建立（可能取消了登录），已保存的凭据未改动", "warn")
            return
        if not bool((cred_read(_CRED_NAME) or {}).get("pwd")):
            return
        self._clear_cred()
        append_record({"type": "cred", "action": "auto_clear",
                       "why": "connect_exited"})

    def _on_autologin_changed(self, v):
        self._set_cfg("auto_login", bool(v))
        self._toast("连接画面时{}使用已保存凭据".format("会" if v else "不会"), "info")

    def _focus_pwd(self):
        try:
            self.ed_cred_pwd.setFocus(Qt.OtherFocusReason)
        except Exception:
            pass

    def _maybe_clear_bad_cred(self, proc_code):
        """mstsc 未连上就退出，多半是凭据错了：按 BetterGI 的做法自动清掉，避免反复失败。"""
        if not cred_exists(_CRED_NAME):
            return
        if not self.cfg.get("auto_login", True):
            return
        if self._cred_warned:
            return
        self._cred_warned = True
        cred_delete(_CRED_NAME)
        try:
            if self._rdp_file and os.path.isfile(self._rdp_file):
                os.remove(self._rdp_file)
        except Exception:
            pass
        append_record({"type": "cred", "action": "auto_clear", "code": proc_code})
        self._refresh_cred_state()
        why = "（返回码 {}）".format(proc_code) if proc_code not in (None, "") else ""
        self._toast("分身登录失败{}，已自动清除已保存凭据，请核对账户密码后重新保存".format(why),
                    "warn")

    # ---------------- 游戏鼠标 ----------------
    def _screen_rect(self):
        """画面区在屏幕上的物理像素矩形，供光标转发定位。

        Qt 坐标是设备无关的，而 SetCursorPos / GetCursorPos 在 DPI 感知进程里
        是物理像素，所以这里要乘 devicePixelRatio；两者必须同单位，否则光标
        会跑偏。
        """
        # 画面控件现在按 16:9 居中，不再铺满宿主：光标接管 / 坐标换算
        # 必须按控件自己的屏幕矩形来算，否则窗口拉成非 16:9 后光标会偏。
        try:
            hwnd = self.host.hwnd
        except Exception:
            hwnd = 0
        if hwnd:
            rc = wt.RECT()
            try:
                if _USER32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    pw = int(rc.right - rc.left)
                    ph = int(rc.bottom - rc.top)
                    if pw > 1 and ph > 1:
                        return (int(rc.left), int(rc.top), pw, ph)
            except Exception:
                pass
        try:
            h = self.host
            tl = h.mapToGlobal(QPoint(0, 0))
            dpr = float(h.devicePixelRatioF() or 1.0)
            x, y = tl.x(), tl.y()
            w, hh = h.width(), h.height()
            # 只取落在滚动视口内的可见部分：画面区被页面滚动带出视口时，
            # 若仍按整块 host 去 ClipCursor，光标会被锁到屏幕外/窗口底部那块
            # 不可见区域，表现为整页滚不动、只有一小条能滚。
            vp = None
            try:
                # 只有画面还挂在页面里时才需要跟滚动视口求交集；
                # 独立窗口模式下画面在屏幕上是完整的一块，裁剪会把矩形削成 0
                if self.isAncestorOf(self.host):
                    vp = self.scroll.viewport()
            except Exception:
                vp = None
            if vp is not None and vp.isVisible():
                vtl = vp.mapToGlobal(QPoint(0, 0))
                x1 = max(x, vtl.x())
                y1 = max(y, vtl.y())
                x2 = min(x + w, vtl.x() + vp.width())
                y2 = min(y + hh, vtl.y() + vp.height())
                if x2 - x1 <= 1 or y2 - y1 <= 1:
                    return (0, 0, 0, 0)
                x, y, w, hh = x1, y1, x2 - x1, y2 - y1
            return (int(round(x * dpr)), int(round(y * dpr)),
                    int(round(w * dpr)), int(round(hh * dpr)))
        except Exception:
            return (0, 0, 0, 0)

    def _mouse_active_now(self) -> bool:
        try:
            if _USER32.GetAsyncKeyState(_VK_MENU) & 0x8000:
                return False   # 按住 Alt：临时把鼠标交还本机桌面
        except Exception:
            pass
        hwnd = self.host.hwnd
        if not hwnd:
            return False
        try:
            fg = int(_USER32.GetForegroundWindow() or 0)
        except Exception:
            return False
        own = 0
        try:
            win = self.window()
            own = int(win.winId()) if win else 0
        except Exception:
            own = 0
        if fg not in (hwnd, own):
            return False
        pt = wt.POINT()
        if not _USER32.GetCursorPos(ctypes.byref(pt)):
            return False
        x, y, w, h = self._screen_rect()
        if w <= 1 or h <= 1:
            return False
        return x <= pt.x < x + w and y <= pt.y < y + h

    def _toggle_mouse(self):
        if not self._mouse_armed:
            hwnd = self.host.hwnd
            if not hwnd:
                self._toast("请先打开画面，等画面连上后游戏鼠标才有可转发的窗口", "err")
                return
            win = getattr(self, "_screen_win", None)
            if win is not None and not win.isVisible():
                self._toast("画面窗口已收起，先把画面窗口显示出来再用游戏鼠标", "err")
                return
            ok, msg = self.mouse.arm(hwnd)
            append_record({"type": "mouse", "action": "arm", "ok": ok, "msg": msg})
            if not ok:
                self._toast(msg, "err")
                return
            self._mouse_armed = True
            self.mouse.recenter()
            self.btn_mouse.setText("关闭游戏鼠标")
            self.lb_mouse.setText("游戏鼠标：待命（把光标移进画面区开始接管）")
            self._toast(msg + "；按住 Alt 可临时让出鼠标", "ok")
            return
        ok, msg = self.mouse.disarm()
        self._mouse_armed = False
        self.mouse.active = False
        self.btn_mouse.setText("开启游戏鼠标")
        self.lb_mouse.setText("游戏鼠标：未启用")
        append_record({"type": "mouse", "action": "disarm", "ok": ok})
        self._toast(msg, "ok")

    def _tick_mouse(self):
        if not self._mouse_armed:
            return
        active = self._mouse_active_now()
        if active != bool(self.mouse.active):
            self.mouse.active = active
            if active:
                self.mouse.recenter()
                self.mouse.apply_clip()
            else:
                self.mouse.release_clip()
            try:
                self.lb_mouse.setText("游戏鼠标：{}".format(
                    "接管中（按 Alt 释放）" if active else "待命（光标不在画面区或窗口失焦）"))
            except Exception:
                pass
        elif active:
            # 每 200ms 重钉一次裁剪区：全屏游戏或别的程序抢走光标后能自动收回
            self.mouse.apply_clip()

    # ---------------- 画面窗口姿态 ----------------
    def _apply_host_height(self):
        """画面尺寸交给独立窗口，宿主只管铺满。

        老逻辑是给嵌在页面里的画面按 16:9 算 min/max 高度，结果画面块把整页
        撑高、其它卡片被挤得东一块西一块。画面搬到独立窗口以后，尺寸由窗口
        决定，这里不能再给 min/max，否则窗口拉大画面也只占中间一条。
        """
        try:
            self.host.setMinimumHeight(0)
            self.host.setMaximumHeight(16777215)
        except Exception:
            pass


    def _step_scale(self, d):
        self._scale = max(0.3, min(1.5, round(self._scale + d, 2)))
        self._set_cfg("screen_scale", self._scale)
        self.lb_scale.setText("{:.0f}%".format(self._scale * 100))
        self._fix_ratio()
        self._refresh_screen_bar()

    def _on_fit_changed(self, v):
        self._set_cfg("fit_mode", bool(v))
        # 画面比例只影响画面在窗口里怎么摆，不再反过来改窗口尺寸
        # （窗口要能自由拖拽调整大小）
        self._relayout_screen()

    def _set_fit(self, adaptive):
        """控制中心 → 窗口：自适应 / 1:1（对齐 BetterGI 的 UseAdaptive / UseOneToOne）。

        自适应 = 按宿主窗口等比缩放；1:1 = 按原始像素显示，窗口小于分辨率时裁切。
        """
        adaptive = bool(adaptive)
        self._set_cfg("fit_mode", adaptive)
        try:
            if hasattr(self, "sw_fit"):
                self.sw_fit.setChecked(adaptive)
        except Exception:
            pass
        self._relayout_screen()
        self._toast("画面已切到{}".format("自适应窗口大小" if adaptive
                                         else "1:1 原始像素"), "info")
        append_record({"type": "screen", "action": "fit_mode", "adaptive": adaptive})

    def _toggle_audio(self):
        """音量：切换分身声音，点一下当场生效，不重连画面。

        RDP 的 AudioRedirectionMode 只在建连那一刻被控件读一次，连上之后再改
        对当前连接无效 —— 旧做法要么让用户重开画面，要么自动重连闪一下，都是
        绕着这个限制走。现在改成：建连时固定「把声音带到本机」，静音/恢复直接
        对本机正在出声的音频会话做（ISimpleAudioVolume::SetMute），立刻听到变化，
        子会话里的游戏和脚本完全不受影响。
        """
        muted = not bool(self.cfg.get("audio_muted", True))
        self._set_cfg("audio_muted", muted)
        try:
            self.host.audio_muted = False     # RDP 侧恒为「带到本机」，不再靠它静音
        except Exception:
            pass
        try:
            self.btn_audio.setText("静音" if muted else "有声")
        except Exception:
            pass
        self._refresh_screen_bar()
        n = self._apply_local_audio(muted)
        append_record({"type": "audio", "action": "mute", "on": muted,
                       "sessions": n})
        if muted:
            if n:
                self._toast("分身声音已静音", "ok")
            else:
                self._toast("分身声音已静音；当前没有检测到分身音频输出", "info")
        else:
            if n:
                self._toast("分身声音已恢复（在本机播放）", "ok")
            else:
                self._toast("分身声音已开启；当前没有检测到分身音频输出", "info")
        if muted:
            self._start_audio_keep()

    def _apply_local_audio(self, muted) -> int:
        """对本机音频会话执行静音/恢复，返回处理的会话数（0=当前没在出声）。"""
        try:
            import audio_mute
        except Exception as e:
            try:
                self._append_log("[声音] 音频控制模块不可用：{}".format(e))
            except Exception:
                pass
            return 0
        try:
            return int(audio_mute.set_mute_for_app(
                ["AutoPilotKit", "mstsc"], extra_pids=[os.getpid()],
                mute=bool(muted)) or 0)
        except Exception as e:
            try:
                self._append_log("[声音] 音频会话控制异常：{}".format(e))
            except Exception:
                pass
            return 0

    def _start_audio_keep(self):
        """静音状态下定时补一刀：画面重连或新建音频会话时也能保持静音。"""
        try:
            t = getattr(self, "_audio_keep_timer", None)
            if t is None:
                t = QTimer(self)
                t.setInterval(3000)
                t.timeout.connect(self._audio_keep_tick)
                self._audio_keep_timer = t
            if not t.isActive():
                t.start()
        except Exception:
            pass

    def _audio_keep_tick(self):
        try:
            if bool(self.cfg.get("audio_muted", True)):
                self._apply_local_audio(True)
        except Exception:
            pass

    def _reconnect_for_setting(self, what=""):
        """已连接时按新设置当场重连画面。

        音量 / 系统组合键这类设置写在 RDP 的 secured settings 里，控件只认建连
        那一刻的值，光改属性不重连等于什么也没发生。这里只重挂 RDP 连接，
        不断会话：分身里的程序、游戏都不会被打断。
        """
        try:
            if not int(getattr(self.host, "hwnd", 0) or 0):
                return False
        except Exception:
            return False
        try:
            self.host.disconnect()
        except Exception:
            pass
        try:
            self._open_screen()
        except Exception as e:
            try:
                self._append_log("[分身] 按{}重连画面异常：{}".format(what, e))
            except Exception:
                pass
            return False
        try:
            return bool(int(getattr(self.host, "hwnd", 0) or 0))
        except Exception:
            return False

    def _toggle_sys_keys(self):
        """快捷键：系统组合键（Alt+Tab / Win 等）是否发到分身（BetterGI 同名项）。"""
        on = not bool(self.cfg.get("send_sys_keys", True))
        self._set_cfg("send_sys_keys", on)
        try:
            self.host.send_sys_keys = on
            sec = (self.host.disp("SecuredSettings2")
                   or self.host.disp("SecuredSettings"))
            if sec is not None:
                sec.put("KeyboardHookMode", 1 if on else 0)
        except Exception:
            pass
        self._toast("系统组合键将{}发到桌面分身，重新连接画面后生效".format(
            "" if on else "不再"), "info")
        append_record({"type": "keyboard", "action": "sys_keys", "on": on})

    def _on_ratio_changed(self, v):
        self._win_16_9 = bool(v)
        self._set_cfg("win_16_9", self._win_16_9)
        win = getattr(self, "_screen_win", None)
        if win is not None:
            # 开着 16:9 就把窗口高度锁死，关掉就放开自由拖拽
            if self._win_16_9:
                win.apply_ratio_lock()
            else:
                win.unlock_ratio()
        self._relayout_screen()
        self._toast("画面等比拉伸（16:9）已{}".format("开启" if v else "关闭"),
                    "info")

    def _refresh_screen_bar(self):
        """把页面状态同步到画面窗口顶部功能栏。"""
        win = getattr(self, "_screen_win", None)
        if win is None:
            return
        try:
            win.refresh_bar()
        except Exception:
            pass

    def _relayout_screen(self):
        """让画面按当前比例锁重新摆一次（窗口尺寸不动）。"""
        try:
            self.host._sync_geometry()
        except Exception:
            pass
        self._refresh_screen_bar()

    def _fix_ratio(self):
        """按「分身分辨率 × 缩放」算画面窗口大小，顺手保住 16:9。

        画面现在在自己的窗口里，尺寸就是窗口尺寸；以前这里改的是内嵌控件
        的 MoveWindow，会跟页面 resizeEvent 打架，所以只在浮窗态才动。
        """
        win = getattr(self, "_screen_win", None)
        if win is None:
            return
        try:
            base_w = int(self.cfg.get("session_w", 1920) or 1920)
            base_h = int(self.cfg.get("session_h", 1080) or 1080)
            w = max(480, int(round(base_w * self._scale)))
            h = max(270, int(round(base_h * self._scale)))
            if self._win_16_9 or self.cfg.get("fit_mode", True):
                h = int(round(w * 9 / 16))
            if win.isMaximized():
                return
            # 窗口里除了画面还压着一条功能栏，窗口高 = 画面高 + 栏高
            win.resize(w, h + int(getattr(win, "BAR_H", 0) or 0))
        except Exception:
            pass

    def _toggle_float(self):
        # 画面本来就在独立窗口里了，这个入口只保留"提到前台"的语义
        self._show_screen_area()
        self.lb_win.setText("画面：独立窗口")

    def _toggle_topmost(self):
        win = getattr(self, "_screen_win", None)
        # 置顶是窗口自己的属性，和画面连没连没关系：窗口还没摆出来就先摆出来，
        # 摆出来照样能置顶。只有"窗口根本建不起来"才算真失败 —— 原来这里是
        # 一句"先点打开画面"直接 return，用户点了置顶什么也没发生。
        if win is None:
            self._show_screen_window()
            win = getattr(self, "_screen_win", None)
        if win is None:
            self._toast("画面窗口没能打开，无法置顶", "err")
            return
        if not win.isVisible():
            win.show()
        on = not bool(getattr(self, "_win_topmost", False))
        try:
            # 用 Win32 改 Z 序：setWindowFlag 会销毁重建窗口，画面会闪一下
            _USER32.SetWindowPos(int(win.winId()),
                                 _HWND_TOPMOST if on else _HWND_NOTOPMOST,
                                 0, 0, 0, 0,
                                 _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
            self._win_topmost = on
            self.btn_top.setText("取消置顶" if on else "置顶")
            self.lb_win.setText("画面：{}置顶".format("已" if on else "取消"))
            self._toast("画面窗口已{}置顶".format("设为" if on else "取消"), "ok")
        except Exception as e:
            self._toast("置顶失败：{}".format(e), "err")
        append_record({"type": "window", "action": "topmost", "on": on})

    def _small_window(self):
        win = getattr(self, "_screen_win", None)
        if win is None:
            self._show_screen_window()
            win = getattr(self, "_screen_win", None)
        if win is None:
            self._toast("画面窗口没能打开，无法切小窗", "err")
            return
        if not win.isVisible():
            win.show()
        win.showNormal()
        win.resize(560, 315 + int(getattr(win, "BAR_H", 0) or 0))
        self._win_small = True
        self._win_topmost = False
        self._toggle_topmost()          # 小窗挂机默认置顶
        self.btn_top.setText("取消置顶")
        self.lb_win.setText("画面：小窗 560×315（置顶）")
        self._refresh_screen_bar()
        append_record({"type": "window", "action": "small", "ok": True})

    def _restore_window(self):
        win = getattr(self, "_screen_win", None)
        if win is None:
            # 原来这里静默 return：按钮点了没反应，也说不出原因
            self._toast("画面窗口还没打开，没有可还原的窗口", "warn")
            return
        win.showNormal()
        self._win_small = False
        self._fix_ratio()
        self.lb_win.setText("画面：还原 {}×{}".format(win.width(), win.height()))
        self._toast("画面窗口已还原", "ok")
        self._refresh_screen_bar()

    def _max_window(self):
        win = getattr(self, "_screen_win", None)
        if win is None:
            self._show_screen_window()
            win = getattr(self, "_screen_win", None)
        if win is None:
            self._toast("画面窗口没能打开，无法最大化", "err")
            return
        if not win.isVisible():
            win.show()
        # 高度被 16:9 锁住时最大化会被压回去，先解锁再最大化
        win.unlock_ratio()
        win.showMaximized()
        self._win_small = False
        self.lb_win.setText("画面：最大化")
        self._toast("画面窗口已最大化", "ok")
        self._refresh_screen_bar()

    def _send_combo(self, vks, name, win_down=False):
        """返回 (ok, 说明)：控制中心要拿真实结果做回执，不能只有一句 toast。"""
        hwnd = self.host.hwnd
        if not hwnd:
            self._toast("没有分身画面窗口，无法下发 {}".format(name), "err")
            return False, "没有分身画面窗口，无法下发 {}".format(name)
        try:
            # 组合键只会发给前台窗口，先把画面窗口顶到前台再发
            _USER32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            time.sleep(0.12)
        except Exception:
            pass
        ok, msg = send_keys(vks, win_down=win_down)
        append_record({"type": "keys", "combo": name, "ok": ok, "msg": msg})
        self._toast("{}：{}".format(name, msg), "ok" if ok else "err")
        return ok, "{}：{}".format(name, msg)

    def _send_win_d(self):
        return self._send_combo([0x44], "Win+D", win_down=True)   # 0x44 = 'D'

    def _send_win_tab(self):
        return self._send_combo([0x09], "Win+Tab", win_down=True)  # 0x09 = Tab

    def _send_cad(self):
        self._send_combo([_VK_CONTROL, _VK_MENU, 0x23], "Ctrl+Alt+End")  # 0x23 = End

    # ---------------- 分身内启动任意程序 ----------------
    def _launch_exe_confirmed(self, path):
        """已确认的「把指定 exe 启动到分身」执行体，返回 (ok, 说明)。

        画面窗口的确认框是它自己的，确认完直接调这里，不再走页内确认条。
        """
        path = str(path or "")
        if not path or not os.path.isfile(path):
            return False, "程序文件不存在：{}".format(path or "(空)")
        self._exe_path = path
        self._set_cfg("launch_exe", path)
        name = os.path.basename(path)
        try:
            self.lb_exe.setText(name)
        except Exception:
            pass
        sid = wts_child_session_id()
        if not sid:
            return False, "当前没有子会话（分身未启用或未登录），无法启动到分身"
        threading.Thread(target=self._task_launch_worker,
                         args=([("自定义", path)], sid), daemon=True).start()
        append_record({"type": "launch", "action": "custom_exe", "name": name})
        return True, "已通过一次性计划任务把 {} 投递到分身".format(name)

    def _pick_launch_exe(self):
        path, _f = QFileDialog.getOpenFileName(self, "选择要在分身里启动的程序",
                                              "", "程序 (*.exe)")
        if not path:
            return
        self._exe_path = path
        self._set_cfg("launch_exe", path)
        name = os.path.basename(path)
        self.lb_exe.setText(name)
        sid = wts_child_session_id()
        if not sid:
            self._toast("当前没有子会话（分身未启用或未登录），无法启动到分身", "err")
            return
        self._ask_inline(
            "将通过一次性计划任务（/IT 交互式 + 最高权限）把 {} 启动到分身会话，"
            "启动后自动删除该任务".format(name),
            lambda: self._launch_exe_confirmed(path))

    # ---------------- 快捷键 ----------------
    def _install_shortcuts(self):
        def _mk(seq, fn):
            try:
                s = QShortcut(QKeySequence(seq), self)
                s.activated.connect(fn)
                return s
            except Exception:
                return None

        # 本页不可见时 QShortcut 不会触发，不会抢主程序快捷键
        self._sc_pwd = _mk("Ctrl+Shift+P", self._focus_pwd)
        self._sc_mouse = _mk("Ctrl+Shift+M", self._toggle_mouse)
        self._sc_float = _mk("Ctrl+Shift+F", self._toggle_float)
        self._sc_ratio = _mk("Ctrl+Shift+R", self._toggle_ratio_shortcut)
        self._sc_top = _mk("Ctrl+Shift+T", self._toggle_topmost)

    def _toggle_ratio_shortcut(self):
        try:
            self.sw_ratio.setChecked(not self.sw_ratio.isChecked())
        except Exception:
            self._on_ratio_changed(not self._win_16_9)

    # ---------------- 启动到分身 ----------------
    def _target_exes(self) -> list:
        ap = app_paths()
        t = self.cfg.get("launch_target", "bettergi")
        out = []
        if t in ("game", "both"):
            out.append(("原神", ap.get("game", "")))
        if t in ("bettergi", "both"):
            out.append(("BetterGI", ap.get("bettergi", "")))
        return out

    def _launch_target(self, combo=False):
        sid = wts_child_session_id()
        if not sid:
            # 分身会话是"连画面"那一刻才建立的。以前这里直接报错返回，
            # 用户按了启动只看到一句红字、画面里什么都不动，等于没反应。
            # 现在自动先连分身，连上后接着投递。
            self._ensure_session_then_launch(combo)
            return
        exes = self._target_exes()
        miss = [n for n, p in exes if not p or not os.path.isfile(p)]
        if miss:
            self._toast("未找到可执行文件：{}，请先在「启动游戏」页配置路径".format("、".join(miss)), "err")
            return
        # 直接用 subprocess 起的进程只能落在本进程所在的会话，也就是主会话；
        # 要真正进分身只有一条路：注册临时计划任务再用 RunEx 指定会话投递。
        self._launch_via_task(exes, sid)

    # ---------- 画面窗口「控制中心」入口 ----------
    def _ensure_session_then_launch(self, combo=False):
        """分身会话不存在时，先连画面把会话建起来，连上后再投递。"""
        if int(getattr(self, "_wait_sid", 0) or 0) > 0:
            self._toast("正在连接分身，连上后会自动启动，稍等…", "info")
            return
        self._toast("分身会话还没建立，正在连接画面…", "info")
        try:
            self._open_screen()
        except Exception as e:
            self._toast("连接画面失败：{}".format(e), "err")
            return
        self._wait_sid = 24
        QTimer.singleShot(1500, lambda: self._poll_sid_then_launch(combo))

    def _poll_sid_then_launch(self, combo=False):
        sid = wts_child_session_id()
        if sid:
            self._wait_sid = 0
            self._launch_target(combo)
            return
        self._wait_sid = int(getattr(self, "_wait_sid", 0) or 0) - 1
        if self._wait_sid > 0:
            QTimer.singleShot(1500, lambda: self._poll_sid_then_launch(combo))
            return
        self._toast("分身会话仍未就绪：请在画面里用 Windows 账户密码登录"
                    "（PIN/指纹不行），登录后再点启动", "err")

    def launch_to_session(self, target="bettergi"):
        """把目标程序投进分身会话（画面窗口控制中心调用）。

        target 取值：bettergi / game / both，或者一个 .exe 的绝对路径。
        与页面上「启动到分身」的区别是不再走页内确认条：画面窗口是独立顶层
        窗口，页面里的「确认执行」按钮这时候看不见，点了等于没反应；
        用户在这个菜单里点下具体程序，本身就是明确授权。
        """
        if in_child_instance():
            # 分身版自己就是被投递进来的，不能再往"分身"里投东西（那会投回自己会话）
            self._append_log("[分身版] 已拒绝「启动到分身」（分身版不能再开分身）")
            return False, "child_instance"
        sid = wts_child_session_id()
        if not sid:
            # 同上：会话是连画面时才创建的，这里顺手把连接带起来，别让用户
            # 在控制中心点了启动却什么都没发生。
            self._ensure_session_then_launch(combo=False)
            return False, "connecting"
        t = target or "bettergi"
        if os.path.isfile(str(t)):
            exes = [(os.path.basename(str(t)), str(t))]
        else:
            ap = app_paths()
            exes = []
            if t in ("game", "both"):
                exes.append(("原神", ap.get("game", "")))
            if t in ("bettergi", "both"):
                exes.append(("BetterGI", ap.get("bettergi", "")))
        if not exes:
            self._toast("没有可启动的目标", "err")
            return False, "empty"
        miss = [n for n, p in exes if not p or not os.path.isfile(p)]
        if miss:
            self._toast("未找到可执行文件：{}，请先在「启动游戏」页配置路径".format(
                "、".join(miss)), "err")
            return False, "missing"
        self._toast("正在把 {} 投递到分身会话 {}…".format(
            "、".join(n for n, _ in exes), sid), "info")
        threading.Thread(target=self._task_launch_worker, args=(exes, sid),
                         daemon=True).start()
        return True, ""

    def pick_and_launch_to_session(self):
        """画面窗口控制中心：选一个 exe 起在分身里。"""
        path, _f = QFileDialog.getOpenFileName(
            self, "选择要在分身里启动的程序", "", "程序 (*.exe)")
        if not path:
            return False, "cancel"
        return self.launch_to_session(path)

    def _do_launch(self, exes, sid):
        """主会话里启动（调试用）：不会进分身，启动后如实校验所在会话。"""
        for name, path in exes:
            base = os.path.basename(path)
            if _proc_running(base):
                append_record({"type": "launch", "app": name, "result": "running",
                               "msg": "已在运行，跳过"})
                self._toast("{} 已在运行，跳过".format(name), "info")
                continue
            try:
                p = subprocess.Popen([path], cwd=os.path.dirname(path) or None)
            except Exception as e:
                append_record({"type": "launch", "app": name, "result": "error", "msg": str(e)})
                self._toast("启动 {} 失败：{}".format(name, e), "err")
                continue
            self._verify_queue.append({"app": name, "pid": p.pid, "sid": sid,
                                       "at": time.time() + 2.5, "path": path})
            self._toast("已启动 {}，2 秒后校验所在会话".format(name), "info")

    def _launch_via_task(self, exes=None, sid=None):
        sid = sid or wts_child_session_id()
        if not sid:
            self._toast("当前没有子会话，计划任务启动也无处落地", "err")
            return
        exes = exes or self._target_exes()
        miss = [n for n, p in exes if not p or not os.path.isfile(p)]
        if miss:
            self._toast("未找到可执行文件：{}".format("、".join(miss)), "err")
            return
        self._ask_inline(
            "将注册一次性计划任务（管理员权限），把{}投进分身会话 {}；"
            "投递成功后任务自动删除。".format("、".join(n for n, _ in exes), sid),
            lambda: threading.Thread(target=self._task_launch_worker,
                                     args=(exes, sid), daemon=True).start())

    def _task_launch_worker(self, exes, sid):
        for item in exes:
            name, path = item[0], item[1]
            # 三元组第三项是命令行参数（分身版靠它带 --instance childSession）
            args = item[2] if len(item) > 2 and item[2] else ""
            tr = '"{}" {}'.format(path, args) if args else '"{}"'.format(path)
            tn = "AutoPilotKit-DesktopSession-{}".format(int(time.time() * 1000) % 1000000)
            ok_all, msg = True, ""
            try:
                c = subprocess.run(["schtasks", "/Create", "/TN", tn, "/TR", tr,
                                    "/SC", "ONCE", "/ST", "23:59", "/RL", "HIGHEST", "/IT", "/F"],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
                                   creationflags=0x08000000)
                if c.returncode != 0:
                    ok_all, msg = False, (c.stderr or c.stdout or "").strip()
                else:
                    # 必须用 RunEx 指定会话投递：schtasks /Run 只会落回主会话
                    ok_run, why = run_task_in_session(tn, sid)
                    if not ok_run:
                        r = subprocess.run(["schtasks", "/Run", "/TN", tn],
                                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
                                           creationflags=0x08000000)
                        if r.returncode != 0:
                            ok_all, msg = False, (r.stderr or r.stdout or "").strip()
                        else:
                            msg = "未能指定会话（{}），已改用普通方式触发".format(why)
            except Exception as e:
                ok_all, msg = False, str(e)
            finally:
                try:
                    subprocess.run(["schtasks", "/Delete", "/TN", tn, "/F"],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                                   creationflags=0x08000000)
                except Exception:
                    pass
            append_record({"type": "launch_task", "app": name, "ok": ok_all, "msg": msg})
            if ok_all:
                self.sig_tip.emit("计划任务已触发 {}，2 秒后校验会话".format(name), "info")
                self._verify_queue.append({"app": name, "pid": 0, "sid": sid,
                                           "at": time.time() + 3.0, "path": path,
                                           "args": args})
            else:
                self.sig_tip.emit("计划任务启动 {} 失败：{}".format(name, msg or "未知原因"), "err")

    # ---------------- 监控开关 ----------------
    def _toggle_watch(self, on):
        on = bool(on)
        cfg = self.cfg
        if on:
            logd = find_log_dir(cfg.get("log_path", ""))
            if not logd:
                self._toast("未找到 BetterGI 日志目录，无法监控。请先在「启动游戏」页配置 BetterGI 路径", "err")
                self._revert_switch(self.sw_watch, False)
                return
            self._tail_path = ""
            self._tail_pos = 0
            self._retry_used = 0
            self._fail_count = 0
            append_record({"type": "watch", "action": "start", "log_dir": logd})
            self._toast("已开始监控日志：{}".format(logd), "ok")
        else:
            append_record({"type": "watch", "action": "stop",
                           "fails": self._fail_count, "retries": self._retry_used})
            self._toast("已停止监控", "info")
        cfg["watch_on"] = on
        save_cfg(cfg)
        self._sync_state_labels()

    def _tick_watch(self):
        logd = find_log_dir(self.cfg.get("log_path", ""))
        path = latest_log_file(logd)
        if not path:
            return
        if path != self._tail_path:
            self._tail_path = path
            self._tail_pos = 0
            self._append_log("[监控] 切换到日志 {}".format(os.path.basename(path)))
        try:
            size = os.path.getsize(path)
        except Exception:
            return
        if size < self._tail_pos:
            self._tail_pos = 0
        if size == self._tail_pos:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                f.seek(self._tail_pos)
                chunk = f.read()
                self._tail_pos = f.tell()
        except Exception:
            return
        for line in chunk.splitlines():
            # 记下最近一次「切换账号」，失败推送时用它当前账号提示
            try:
                _m = ACC_HINT_RE.search(line)
                if _m:
                    self._account_hint = str(_m.group(1) or "").strip()
            except Exception:
                pass
            hit = classify_line(line)
            if not hit:
                continue
            label, safe = hit
            self._on_fail(label, safe, line)

    def _on_fail(self, label, safe, raw=""):
        now = time.time()
        # 长时间无失败即视为新一轮：重置重试额度
        if now - self._last_fail_ts > 300:
            if self._retry_used:
                self._append_log("[重试] 已 {} 秒无失败，重试额度重置".format(
                    int(now - self._last_fail_ts) if self._last_fail_ts else 0))
            self._retry_used = 0
        self._last_fail_ts = now
        # 同一失败 60 秒内只记一次，避免一条链路上同一异常刷屏
        if now - self._fail_seen.get(label, 0) < 60:
            self._append_log("[失败] {} 已在 60 秒内记录过，本次去重".format(label))
            return
        self._fail_seen[label] = now

        # 手机通知：BetterGI 日志异常（同一标签已按 60 秒去重）
        # 「BetterGI 异常只发我自己」默认开：account_key 留空 → 固定走默认 Profile，
        # 避免启发式归属把内部异常误推给别人；关掉后才按日志里的账号去匹配绑定。
        _hint = str(getattr(self, "_account_hint", "") or "")
        _self_only = True
        try:
            from notify import store as _nstore
            _self_only = bool(_nstore.load().get("bg_fail_self_only", True))
        except Exception:
            pass
        _emit_phone("bg.fail",
                    _hint or "后台进程",
                    "异常", str(label or ""),
                    "" if (_self_only or not _hint) else _hint)

        self._fail_count += 1
        self._append_log("[失败] {}　可安全重试={}".format(label, "是" if safe else "否"))
        append_record({"type": "fail", "label": label, "safe": bool(safe),
                       "log": os.path.basename(self._tail_path or ""),
                       "raw": (raw or "")[:180]})
        self._load_records()
        if self.cfg.get("notify_on"):
            self._notify("桌面分身：BetterGI 出现失败「{}」".format(label))

        if self.cfg.get("safe_only") and not safe:
            self._append_log("[重试] 判定为不可安全重放环节，只记录不自动重跑")
            append_record({"type": "retry", "result": "skipped", "label": label,
                           "reason": "safe_only 且环节不可安全重放"})
            return
        mx = int(self.cfg.get("retry_max", 2))
        if self._retry_used >= mx:
            self._append_log("[重试] 已达上限 {}/{}，停止重试".format(self._retry_used, mx))
            append_record({"type": "retry", "result": "exhausted", "label": label})
            if self.cfg.get("notify_on"):
                self._notify("桌面分身：重试已达上限，请人工处理（{}）".format(label))
            self._sync_state_labels()
            return
        delay = int(self.cfg.get("retry_delay", 20))
        now = time.time()
        if now - self._last_retry_ts < delay:
            left = int(delay - (now - self._last_retry_ts))
            self._append_log("[重试] 上一次重试将在 {} 秒后执行，本次不重复排队".format(left))
            append_record({"type": "retry", "result": "cooling", "label": label})
            return
        self._last_retry_ts = now
        self._retry_used += 1
        self._sync_state_labels()
        self._append_log("[重试] {} 秒后执行第 {}/{} 次重试".format(delay, self._retry_used, mx))
        QTimer.singleShot(delay * 1000, lambda: self._do_retry(label))

    def _do_retry(self, label=""):
        if not self.cfg.get("watch_on"):
            self._append_log("[重试] 监控已停止，取消本次重试")
            return
        if not self.cfg.get("auto_restart"):
            self._append_log("[重试] 未开启「失败自动重启」，只记录")
            append_record({"type": "retry", "result": "manual", "label": label})
            return
        ap = app_paths()
        exe = ap.get("bettergi", "")
        if not exe or not os.path.isfile(exe):
            self._append_log("[重试] 未找到 BetterGI.exe，无法重启")
            append_record({"type": "retry", "result": "error", "reason": "未找到 BetterGI.exe"})
            return
        base = os.path.basename(exe)
        if _proc_running(base):
            self._append_log("[重试] BetterGI 进程仍在运行，跳过重启（避免双实例冲突）")
            append_record({"type": "retry", "result": "skip", "reason": "进程仍在运行"})
            return
        try:
            subprocess.Popen([exe], cwd=os.path.dirname(exe))
            self._append_log("[重试] 已重新启动 BetterGI")
            append_record({"type": "retry", "result": "started", "label": label})
            try:
                from notify import emit as _emit_retry
                _emit_retry("bg.retry", account=str(label or "桌面分身"),
                            detail="异常后已自动重启 BetterGI（第 {} 次）"
                                   .format(self._retry_used))
            except Exception:
                pass
            if self.cfg.get("notify_on"):
                self._notify("桌面分身：已自动重启 BetterGI（第 {} 次）".format(self._retry_used))
        except Exception as e:
            self._append_log("[重试] 启动失败：{}".format(e))
            append_record({"type": "retry", "result": "error", "reason": str(e)})

    def _notify(self, text):
        """推送通知：优先用宿主注入的托盘通道，其次尝试主程序模块里的托盘方法。"""
        fn = getattr(self, "_notifier", None)
        if callable(fn):
            try:
                if fn(text):
                    return True
            except Exception:
                pass
        done = False
        mod = _main_module()
        cands = []
        if mod is not None:
            cands.append(mod)
            for attr in ("_MAIN_WINDOW", "MAIN_WINDOW", "_MW", "mw"):
                obj = getattr(mod, attr, None)
                if obj is not None:
                    cands.append(obj)
        for obj in cands:
            for name in ("_tray_notify", "_tray_msg", "_show_tray_message", "tray_message",
                         "_tray_tip", "show_message"):
                fn = getattr(obj, name, None)
                if callable(fn):
                    try:
                        fn(text)
                        done = True
                        break
                    except Exception:
                        continue
            if done:
                break
        if not done:
            self._append_log("[通知] 未找到托盘通知接口，仅记录：{}".format(text))
        return done

    # ---------------- 定时器 ----------------
    def _tick(self):
        # 画面嵌入轮询
        attach = None
        try:
            attach = self.host.poll_attach()
        except Exception:
            pass
        if attach == "dropped":
            # 已连上之后掉线（子会话被注销 / 被别人接管）：只收掉控件，
            # 千万别清凭据——凭据是对的，清了下次还得重输
            self._append_log("[画面] 画面已断开")
            self.host.disconnect()
            self.refresh_ph()
            self._toast("分身画面已断开", "warn")
        elif attach == "exited":
            if getattr(self.host, "_ax", None) is not None:
                # 内嵌控件连不上：把失败的控件收掉，再按 BetterGI 的做法清掉
                # 已保存凭据（多半是账户密码不对），避免一直用错密码重试
                self._append_log("[画面] 画面连接失败（{}）".format(self.host._msg))
                self.host.disconnect()
                self.refresh_ph()
                self._maybe_clear_bad_cred(None)
            else:
                self._after_connect_exited()
        # 启动会话校验
        if self._verify_queue:
            now = time.time()
            for item in list(self._verify_queue):
                if now < item["at"]:
                    continue
                self._verify_queue.remove(item)
                self._verify_launch(item)
        # 日志监控
        if self.cfg.get("watch_on"):
            try:
                self._tick_watch()
            except Exception as e:
                self._append_log("[监控] 读取异常：{}".format(e))
        # 状态栏轻刷新
        self._refresh_hero()
        if not self.timer.isActive():
            self.timer.start()

    def _verify_launch(self, item):
        name, path, sid = item["app"], item["path"], item["sid"]
        base = os.path.basename(path)
        pid = item.get("pid") or 0
        _src_self = "main.py" in str(item.get("args") or "")
        if not pid and _src_self:
            # 源码态投递的是解释器 + main.py，进程名不可区分，只能按脚本命令行找；
            # 也绝不能回退成"按进程名找"，那会命中本体自己的解释器而误报跑错会话。
            _pids = _child_main_py_pids(sid)
            if not _pids and not item.get("retried"):
                # 计划任务拉起解释器比 exe 稍慢，3 秒可能还没到位，补一次再判
                _it = dict(item)
                _it["retried"] = True
                _it["at"] = time.time() + 4.0
                self._verify_queue.append(_it)
                return
            pid = _pids[0] if _pids else 0
        if not pid and not _src_self:
            pid = _pid_of_name(base)
        if not pid:
            self._append_log("[启动] 未找到 {} 进程，无法校验会话".format(name))
            append_record({"type": "launch", "app": name, "result": "no_process"})
            return
        real = session_id_of_pid(pid)
        ok = (real == sid)
        append_record({"type": "launch", "app": name, "pid": pid, "session": real,
                       "expect": sid, "ok": ok})
        if ok:
            self._toast("{} 已进入分身会话 {}".format(name, sid), "ok")
            self._append_log("[启动] {} 已进入分身会话 {}".format(name, sid))
        else:
            self._toast(
                "{} 实际运行在会话 {}，不是分身会话 {}。该启动方式无法进入分身，"
                "请改用分身画面内手动启动".format(name, real, sid), "err")
            self._append_log("[启动] {} 落在会话 {}，期望 {}（失败）".format(name, real, sid))

    # ---------------- 记录展示 ----------------
    def _load_records(self):
        recs = load_records(60)
        self._rec_buf = recs
        lines = []
        for r in recs:
            lines.append(_fmt_record(r))
        self.tx_rec.setPlainText("\n".join(lines) if lines else "暂无记录")
        self.lb_rec_sum.setText("共 {} 条".format(len(recs)))

    def _append_log(self, text):
        ts = time.strftime("%H:%M:%S")
        self._log_buf.append("[{}] {}".format(ts, text))
        if len(self._log_buf) > 400:
            self._log_buf = self._log_buf[-400:]
        self.tx_log.setPlainText("\n".join(self._log_buf))
        sb = self.tx_log.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _export_records(self):
        recs = load_records(1000)
        if not recs:
            self._toast("没有可导出的记录", "err")
            return
        _mkdirs(_RECORD_DIR)
        path = os.path.join(_RECORD_DIR, "records_{}.md".format(
            time.strftime("%Y%m%d_%H%M%S")))
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("# 桌面分身运行记录\n\n")
                f.write("- 导出时间：{}\n".format(time.strftime("%Y-%m-%d %H:%M:%S")))
                f.write("- 记录条数：{}\n\n".format(len(recs)))
                f.write("| 时间 | 类型 | 摘要 |\n| --- | --- | --- |\n")
                for r in recs[::-1]:
                    f.write("| {} | {} | {} |\n".format(
                        r.get("ts", ""), r.get("type", ""), _fmt_record(r)))
            self._toast("已导出：{}".format(path), "ok")
            self._last_export = path
        except Exception as e:
            self._toast("导出失败：{}".format(e), "err")

    def _clear_records(self):
        self._ask_inline("清空运行记录（仅清空本页记录，不影响游戏与 BetterGI）",
                         self._do_clear_records)

    def _do_clear_records(self):
        try:
            _mkdirs(_RECORD_DIR)
            with open(_RECORD_PATH, "w", encoding="utf-8") as f:
                f.write("")
        except Exception:
            pass
        self._rec_buf = []
        self.tx_rec.setPlainText("暂无记录")
        self.lb_rec_sum.setText("共 0 条")
        self._toast("运行记录已清空", "ok")


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _proc_running(exe_name: str) -> bool:
    if not exe_name:
        return False
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq {}".format(exe_name), "/NH"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                           creationflags=0x08000000)
        return exe_name.lower() in (r.stdout or "").lower()
    except Exception:
        return False


def _pid_of_name(exe_name: str) -> int:
    if not exe_name:
        return 0
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq {}".format(exe_name),
                            "/FO", "CSV", "/NH"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                           creationflags=0x08000000)
        for line in (r.stdout or "").splitlines():
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    except Exception:
        pass
    return 0


def _fmt_record(r: dict) -> str:
    """把一条记录渲染成单行文本。

    记录来自 records.jsonl，可能是旧版本或手工改过的内容；任何字段都可能
    缺失、类型不对乃至不可 JSON 序列化。这里必须永不抛异常，否则页面
    __init__ 里的 _load_records 会整体失败、整页打不开。
    """
    try:
        return _fmt_record_inner(r if isinstance(r, dict) else {"type": str(r)})
    except Exception:
        try:
            return "{} {}".format(r.get("ts", "") if isinstance(r, dict) else "",
                                  json.dumps(r, ensure_ascii=False, default=str)[:120])
        except Exception:
            return "(无法解析的记录)"


def _fmt_record_inner(r: dict) -> str:
    t = r.get("type", "")
    ts = r.get("ts", "")
    if t == "fail":
        return "{} 失败　{}　安全重试={}".format(ts, r.get("label", ""),
                                          "是" if r.get("safe") else "否")
    if t == "retry":
        return "{} 重试　{}　{}".format(ts, r.get("result", ""),
                                     r.get("reason", "") or r.get("label", ""))
    if t == "launch":
        if "session" in r:
            return "{} 启动 {}　会话 {}（期望 {}）{}".format(
                ts, r.get("app", ""), r.get("session"), r.get("expect", ""),
                "成功" if r.get("ok") else "未进入分身")
        return "{} 启动 {}　{}".format(ts, r.get("app", ""), r.get("result", "") or r.get("msg", ""))
    if t == "launch_task":
        return "{} 计划任务启动 {}　{}".format(ts, r.get("app", ""),
                                        "成功" if r.get("ok") else ("失败：" + str(r.get("msg", ""))))
    if t == "session":
        return "{} 子会话{}　{}".format(ts, "启用" if r.get("enable") else "关闭",
                                   "成功" if r.get("ok") else ("失败：" + str(r.get("err", ""))))
    if t == "logoff":
        return "{} 注销会话 {}　{}".format(ts, r.get("sid", ""),
                                     "成功" if r.get("ok") else ("失败：" + str(r.get("err", ""))))
    if t == "screen":
        return "{} 画面 {}　{}".format(ts, r.get("action", ""),
                                   r.get("msg", "") or ("成功" if r.get("ok") else "失败"))
    if t == "fix":
        return "{} 修复 {}　{}".format(ts, r.get("action", ""),
                                   "成功" if r.get("ok") else ("失败：" + str(r.get("err", ""))))
    if t == "watch":
        return "{} 监控 {}　{}".format(ts, r.get("action", ""), r.get("log_dir", "") or "")
    return "{} {}　{}".format(ts, t, json.dumps(r, ensure_ascii=False)[:120])


# ---------------------------------------------------------------------------
# 工厂函数（主程序按契约调用）
# ---------------------------------------------------------------------------
def create_page(parent=None):
    try:
        page = DesktopSessionPage(parent)
        # 主程序切主题时如果会回调，可复用 refresh_theme
        return page
    except Exception as e:  # pragma: no cover
        import traceback
        traceback.print_exc()
        w = QWidget(parent)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(16, 16, 16, 16)
        lb = QLabel("桌面分身页加载失败：{}".format(e), w)
        lb.setWordWrap(True)
        lay.addWidget(lb)
        return w
