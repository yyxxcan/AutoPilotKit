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
import threading
import time

from PySide6.QtCore import (QAbstractNativeEventFilter, QPoint, QRectF, Qt,
                            QTimer, Signal)
from PySide6.QtGui import (QColor, QFontMetrics, QKeySequence, QPainter,
                           QPalette, QPen, QShortcut)
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QPlainTextEdit, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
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
    # 画面
    "session_w": 1920,             # 分身桌面宽
    "session_h": 1080,             # 分身桌面高
    "embed_screen": True,          # 尝试把 mstsc 窗口嵌入本页
    "embed_layered": True,         # 嵌入时给子窗口补分层合成（治重影；画面全黑可关）
    "screen_scale": 0.6,           # 嵌入画面缩放比例（0.4~1.0）
    "auto_login": True,            # 有已保存凭据时用免密 .rdp 连接（不弹登录框）
    "win_16_9": True,              # 浮窗态强制 16:9，画面不被拉伸
    "fit_mode": True,              # 嵌入画面按宿主等比适配
    "keep_session": True,          # 点「断开画面」只隐藏窗口，不掐断分身会话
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

# 使用前提与限制：来自 BetterGI 桌面分身说明页与 AUTO-MAS 桌面分身文档
_NOTES = [
    "需要 Windows 8 / Windows Server 2012 及以上非家庭版；一个系统只能启用一个桌面分身，原神也只能开一个实例。",
    "首次连接分身需输入 Windows 账户密码（PIN / 指纹 / 人脸不可用）；在「登录凭据」区保存账户密码后会自动生成免密 .rdp，点「打开画面」不再弹登录框；连接失败会自动清除已保存凭据（与 BetterGI 行为一致）。Ctrl+Shift+P 可快速跳到密码框。",
    "分身内的软件不能以管理员权限运行，需单独提权；本页启动走计划任务（最高权限 / 交互令牌）完成提权。",
    "远程桌面默认是关闭的：需开启「远程桌面」并保证 TermService 运行，本页环境自检可一键修复。",
    "Chrome、米哈游启动器等单实例程序只能在一个桌面运行，分身与主桌面会互相抢占。",
    "分身内不支持重启或关机，需先关闭分身再执行关机 / 重启。",
    "BetterGI 在分身内运行前后都得关闭「接管更新」，否则分身内更新会失败。",
    "自动重试只覆盖可安全重放的环节（切号、领奖、买树脂等）；战斗与树脂消耗类失败只标记不重跑，避免重复消耗与重复领奖。",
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
    """当前子会话（分身）会话号，0 表示没有。

    故意不调 wtsapi32!WTSGetChildSessionId：该导出在非 RDP 服务宿主的普通
    进程里，同一进程内第二次调用会直接把进程打成 access violation
    （Win10 19045 实测，1 秒轮询到第 2 次即崩，try/except 抓不住）。
    改用会话枚举判定：控制台会话处于 Active（人坐在本机）时，多出来的
    Active 且名为 RDP-Tcp#N 的会话就是分身会话；远程登录场景 console 会变
    Disconnected，此时不判定，避免把远程会话误认成分身。
    """
    if _WTSAPI32 is None:
        return 0
    try:
        cur = console_session_id()
        console_active = False
        cand = []
        for s in _wts_enum_sessions():
            sid = int(s.get("id", -1))
            name = str(s.get("name", "") or "")
            state = str(s.get("state", "") or "")
            if sid == cur and name == "Console":
                console_active = (state == "Active")
                continue
            if state != "Active" or sid in (0, cur):
                continue
            if name in ("Console", "Services"):
                continue
            cand.append(sid)
        if not console_active or not cand:
            return 0
        return int(min(cand))
    except Exception:
        return 0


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
        r = subprocess.run(["sc", "query", name], capture_output=True, text=True,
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
        _WTSAPI32.WTSEnumerateSessionsW
    except AttributeError:
        return {"status": "fail", "value": "系统未导出子会话 API",
                "detail": "需 Windows 8 / Server 2012 及以上版本"}
    ok, v = reg_get(winreg.HKEY_LOCAL_MACHINE, _TS_REG, "fEnableChildSessions")
    sid = wts_child_session_id()
    if isinstance(v, int) and v == 1:
        return {"status": "ok",
                "value": "子会话已启用（当前子会话号 {}）".format(sid or "无"),
                "detail": "fEnableChildSessions=1，会话按 WTS 会话表枚举判定"}
    if sid:
        return {"status": "ok", "value": "子会话已存在（会话号 {}）".format(sid),
                "detail": "由 WTS 会话表枚举得到，未使用会崩的 WTSGetChildSessionId"}
    return {"status": "warn", "value": "子会话未启用",
            "detail": "需点击「启用桌面分身」写入 fEnableChildSessions=1（需管理员）",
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
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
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
            fg = QColor(t["C_TEXT"] if enabled else t["C_DIS_T"])
            border = None
        elif self._kind == "danger":
            bg = QColor(t["C_DEL"] if enabled else t["C_DIS_BG"])
            fg = QColor("#FFFFFF" if enabled else t["C_DIS_T"])
            border = None
        else:
            bg = QColor(t["C_BTN_H"] if enabled else t["C_DIS_BG"])
            fg = QColor(t["C_TEXT"] if enabled else t["C_DIS_T"])
            border = QColor(128, 128, 128, 90)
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
        bg = QColor(t["C_EDIT"] if on else t["C_INPUT"])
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
    """桌面分身页专用滚动区：滚动只整块重绘，禁止位图位移残留。

    分层透明主窗口（DWM 合成）下，QAbstractScrollArea 的 scrollContentsBy
    走的是位图位移，位移结果不被合成器接受，旧帧留在屏上不擦除。滚动几次后
    同一行控件就会在纵向以固定间距重复出现，看起来像“一堆打开画面按钮”、
    并且“内容滚不动”。这里在父类位移之后强制把 viewport 与承载内容整块
    重绘，保证任何时刻屏上只有一帧有效内容。
    """

    def scrollContentsBy(self, dx, dy):
        super().scrollContentsBy(dx, dy)
        w = self.widget()
        if w is not None:
            w.update()
        self.viewport().update()

    def wheelEvent(self, e):
        super().wheelEvent(e)
        self.viewport().update()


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
        p.setPen(QPen(QColor(128, 128, 128, 90), 1))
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


def set_input_capture(on: bool) -> tuple:
    """开关输入捕获：返回 (ok, 提示)。

    开启后子会话会接管键鼠（鼠标点在分身里有效），关闭后键鼠回主桌面。
    """
    hwnd = _find_input_capture()
    if not hwnd:
        return False, "未找到输入捕获窗口（分身未连接或无此窗口）"
    try:
        _USER32.EnableWindow(hwnd, bool(on))
        return True, "输入捕获已{}".format("开启" if on else "关闭")
    except Exception as e:
        return False, "切换输入捕获失败：{}".format(e)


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


class _ScreenHost(QWidget):
    """画面区：未连接时画提示，连接后托管 mstsc 窗口。"""

    def __init__(self, page, parent=None):
        super().__init__(parent)
        self._page = page
        self._hwnd = 0
        self._proc = None
        self._state = "idle"  # idle / starting / live / detached
        self._msg = "未连接"
        self._floating = False   # 是否已解绑为独立浮窗
        self._topmost = False
        self._before = set()
        self._embed = True
        self._deadline = 0.0
        self.setMinimumHeight(300)
        # 重影修复：宿主必须是**不透明**原生窗口。父链（主窗口）是分层透明
        # 窗口，宿主再透明会让 DWM 把新帧叠在旧帧上，画面看上去像画了两遍。
        self.setAttribute(Qt.WA_NativeWindow, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setAutoFillBackground(True)
        self._apply_host_bg()

    def _apply_host_bg(self):
        t = _tk()
        p = self.palette()
        p.setColor(QPalette.Window, QColor(t["C_DIS_BG"]))
        self.setPalette(p)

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

    def poll_attach(self):
        """由页面定时器调用：等待 mstsc 窗口出现并尝试嵌入。"""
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

        重影修复要点（父窗口是 WA_TranslucentBackground 分层窗口）：
          1. 先隐藏再改父级与样式，避免窗口带着旧屏幕坐标闪一帧；
          2. 改完样式必须带 SWP_FRAMECHANGED，否则新尺寸/边框不生效；
          3. 给子窗口补 WS_EX_LAYERED + SetLayeredWindowAttributes(全不透明)，
             让它和分层父窗口走进同一条 DWM 合成路径，避免旧帧残留叠加；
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
                if bool(load_cfg().get("embed_layered", True)):
                    ex = _USER32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
                    _USER32.SetWindowLongW(hwnd, _GWL_EXSTYLE, ex | _WS_EX_LAYERED)
                    _USER32.SetLayeredWindowAttributes(hwnd, 0, 255, _LWA_ALPHA)
            except Exception:
                pass
            _USER32.SetWindowPos(hwnd, 0, 0, 0, max(1, self.width()),
                                 max(1, self.height()),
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
        page = self.parent()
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

    def _sync_geometry(self):
        if self._hwnd:
            try:
                _USER32.MoveWindow(self._hwnd, 0, 0, max(1, self.width()),
                                   max(1, self.height()), True)
                self._repaint_child(self._hwnd)
            except Exception:
                pass

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._sync_geometry()

    # ---------- 窗口姿态：浮窗 / 置顶 / 小窗 / 还原 / 最大化 / 16:9 ----------
    @property
    def hwnd(self) -> int:
        """当前托管的 mstsc 窗口句柄（未连接返回 0）。"""
        h = int(getattr(self, "_hwnd", 0) or 0)
        try:
            if h and _USER32.IsWindow(h):
                return h
        except Exception:
            pass
        return h if h else 0

    def toggle_float(self) -> tuple:
        """嵌入 ↔ 独立浮窗互转。返回 (ok, 提示, 是否浮窗)。"""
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
                _USER32.SetWindowPos(hwnd, 0, 120, 120, 960, 540,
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
            _USER32.SetWindowPos(hwnd, 0, 0, 0, int(w), int(h), _SWP_NOMOVE |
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
        """断开：先解绑再关窗口。"""
        closed = False
        if self._hwnd:
            try:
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
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        p.setPen(QPen(QColor(128, 128, 128, 90), 1))
        p.setBrush(QColor(t["C_DIS_BG"]))
        p.drawRoundedRect(r, 6, 6)
        if self._state == "live":
            return
        p.setPen(QColor(t["C_HINT"]))
        f = self.font()
        f.setPixelSize(12)
        p.setFont(f)
        p.drawText(self.rect(), Qt.AlignCenter, self._msg)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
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
        self._probe = []
        self._env_rows = {}
        self._tail_path = ""
        self._tail_pos = 0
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
        # 滚动残影修复：滚动区与 viewport 必须真正不透明自绘。
        # WA_StyledBackground=True 在没有 QSS 的页面上背景根本不画（等于透明），
        # 会被分层主窗口当半透明处理，滚动后旧帧不擦除、同几行控件反复叠印。
        self.scroll.setAttribute(Qt.WA_StyledBackground, False)
        self.scroll.setAutoFillBackground(True)
        self.scroll.viewport().setAttribute(Qt.WA_StyledBackground, False)
        self.scroll.viewport().setAutoFillBackground(True)
        root.addWidget(self.scroll, 1)

        self.content = QWidget()
        self.content.setAutoFillBackground(True)
        self.v = QVBoxLayout(self.content)
        self.v.setContentsMargins(16, 14, 16, 16)
        self.v.setSpacing(11)
        self.scroll.setWidget(self.content)

        self._build_head()
        self._build_env()
        self._build_ctrl()
        self._build_cred()
        self._build_screen()
        self._build_notes()
        self._build_watch()
        self._build_records()
        self._build_log()
        self.v.addStretch(1)
        self._apply_bg_palette()
        self._refresh_cred_state()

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

    # ---------------- 构建：环境自检 ----------------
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
        lay.addWidget(_Label("需管理员权限", size=10, color_key="C_HINT"))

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

        self.lb_ctrl = _Label(
            "说明：分身是独立 Windows 子会话，原神与 BetterGI 在分身里运行，主桌面可继续"
            "正常使用键盘鼠标。同一台机器只能启用一个分身，原神也只能开一份。",
            size=10, color_key="C_HINT", wrap=True)
        bl.addWidget(self.lb_ctrl)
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

        bl.addWidget(_Label(
            "密码同时写入 Windows 凭据管理器（{}）与本地 .rdp（用当前账户 DPAPI 加密），"
            "只有同一 Windows 账户才能解开；本页不会显示或回传密码明文。"
            "快捷键 Ctrl+Shift+P 可直接跳到密码框。".format(_CRED_NAME),
            size=10, color_key="C_HINT", wrap=True))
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
        self.sw_embed = _Switch(bool(self.cfg.get("embed_screen")))
        self.sw_embed.toggled.connect(self._on_embed_changed)
        lay.addWidget(_Label("嵌入本页", size=11))
        lay.addWidget(self.sw_embed)

        # 分身桌面分辨率：决定 mstsc 会话的桌面尺寸，影响游戏窗口
        self.btn_res = _Btn(self._res_text(), kind="plain", pad_x=10)
        # 固定宽度：分辨率文本在 1920×1080 / 2560×1440 之间切换时，
        # 按钮若按文本自适应宽度，同行后续控件会跟着左右跳动
        self.btn_res.setFixedWidth(96)
        self.btn_res.setToolTip("分身桌面分辨率，下次连接画面生效")
        self.btn_res.clicked.connect(self._cycle_res)
        lay.addWidget(_Label("分辨率", size=11))
        lay.addWidget(self.btn_res)

        # 输入捕获：开启后键鼠落在分身，关闭后回主桌面
        self.btn_cap = _Btn("开启输入捕获", kind="plain", pad_x=10)
        self.btn_cap.setToolTip("BetterGI 的 Input Capture Window：开启后键鼠输入进分身")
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

        # ---- 第 3 行：画面窗口姿态（嵌入 ↔ 独立浮窗） ----
        lay = self._row(bl, spacing=8)
        lay.addWidget(_Label("画面窗口", size=11))
        self.btn_float = _Btn("切到浮窗", kind="plain", pad_x=10)
        self.btn_float.setToolTip("把分身画面从本页解绑成独立窗口，用于置顶/小窗挂机")
        self.btn_float.clicked.connect(self._toggle_float)
        lay.addWidget(self.btn_float)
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
        self.lb_exe = _Label("未选择程序", size=10, color_key="C_HINT")
        lay.addWidget(self.lb_exe)
        lay.addStretch(1)
        self.sw_hide = _Switch(True)
        lay.addWidget(_Label("断开时只隐藏不关会话", size=10, color_key="C_HINT"))
        lay.addWidget(self.sw_hide)

        self.host = _ScreenHost(self)
        bl.addWidget(self.host, 1)
        self.v.addWidget(self.card_screen, 1)
        self._apply_host_height()

    # ---------------- 构建：使用前提 ----------------
    def _build_notes(self):
        self.card_notes = _Card("使用前提与限制（BetterGI / AUTO-MAS 官方已确认项）")
        bl = self.card_notes.body_layout
        for text in _NOTES:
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

        bl.addWidget(_Label(
            "判定依据为本机 BetterGI 真实日志信号（地图追踪错误、越界异常、截图失败等），"
            "已排除「战斗操作中断：取消自动任务」「一条龙和配置组任务结束」等噪声。"
            "安全环节指切号、领奖励、买树脂等可重复执行且不重复消耗的动作；"
            "战斗与树脂消耗类失败只记录，不自动重跑。",
            size=10, color_key="C_HINT", wrap=True))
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
        f = w.font()
        f.setPixelSize(11)
        w.setFont(f)
        w.setAutoFillBackground(True)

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
        _TK_CACHE["tokens"] = None
        t = _tk()
        for lb in self.findChildren(_Label):
            lb._apply()
        self._style_edit(self.tx_rec)
        self._style_edit(self.tx_log)
        bg = QColor(t["C_MAIN"])
        p = self.palette()
        p.setColor(QPalette.Window, bg)
        self.setPalette(p)
        self._apply_bg_palette()
        for w in self.findChildren(QWidget):
            w.update()
        self._sync_state_labels()

    def _sync_state_labels(self):
        cfg = self.cfg
        self.lb_sid.setText("当前会话 {} / 子会话 {}".format(
            current_session_id(), wts_child_session_id() or "无"))
        self.lb_retry_used.setText("本轮已重试 {}/{}".format(
            self._retry_used, int(cfg.get("retry_max", 2))))

    # ---------------- 配置小工具 ----------------
    def _set_cfg(self, key, value, save=True):
        self.cfg[key] = value
        if save:
            save_cfg(self.cfg)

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

    # ---------------- 宿主注入 ----------------
    def set_notifier(self, fn):
        """主程序注入托盘通知通道：fn(text) -> bool。"""
        self._notifier = fn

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
        if getattr(self, "_cap_on", False):
            try:
                set_input_capture(False)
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
        for _name in ("timer", "mouse_timer"):
            try:
                getattr(self, _name).stop()
            except Exception:
                pass
        super().closeEvent(e)

    # ---------------- 环境检测 ----------------
    def _do_probe(self):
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
            self._toast("开启远程桌面需要管理员权限，请以管理员身份运行本程序后重试", "err")
            return
        ok, err = reg_set_dword(_TS_REG, "fDenyTSConnections", 0)
        append_record({"type": "fix", "action": "enable_rdp", "ok": ok, "err": err})
        if ok:
            self._toast("已开启远程桌面（fDenyTSConnections=0），立即重新检测", "ok")
            QTimer.singleShot(300, self._do_probe)
        else:
            self._toast("开启远程桌面失败：{}".format(err), "err")

    def _start_termservice(self):
        if not is_admin():
            self._toast("启动服务需要管理员权限，请以管理员身份运行本程序后重试", "err")
            return
        try:
            r = subprocess.run(["net", "start", "TermService"], capture_output=True,
                               text=True, timeout=20, creationflags=0x08000000)
            ok = r.returncode == 0
            err = "" if ok else (r.stderr or r.stdout or "").strip()
        except Exception as e:
            ok, err = False, str(e)
        append_record({"type": "fix", "action": "start_termservice", "ok": ok, "err": err})
        self._toast("已启动 TermService" if ok else "启动失败：{}".format(err),
                    "ok" if ok else "err")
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
                "启用桌面分身会写入 HKLM\\{} 的 fEnableChildSessions=1（需管理员，可随时关闭）"
                .format(_TS_REG), lambda: self._apply_session(True))
        else:
            sid = wts_child_session_id()
            self._ask_inline(
                "关闭桌面分身会注销子会话{}，分身里未保存的工作会丢失".format(
                    "（会话 {}）".format(sid) if sid else ""),
                lambda: self._apply_session(False))

    def _apply_session(self, on: bool):
        if not is_admin():
            self._toast("修改子会话需要管理员权限，请以管理员身份运行本程序", "err")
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
            self._toast("当前没有可注销的分身会话", "err")
            return
        self._ask_inline("注销分身会话 {}，其中运行的游戏与工具会被强制结束".format(sid),
                         lambda: self._do_logoff(sid))

    def _do_logoff(self, sid):
        ok, err = wts_logoff_session(sid)
        append_record({"type": "logoff", "sid": sid, "ok": ok, "err": err})
        if ok:
            self.host.disconnect()
            self._toast("已注销分身会话 {}".format(sid), "ok")
        else:
            self._toast("注销失败：{}".format(err), "err")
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

    def _open_screen(self):
        if wts_child_session_id() == 0 and not self.cfg.get("session_on"):
            self._toast("尚未启用桌面分身，画面无法连接。请先打开「启用子会话」", "err")
            return
        port = self._rdp_port()
        embed = bool(self.cfg.get("embed_screen", True))
        w = int(self.cfg.get("session_w", 1920) or 1920)
        h = int(self.cfg.get("session_h", 1080) or 1080)
        rdp_file = self._prepare_rdp_file(port, w, h)
        ok, msg = self.host.connect_rdp(port, w, h, embed, rdp_file=rdp_file)
        self._toast(msg, "ok" if ok else "err")
        append_record({"type": "screen", "action": "connect", "port": port,
                       "ok": ok, "msg": msg, "autologin": bool(rdp_file)})

    def _close_screen(self):
        if self._cap_on:
            # 断开前先把键鼠交回主桌面，否则输入会落在一个已断开的会话里
            ok, msg = set_input_capture(False)
            if ok:
                self._cap_on = False
                self.btn_cap.setText("开启输入捕获")
            append_record({"type": "input", "action": "release", "ok": ok, "msg": msg})
        _c, msg = self.host.disconnect()
        self._toast(msg, "ok")
        append_record({"type": "screen", "action": "disconnect"})

    def _on_embed_changed(self, v):
        self._set_cfg("embed_screen", bool(v))
        self._toast("嵌入方式已{}，下次连接生效".format("开启" if v else "关闭"), "info")

    # ---- 分辨率 ----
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

    # ---- 输入捕获 ----
    def _toggle_capture(self):
        target = not bool(self._cap_on)
        ok, msg = set_input_capture(target)
        if ok:
            self._cap_on = target
            self.btn_cap.setText("关闭输入捕获" if target else "开启输入捕获")
        self._toast(msg, "ok" if ok else "warn")
        append_record({"type": "input", "action": "capture", "on": target, "ok": ok, "msg": msg})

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
        self._toast("分身登录失败（返回码 {}），已自动清除已保存凭据，请核对账户密码后重新保存"
                    .format(proc_code), "warn")

    # ---------------- 游戏鼠标 ----------------
    def _screen_rect(self):
        """画面区在屏幕上的物理像素矩形，供光标转发定位。

        Qt 坐标是设备无关的，而 SetCursorPos / GetCursorPos 在 DPI 感知进程里
        是物理像素，所以这里要乘 devicePixelRatio；两者必须同单位，否则光标
        会跑偏。
        """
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
                self._toast("请先打开画面，等嵌入完成后游戏鼠标才有可转发的窗口", "err")
                return
            if not self.cfg.get("embed_screen", True) or getattr(self.host, "_floating", False):
                self._toast("游戏鼠标只在「嵌入本页」时生效，请先嵌回本页", "err")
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
        """按屏幕高度与缩放比例给嵌入画面一个合理高度（16:9 才有足够像素）。"""
        try:
            win = self.window()
            scr = win.screen() if win else QApplication.primaryScreen()
            base = int(scr.availableGeometry().height() if scr else 900)
        except Exception:
            base = 900
        hmax = max(260, int(base * 0.60 * max(0.4, min(1.6, self._scale))))
        try:
            if getattr(self.host, "_floating", False):
                self.host.setMinimumHeight(150)
                self.host.setMaximumHeight(230)
            else:
                self.host.setMinimumHeight(260)
                self.host.setMaximumHeight(hmax)
        except Exception:
            pass

    def _step_scale(self, d):
        self._scale = max(0.3, min(1.5, round(self._scale + d, 2)))
        self._set_cfg("screen_scale", self._scale)
        self.lb_scale.setText("{:.0f}%".format(self._scale * 100))
        self._apply_host_height()
        self._fix_ratio()

    def _on_fit_changed(self, v):
        self._set_cfg("fit_mode", bool(v))
        self._fix_ratio()

    def _on_ratio_changed(self, v):
        self._win_16_9 = bool(v)
        self._set_cfg("win_16_9", self._win_16_9)
        if self._win_16_9:
            self._fix_ratio()
        self._toast("16:9 锁定已{}".format("开启" if v else "关闭"), "info")

    def _fix_ratio(self):
        """16:9 纠偏只在独立浮窗态做：嵌入态的尺寸由宿主布局决定，硬改会和
        resizeEvent 里的 MoveWindow 打架。"""
        if not self._win_16_9:
            return
        if not getattr(self.host, "_floating", False):
            return
        ok, msg = self.host.fix_ratio()
        if ok and msg:
            self.lb_win.setText(msg)

    def _toggle_float(self):
        ok, msg, floating = self.host.toggle_float()
        self.btn_float.setText("嵌回本页" if floating else "切到浮窗")
        self.lb_win.setText("画面：{}".format("独立浮窗" if floating else "嵌入本页"))
        if floating and self._mouse_armed:
            # 浮窗态画面不在本页矩形里，游戏鼠标的坐标映射失效，先自动退出
            self.mouse.disarm()
            self._mouse_armed = False
            self.mouse.active = False
            self.btn_mouse.setText("开启游戏鼠标")
            self.lb_mouse.setText("游戏鼠标：未启用（浮窗态不支持）")
        self._apply_host_height()
        append_record({"type": "window", "action": "float", "floating": floating, "ok": ok})
        self._toast(msg, "ok" if ok else "warn")

    def _toggle_topmost(self):
        ok, msg, on = self.host.toggle_topmost()
        self.btn_top.setText("取消置顶" if on else "置顶")
        if ok:
            self.lb_win.setText("画面：{}置顶".format("已" if on else "取消"))
        append_record({"type": "window", "action": "topmost", "on": on, "ok": ok})
        self._toast(msg, "ok" if ok else "warn")

    def _small_window(self):
        ok, msg = self.host.set_small(500, 281)
        if ok:
            self.btn_top.setText("取消置顶")
            self.lb_win.setText("画面：小窗 500×281（置顶）")
        append_record({"type": "window", "action": "small", "ok": ok, "msg": msg})
        self._toast(msg, "ok" if ok else "warn")

    def _restore_window(self):
        ok, msg = self.host.resize_window(1280, 720)
        if ok:
            self.lb_win.setText("画面：还原 1280×720")
        self._toast(msg, "ok" if ok else "warn")

    def _max_window(self):
        ok, msg = self.host.maximize_window()
        if ok:
            self.lb_win.setText("画面：最大化")
        self._toast(msg, "ok" if ok else "warn")

    # ---------------- 系统组合键下发 ----------------
    def _send_combo(self, vks, name, win_down=False):
        hwnd = self.host.hwnd
        if not hwnd:
            self._toast("没有分身画面窗口，无法下发 {}".format(name), "err")
            return
        try:
            # 组合键只会发给前台窗口，先把画面窗口顶到前台再发
            _USER32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            time.sleep(0.12)
        except Exception:
            pass
        ok, msg = send_keys(vks, win_down=win_down)
        append_record({"type": "keys", "combo": name, "ok": ok, "msg": msg})
        self._toast("{}：{}".format(name, msg), "ok" if ok else "err")

    def _send_win_d(self):
        self._send_combo([0x44], "Win+D", win_down=True)   # 0x44 = 'D'

    def _send_win_tab(self):
        self._send_combo([0x09], "Win+Tab", win_down=True)  # 0x09 = Tab

    def _send_cad(self):
        self._send_combo([_VK_CONTROL, _VK_MENU, 0x23], "Ctrl+Alt+End")  # 0x23 = End

    # ---------------- 分身内启动任意程序 ----------------
    def _pick_launch_exe(self):
        path, _f = QFileDialog.getOpenFileName(self, "选择要在分身里启动的程序",
                                              "", "程序 (*.exe)")
        if not path:
            return
        self._exe_path = path
        name = os.path.basename(path)
        self.lb_exe.setText(name)
        sid = wts_child_session_id()
        if not sid:
            self._toast("当前没有子会话（分身未启用或未登录），无法启动到分身", "err")
            return
        self._ask_inline(
            "将通过一次性计划任务（/IT 交互式 + 最高权限）把 {} 启动到分身会话，"
            "启动后自动删除该任务".format(name),
            lambda: threading.Thread(target=self._task_launch_worker,
                                     args=([("自定义", path)], sid), daemon=True).start())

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
            self._toast("当前没有子会话（分身未启用或未登录），无法定位到分身", "err")
            return
        exes = self._target_exes()
        miss = [n for n, p in exes if not p or not os.path.isfile(p)]
        if miss:
            self._toast("未找到可执行文件：{}，请先在「启动游戏」页配置路径".format("、".join(miss)), "err")
            return
        self._ask_inline(
            "直接启动的{}会落在主会话，启动后会校验真实会话号并如实回报；"
            "若需落到分身请用「计划任务启动」".format("、".join(n for n, _ in exes)),
            lambda: self._do_launch(exes, sid))

    def _do_launch(self, exes, sid):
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

    def _launch_via_task(self):
        sid = wts_child_session_id()
        if not sid:
            self._toast("当前没有子会话，计划任务启动也无处落地", "err")
            return
        exes = self._target_exes()
        miss = [n for n, p in exes if not p or not os.path.isfile(p)]
        if miss:
            self._toast("未找到可执行文件：{}".format("、".join(miss)), "err")
            return
        self._ask_inline(
            "将通过 schtasks 创建一次性计划任务（/IT 交互式、管理员权限）启动{}，"
            "启动完成后立即删除该任务".format("、".join(n for n, _ in exes)),
            lambda: threading.Thread(target=self._task_launch_worker,
                                     args=(exes, sid), daemon=True).start())

    def _task_launch_worker(self, exes, sid):
        for name, path in exes:
            tn = "AutoPilotKit-DesktopSession-{}".format(int(time.time() * 1000) % 1000000)
            ok_all, msg = True, ""
            try:
                c = subprocess.run(["schtasks", "/Create", "/TN", tn, "/TR", '"{}"'.format(path),
                                    "/SC", "ONCE", "/ST", "23:59", "/RL", "HIGHEST", "/IT", "/F"],
                                   capture_output=True, text=True, timeout=25,
                                   creationflags=0x08000000)
                if c.returncode != 0:
                    ok_all, msg = False, (c.stderr or c.stdout or "").strip()
                else:
                    r = subprocess.run(["schtasks", "/Run", "/TN", tn], capture_output=True,
                                       text=True, timeout=25, creationflags=0x08000000)
                    if r.returncode != 0:
                        ok_all, msg = False, (r.stderr or r.stdout or "").strip()
            except Exception as e:
                ok_all, msg = False, str(e)
            finally:
                try:
                    subprocess.run(["schtasks", "/Delete", "/TN", tn, "/F"],
                                   capture_output=True, text=True, timeout=15,
                                   creationflags=0x08000000)
                except Exception:
                    pass
            append_record({"type": "launch_task", "app": name, "ok": ok_all, "msg": msg})
            if ok_all:
                self.sig_tip.emit("计划任务已触发 {}，2 秒后校验会话".format(name), "info")
                self._verify_queue.append({"app": name, "pid": 0, "sid": sid,
                                           "at": time.time() + 3.0, "path": path})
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
        if attach == "exited":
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
        if not self.timer.isActive():
            self.timer.start()

    def _verify_launch(self, item):
        name, path, sid = item["app"], item["path"], item["sid"]
        base = os.path.basename(path)
        pid = item.get("pid") or 0
        if not pid:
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
                           capture_output=True, text=True, timeout=10,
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
                           capture_output=True, text=True, timeout=10,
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
