# -*- coding: utf-8 -*-
"""「启动游戏」页（独立模块）。

设计约束（务必遵守，改代码前先读这一段）：
  1. 布局与功能对标胡桃工具箱「启动游戏」页，且**只做这四块**：
     账号（检测账号 + 切号）、启动参数（含使用米游社登录）、
     自动化任务（Better GI 联动）、游戏路径 + 启动按钮。
     不加备份/还原开关、胡桃库账号导入等额外选项。
     UI 按本项目风格重画（#5A5A5A 圆角卡片 + 11px 字体 +
     标题行 31px + 主色 #4299FF），不复刻胡桃的视觉。
  2. **零 QSS**。本页所有控件要么自绘（QPainter），要么只改 QPalette。
     主程序切主题时本页只重设 palette + update()，不触发任何 setStyleSheet /
     样式重算，避免拖慢主题切换（项目历史上被 QSS 重刷坑过）。
  3. 不 import main / gmt_backend：main 以 __main__ 运行，import 会造成
     41778 行主程序被二次执行。色板与数据目录一律按 sys.modules 里
     已加载的模块取，取不到用内置快照兜底（同 ui_dark_dialog.py 的做法）。

安全红线（来自《胡桃式启动原神_可行性分析》）：
  - 游戏运行中禁止写注册表（HoYoKProtect.sys 会回写覆盖）；
  - 不注入 DLL（不启用胡桃 Island）；
  - 不做跨渠道转换（不动 cchannel / cps）。

外部调用：
    from game_launch_page import GameLaunchPage
    page = GameLaunchPage()          # 已带页面内边距与滚动区，直接 addWidget
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile

from PySide6.QtCore import QObject, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QPainter, QPalette, QPen, QPolygonF,
)
from PySide6.QtWidgets import (
    QAbstractButton, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QPlainTextEdit, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------------------
# 主题色：优先读主程序主题管理器 / 模块全局 C_*，取不到用内置快照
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
    """主程序模块：`python main.py` 下名为 __main__，被 import 时名为 main。

    只取 sys.modules 里已加载的对象，绝不 import（否则 41778 行主程序二次执行）。
    """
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
    """当前是否深色主题：跟随主程序，取不到按深色兜底。不 import main。"""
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
    """当前主题的色值快照。按主题缓存，重绘里调用开销可忽略。"""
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
    """与主程序共用 data 目录（主程序已加载 gmt_backend 时直接取它的）。"""
    gb = sys.modules.get("gmt_backend")
    d = getattr(gb, "_DATA_DIR", None) if gb is not None else None
    if isinstance(d, str) and d:
        return d
    env = os.environ.get("GMT_DATA_DIR")
    if env:
        return env
    # 主程序（AutoPilotKit）实际数据目录：%APPDATA%\AutoPilotKit
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = os.path.join(appdata, "AutoPilotKit")
        if os.path.isdir(cand):
            return cand
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(sys.executable), "data")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
_CFG_PATH = os.path.join(_data_dir(), "game_launch.json")
_MAIN_CFG_PATH = os.path.join(_data_dir(), "config.json")
_BAK_DIR = os.path.join(_data_dir(), "game_launch_backup")
# 启动前自动快照的文件名前缀；带这个前缀的才允许被 _prune_backups 自动清剪。
# 不带前缀的 .bin 是用户命名过的账号档案，等同于胡桃 game_accounts 表里的
# MihoyoSDK 密文，永久保留，只由用户自己删除或改名。
_SNAP_PREFIX = "mihoyo_sdk_"

# 未认领登录态的文件名前缀。出现一份不在任何命名档案里的登录态时，先按这个
# 名字存下来，保证它不会被覆盖动作抹掉；用户之后可以在下拉框里选它认领。
# 不带 _SNAP_PREFIX，因此不会被 _prune_backups 自动清剪。
_UNCLAIMED_PREFIX = "unclaimed_"

# 米哈游 SDK 的「本设备上次是主动退出登录」标记，形如
# MIHOYOSDK_LOGOUT_RECORD_<设备ID> 与 ..._h1424350320。存在且为 true 时，
# 游戏启动直接落到账号列表，本地免密登录记录等于作废。
_LOGOUT_PREFIX = "MIHOYOSDK_LOGOUT_RECORD_"

_REG_KEY_CN = r"Software\miHoYo\原神"
_REG_KEY_OS = r"Software\miHoYo\Genshin Impact"
_REG_VAL_CN = "MIHOYOSDK_ADL_PROD_CN_h3123967166"
_REG_VAL_OS = "MIHOYOSDK_ADL_PROD_OVERSEA_h1158948810"

_EXE_NAMES = ("YuanShen.exe", "GenshinImpact.exe")

# 胡桃 RegistryInterop.SetWindowsHDR 用的值名：国服与国际服同名，挂在各自游戏键下
_REG_HDR_VAL = "WINDOWS_HDR_ON_h3132281285"

# 服务器方案：key -> (channel, sub_channel, is_oversea, 显示名)
# 数值依据胡桃 KnownLaunchSchemes.cs:13 / :21 / :29
# （见 output\胡桃切服务器功能接入分析.md 第二章）。
# 注意：国际服与国服官服的 channel/sub_channel 完全相同，区分只靠 exe 文件名。
_SERVER_SCHEMES = {
    "cn_official": (1, 0, False, "国服官服"),
    "cn_bilibili": (14, 0, False, "B服"),
    "oversea": (1, 0, True, "国际服"),
}

# B 服组件：官方 zip 解压后落在游戏目录下的这些位置（相对路径）
_BILI_SDK_DLL = os.path.join("YuanShen_Data", "Plugins", "PCGameSDK.dll")
_BILI_SDK_DIR = os.path.join("YuanShen_Data", "Plugins", "BLPlatform64")
_BILI_SDK_VER = "sdk_pkg_version"
# 官方包内路径前缀（zip 用正斜杠），用于校验选到的包对不对
_BILI_ZIP_DLL = "yuanshen_data/plugins/pcgamesdk.dll"
_BILI_ZIP_DIR = "yuanshen_data/plugins/blplatform64/"
_BILI_SDK_BAK = os.path.join(_BAK_DIR, "bili_sdk")

_PLATFORM_TYPES = [
    "EDITOR", "IOS", "ANDROID", "PC", "PS4", "SERVER",
    "CLOUD_ANDROID", "CLOUD_IOS", "PS5", "CLOUD_WEB", "CLOUD_TV", "CLOUD_MAC",
    "CLOUD_PC", "CLOUD_THIRD_PARTY_MOBILE", "CLOUD_THIRD_PARTY_PC",
    "CLOUD_WEB_ANDROID", "CLOUD_WEB_IOS", "CLOUD_WEB_PC", "CLOUD_WEB_MAC",
    "CLOUD_WEB_TOUCH", "CLOUD_WEB_KEYBOARD", "XBOX_SCARLETT",
]

_DEFAULT_CFG = {
    "args_on": True,           # 命令行参数总开关（关掉后一个参数都不传，同胡桃）
    "width": "",               # -screen-width 取值，空则取主屏宽度
    "height": "",              # -screen-height 取值，空则取主屏高度
    "w_on": True,              # -screen-width 开关
    "h_on": True,              # -screen-height 开关
    "aspect_ratios": [],       # 宽高比历史（"1920x1080"），每次启动自动追加
    "monitor": "1",            # -monitor 序号，从 1 起
    "mon_on": True,            # -monitor 开关
    "exclusive": False,        # -window-mode exclusive
    "fullscreen": True,        # -screen-fullscreen 1
    "popup": False,            # -popupwindow
    "platform_on": False,      # -platform_type 开关
    "platform_type": "PC",     # -platform_type 取值（枚举名）
    "acct": "",                # "" = 不切号；"file:<备份文件>" = 切到该登录态
    "mihoyo_login": False,     # 使用米游社 / HoYoLAB 登录
    "bettergi": True,          # 启动游戏后通过 bettergi://start 联动 BetterGI
    "bettergi_exe": "",        # BetterGI 主程序路径（空则回主程序配置 / 常见安装位）
    "server": "",              # "" = 不干预（保持 config.ini 现值）；否则为 _SERVER_SCHEMES 的 key
    "server_backup": True,     # 改 config.ini 前是否备份到 data/game_launch_backup/
    "hdr_on": False,           # 启动前写 WINDOWS_HDR_ON=1（同胡桃 WindowsHDR handler）
    "starward_pt": False,      # 启动后拉起 starward://playtime/<biz>（同胡桃 Starward handler）
    "elevate": False,          # 用 runas 提权启动；默认 False=普通权限（BetterGI 联动需要同级）
    "hide_on_launch": False,   # 启动游戏后收起主窗口，游戏退出后自动放回来
}


def _main_game_exe() -> str:
    """只读主程序设置里的游戏路径（genshin.exe），不做任何探测，避免与探测函数互相递归。"""
    try:
        with open(_MAIN_CFG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        if isinstance(cfg, dict):
            g = cfg.get("genshin")
            if isinstance(g, dict):
                exe = str(g.get("exe") or "").strip().strip('"')
                if exe and os.path.isfile(exe):
                    return exe
    except Exception:
        pass
    return ""


def _game_exe() -> str:
    """游戏主程序路径：主程序设置优先，其次自动探测。本页不再单独保存路径。"""
    return _main_game_exe() or (detect_game_path().get("exe") or "")


_BETTERGI_LEAVES = ("BetterGI", "Better Genshin Impact", "BetterGenshinImpact")
_LNK_EXE_RE = re.compile(r"([A-Za-z]:[\\/][^\x00-\x1f\"<>|*?\r\n]{0,200}?BetterGI\.exe)", re.I)


def _lnk_exe_targets(path):
    """从 .lnk 二进制里捞 BetterGI.exe 目标路径，不依赖 pywin32 / COM。"""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return []
    hits, seen = [], set()
    for enc in ("utf-16-le", "latin-1"):
        for m in _LNK_EXE_RE.findall(raw.decode(enc, "ignore")):
            if m.lower() not in seen:
                seen.add(m.lower())
                hits.append(m)
    return hits


def _bettergi_candidates():
    """BetterGI 安装位候选：先原有两个常见路径，再按标准目录/注册表/快捷方式补充。

    只列固定目录的一层子目录，不做全盘扫描；命中交给调用方 os.path.isfile 判断。
    """
    out, seen = [], set()

    def add(p):
        p = str(p or "").strip().strip('"')
        if not p:
            return
        if not p.lower().endswith(".exe"):
            p = os.path.join(p, "BetterGI.exe")
        p = os.path.normpath(p)
        if p.lower() in seen:
            return
        seen.add(p.lower())
        out.append(p)

    add(r"D:\Tools\BetterGI\BetterGI.exe")
    add(r"C:\Tools\BetterGI\BetterGI.exe")
    for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("ProgramW6432"), os.environ.get("LOCALAPPDATA")):
        if not root:
            continue
        for leaf in _BETTERGI_LEAVES:
            add(os.path.join(root, leaf))
            add(os.path.join(root, "Programs", leaf))
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = letter + ":\\"
        if not os.path.isdir(drive):
            continue
        for base in ("Tools", "Games", "Program Files", "Program Files (x86)", "Software", "App"):
            base_dir = os.path.join(drive, base)
            if not os.path.isdir(base_dir):
                continue
            add(os.path.join(base_dir, "BetterGI"))
            try:
                names = os.listdir(base_dir)
            except OSError:
                names = []
            for name in names:
                if "bettergi" in name.lower() or "better genshin" in name.lower():
                    add(os.path.join(base_dir, name))
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        total = winreg.QueryInfoKey(key)[0]
                except OSError:
                    continue
                for idx in range(total):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, idx)) as item:
                            vals = {}
                            for field in ("DisplayName", "InstallLocation", "DisplayIcon"):
                                try:
                                    vals[field] = str(winreg.QueryValueEx(item, field)[0] or "")
                                except OSError:
                                    vals[field] = ""
                    except OSError:
                        continue
                    disp = vals["DisplayName"].lower()
                    if "bettergi" not in disp and "better genshin" not in disp:
                        continue
                    add(vals["InstallLocation"])
                    icon = vals["DisplayIcon"].split(",")[0].strip().strip('"')
                    if icon:
                        add(icon)
                        add(os.path.join(os.path.dirname(icon), "BetterGI.exe"))
    except Exception:
        pass
    for root in (os.path.join(os.environ.get("APPDATA") or "", r"Microsoft\Windows\Start Menu\Programs"),
                 os.path.join(os.environ.get("ProgramData") or "", r"Microsoft\Windows\Start Menu\Programs"),
                 os.path.join(os.environ.get("USERPROFILE") or "", "Desktop"),
                 r"C:\Users\Public\Desktop"):
        if not root or not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                if fn.lower().endswith(".lnk") and "bettergi" in fn.lower().replace(" ", ""):
                    for target in _lnk_exe_targets(os.path.join(dirpath, fn)):
                        add(target)
    return out


def _bettergi_exe() -> str:
    """BetterGI 程序路径：本页配置 > 主程序 config.json 的 bettergi.exe > 常见安装位。

    只读配置、不 import gmt_backend；主程序写过配置后这里就能取到同一路径。
    """
    exe = ""
    try:
        with open(_CFG_PATH, "r", encoding="utf-8") as f:
            own = json.load(f)
        if isinstance(own, dict):
            exe = str(own.get("bettergi_exe") or "").strip().strip('"')
    except Exception:
        pass
    if exe and os.path.isfile(exe):
        return exe
    exe = ""
    try:
        with open(_MAIN_CFG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    node = cfg.get("bettergi")
    if isinstance(node, dict):
        exe = str(node.get("exe") or "")
    if not exe:
        exe = str(cfg.get("bettergi/exe") or "")
    exe = exe.strip().strip('"')
    if exe and os.path.isfile(exe):
        return exe
    for cand in _bettergi_candidates():
        if os.path.isfile(cand):
            return cand
    return ""


# ---------------------------------------------------------------------------
# 纯后端逻辑（不依赖 Qt）
# ---------------------------------------------------------------------------
def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else dict(default)
    except Exception:
        return dict(default)


def load_cfg() -> dict:
    cfg = dict(_DEFAULT_CFG)
    raw = _load_json(_CFG_PATH, {})
    if not isinstance(raw, dict):
        raw = {}
    cfg.update(raw)
    # 旧配置迁移：早期版本用 mode/extra，现在改用胡桃同款独立开关
    mode = str(cfg.pop("mode", "") or "")
    if mode:
        cfg["exclusive"] = mode == "exclusive"
        cfg["fullscreen"] = mode in ("fullscreen", "exclusive")
        cfg["popup"] = mode in ("borderless", "popup") or bool(cfg.get("popup"))
    # 旧配置迁移：早期「触摸屏模式」开关改成可编辑的平台类型
    if cfg.pop("touch", False):
        cfg["platform_on"] = True
        if str(cfg.get("platform_type") or "").strip() in ("", "PC"):
            cfg["platform_type"] = "CLOUD_THIRD_PARTY_MOBILE"
    # 旧配置迁移：宽高/显示器有值即视为对应开关已打开
    if str(cfg.get("width") or "").strip():
        cfg["w_on"] = True
    if str(cfg.get("height") or "").strip():
        cfg["h_on"] = True
    if str(cfg.get("monitor") or "auto").strip() not in ("", "auto"):
        cfg["mon_on"] = True
    # 与胡桃对齐：总开关与宽高/显示器开关默认全部打开（老配置没这个键时补默认值）
    for key in ("args_on", "w_on", "h_on", "mon_on"):
        if key not in raw:
            cfg[key] = True
    # 与胡桃对齐：宽高默认取主屏分辨率
    if not str(cfg.get("width") or "").strip():
        cfg["width"] = str(_primary_screen_size()[0])
    if not str(cfg.get("height") or "").strip():
        cfg["height"] = str(_primary_screen_size()[1])
    # 与胡桃对齐：显示器序号从 1 起，旧的「auto」一律归为 1
    mon = str(cfg.get("monitor") or "").strip()
    cfg["monitor"] = mon if (mon.isdigit() and int(mon) > 0) else "1"
    # 与胡桃对齐：平台类型只能是枚举名
    ptype = str(cfg.get("platform_type") or "").strip()
    cfg["platform_type"] = ptype if ptype in _PLATFORM_TYPES else "PC"
    # 与胡桃对齐：分辨率改成「宽高比历史」列表，旧的 res 字段废弃
    hist = cfg.get("aspect_ratios")
    cfg["aspect_ratios"] = ([s for s in hist if isinstance(s, str) and "x" in s]
                            if isinstance(hist, list) else [])
    cfg.pop("res", None)
    cfg.pop("extra", None)
    return cfg


def save_cfg(cfg: dict) -> bool:
    try:
        os.makedirs(os.path.dirname(_CFG_PATH), exist_ok=True)
        tmp = _CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _CFG_PATH)
        return True
    except Exception:
        return False


def _unescape_ini_path(s: str) -> str:
    """官方 config.ini 的中文路径是 \\xXXXX 码点转义（如 \\x539f\\x795e = 原神），还原它。

    注意必须**先匹配 4 位**：写成 2 位会把 \\x539f 拆成 chr(0x53)+"9f"。
    """
    if not s:
        return ""
    s = re.sub(r"\\x([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), s)
    s = s.replace("/", os.sep).replace("\\\\", "\\")
    try:
        return os.path.normpath(s.strip())
    except Exception:
        return s.strip()


def read_official_ini(path: str) -> dict:
    """解析官方 launcher 的 config.ini（[General] 段）。"""
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith(("#", ";", "[")) or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    except Exception:
        return {}
    if "game_install_path" in out:
        out["game_install_path_raw"] = out["game_install_path"]
        out["game_install_path"] = _unescape_ini_path(out["game_install_path"])
    return out


def _official_ini_candidates():
    """常见官方启动器配置文件位置（只在自动识别时探测，不存在就跳过）。"""
    out = []
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    out.append(os.path.join(home, "AppData", "Local", "miHoYo Launcher", "config.ini"))
    for drv in ("C", "D", "E", "F", "G", "H"):
        root = drv + ":\\"
        if not os.path.isdir(root):
            continue
        for rel in (
            r"原神\Genshin Impact\config.ini",
            r"原神\miHoYo Launcher\config.ini",
            r"Games\Genshin Impact\config.ini",
            r"Program Files\Genshin Impact\config.ini",
            r"Program Files\miHoYo Launcher\config.ini",
            r"miHoYo Launcher\config.ini",
            r"Genshin Impact\config.ini",
        ):
            out.append(os.path.join(root, rel))
    return out


_HUTAO_DIR_NAMES = ("胡桃工具箱", "Snap.Hutao", "Snap.Hutao.Remastered", "Hutao", "HutaoToolbox")
_HUTAO_SCAN = {"done": False, "paths": []}


def _scan_hutao_db():
    """便携版胡桃常装在游戏目录旁（如 E:\\原神\\胡桃工具箱\\），AppData 里找不到时扫盘。

    只扫每个盘根下一层目录里的 hu-tao 关键字目录，命中后缓存，避免重复耗时。
    """
    if _HUTAO_SCAN["done"]:
        return _HUTAO_SCAN["paths"]
    found = []
    for drv in "CDEFGH":
        root = drv + ":\\"
        try:
            entries = os.listdir(root) if os.path.isdir(root) else []
        except Exception:
            entries = []
        for name in entries:
            d1 = os.path.join(root, name)
            if not os.path.isdir(d1):
                continue
            cand_dirs = []
            low = name.lower()
            if any(k in name or k in low for k in _HUTAO_DIR_NAMES):
                cand_dirs.append(d1)
            try:
                for sub in os.listdir(d1):
                    p = os.path.join(d1, sub)
                    low_sub = sub.lower()
                    if os.path.isdir(p) and (
                            any(k in sub for k in ("胡桃", "Hutao")) or "hutao" in low_sub):
                        cand_dirs.append(p)
            except Exception:
                pass
            for cd in cand_dirs:
                f = os.path.join(cd, "Userdata.db")
                if os.path.isfile(f) and f not in found:
                    found.append(f)
    _HUTAO_SCAN["done"] = True
    _HUTAO_SCAN["paths"] = found
    return found


def _hutao_db_candidates():
    """胡桃本地库候选：AppData 标准位 → 游戏目录旁 → 扫盘结果。"""
    out = []
    la = os.environ.get("LOCALAPPDATA") or ""
    ad = os.environ.get("APPDATA") or ""
    for base in (la, ad):
        if not base:
            continue
        for name in ("Snap.Hutao", "Snap.Hutao.Remastered", "SnapHutao"):
            out.append(os.path.join(base, name, "Userdata.db"))
    # 游戏目录旁（逐级向上找 4 层）
    exe = _main_game_exe()
    if exe:
        d = os.path.dirname(exe)
        for _ in range(4):
            if not d or len(d) <= 3:
                break
            for name in _HUTAO_DIR_NAMES:
                out.append(os.path.join(d, name, "Userdata.db"))
            d = os.path.dirname(d)
    for p in _scan_hutao_db():
        out.append(p)
    seen, uniq = set(), []
    for p in out:
        k = os.path.normcase(p)
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


def _parse_game_path_value(s) -> str:
    """胡桃 settings 里 GamePath 是纯路径，GamePathEntries 是 [{"Path": "..."}]。"""
    if not isinstance(s, str):
        return ""
    s = s.strip()
    if s[:1] in ("[", "{"):
        try:
            data = json.loads(s)
            if isinstance(data, list) and data:
                it = data[0]
                if isinstance(it, dict):
                    return str(it.get("Path") or it.get("path") or "").strip()
                return str(it).strip()
            if isinstance(data, dict):
                return str(data.get("Path") or data.get("path") or "").strip()
        except Exception:
            pass
    return s


def read_hutao_db(db_path: str) -> dict:
    """从胡桃本地库读游戏路径与本地账号（只读打开，不动胡桃数据）。

    返回 {"game_path": str, "accounts": [{"key","name","uid","sdk"}...]}
    表结构用 PRAGMA 动态探测：settings(Key,Value) / game_accounts(InnerId,Name,MihoyoSDK,...)。
    """
    res = {"game_path": "", "accounts": []}
    if not db_path or not os.path.isfile(db_path):
        return res
    con = None
    try:
        uri = "file:{}?mode=ro".format(db_path.replace("\\", "/"))
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = con.cursor()

        # 1) 游戏路径：settings 表里 GamePath（纯路径）优先，GamePathEntries（JSON）兜底
        try:
            cols = [r[1] for r in cur.execute("PRAGMA table_info(settings)").fetchall()]
            kc = next((c for c in cols if c.lower() in ("key", "entry", "name")), None)
            vc = next((c for c in cols if c.lower() in ("value", "val", "data")), None)
            if kc and vc:
                best, fallback = "", ""
                for k, v in cur.execute(
                        'SELECT "%s", "%s" FROM settings' % (kc, vc)).fetchall():
                    if not isinstance(k, str) or not isinstance(v, str) or not v.strip():
                        continue
                    kl = k.lower().replace("_", "").replace(".", "")
                    if kl == "gamepath":
                        best = v.strip()
                        break
                    if "gamepath" in kl and not fallback:
                        fallback = v.strip()
                res["game_path"] = _parse_game_path_value(best or fallback)
        except Exception:
            pass

        # 2) 本地账号：MihoyoSDK 为登录态二进制，InnerId 作稳定 key
        try:
            cols = [r[1] for r in cur.execute("PRAGMA table_info(game_accounts)").fetchall()]
            low = {c.lower(): c for c in cols}
            sdk_c = next((low[c] for c in low if "mihoyo" in c and "sdk" in c), None)
            name_c = next((low[c] for c in low if c in ("name", "accountname", "nickname")), None)
            id_c = next((low[c] for c in low if c in ("innerid", "id")), None)
            if sdk_c:
                sel = ['"%s"' % sdk_c]
                if name_c:
                    sel.append('"%s"' % name_c)
                if id_c:
                    sel.append('"%s"' % id_c)
                rows = cur.execute(
                    "SELECT %s FROM game_accounts" % ", ".join(sel)).fetchall()
                for r in rows:
                    blob = r[0]
                    # 列可能是 BLOB，也可能是 base64 TEXT（胡桃新版），统一解成二进制
                    raw = decode_hutao_sdk(blob)
                    if not raw:
                        continue
                    name = str(r[1]) if (name_c and len(r) > 1) else ""
                    key = str(r[-1]) if (id_c and len(r) > 2) else (name or str(len(res["accounts"])))
                    res["accounts"].append({
                        "key": key,
                        "name": name or "本地账号",
                        "uid": "",
                        "sdk": raw,
                    })
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return res


def detect_game_path(log=None) -> dict:
    """按 项目 config.json → 胡桃库 → 官方 config.ini 的顺序自动识别。

    返回 {"exe": str, "source": str, "version": str, "channel": str}
    """
    info = {"exe": "", "source": "", "version": "", "channel": ""}

    def _fix_dir_to_exe(p):
        p = (p or "").strip().strip('"')
        if not p:
            return ""
        if p.lower().endswith(".exe"):
            return p
        for sub in ("Genshin Impact Game", "Genshin Impact Game\\Genshin Impact Game", ""):
            d = os.path.join(p, sub) if sub else p
            for n in _EXE_NAMES:
                f = os.path.join(d, n)
                if os.path.isfile(f):
                    return f
        return ""

    # 1) 项目自身 config.json
    try:
        main_cfg = _load_json(_MAIN_CFG_PATH, {})
        exe = str(((main_cfg.get("genshin") or {}).get("exe") or "")).strip()
        if exe and os.path.isfile(exe):
            info["exe"], info["source"] = exe, "项目配置"
    except Exception:
        pass

    # 2) 胡桃本地库
    if not info["exe"]:
        for db in _hutao_db_candidates():
            data = read_hutao_db(db)
            exe = _fix_dir_to_exe(data.get("game_path") or "")
            if exe:
                info["exe"], info["source"] = exe, "胡桃本地库"
                break

    # 3) 官方 config.ini
    if not info["exe"]:
        for ini in _official_ini_candidates():
            if not os.path.isfile(ini):
                continue
            g = read_official_ini(ini)
            info["version"] = g.get("game_version", "") or g.get("zh-cn_proto_version", "")
            ch = g.get("channel", "") or g.get("cchannel", "")
            info["channel"] = "/".join(x for x in (g.get("cps", ""), ch, g.get("sub_channel", "")) if x)
            exe = _fix_dir_to_exe(g.get("game_install_path", ""))
            if exe:
                info["exe"], info["source"] = exe, "官方 config.ini"
                break

    return info


def _proc_running(names) -> bool:
    """枚举进程判断是否在运行（ctypes，无子进程开销）。"""
    names = {n.lower() for n in names}
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return False

    class _PE32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32)]
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32)]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        invalid = ctypes.c_void_p(-1).value
        if not snap or snap == invalid:
            return False
        try:
            e = _PE32()
            e.dwSize = ctypes.sizeof(_PE32)
            ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(e))
            while ok:
                if (e.szExeFile or "").lower() in names:
                    return True
                ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(e))
            return False
        finally:
            k32.CloseHandle(ctypes.c_void_p(snap))
    except Exception:
        return False


def game_running() -> bool:
    return _proc_running(_EXE_NAMES)


def _enum_pids(names):
    """按进程名枚举 (pid, 名字小写)，与 _proc_running 同源（ctypes Toolhelp，无子进程）。"""
    want = {n.lower() for n in names if n}
    out = []
    if not want:
        return out
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return out

    class _PE32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32)]
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PE32)]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return out
        try:
            e = _PE32()
            e.dwSize = ctypes.sizeof(_PE32)
            ok = k32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(e))
            while ok:
                nm = (e.szExeFile or "").lower()
                if nm in want and e.th32ProcessID:
                    out.append((int(e.th32ProcessID), nm))
                ok = k32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(e))
        finally:
            k32.CloseHandle(ctypes.c_void_p(snap))
    except Exception:
        return out
    return out


def _winerr_text(code):
    """Win32 错误码 → 一句人话（只覆盖结束进程会遇到的那几种）。"""
    try:
        code = int(code)
    except Exception:
        return str(code)
    return {
        5: "拒绝访问，本工具权限不足",
        6: "句柄无效",
        87: "参数错误",
        1168: "找不到元素",
    }.get(code, "错误码 {}".format(code))


def _terminate_pid(pid):
    """直接用 Win32 API 结束进程，返回 (是否成功, 错误码, 错误说明)。

    不依赖 taskkill：打包成无控制台程序后调外部命令拿不到细节，而且 taskkill
    的返回码只有 1 / 128 两种笼统含义，分不清「没权限」和「进程已经退出」，
    之前把所有失败都报成「可能需要以管理员身份运行」就是因为这个。
    """
    try:
        import ctypes
        from ctypes import wintypes
    except Exception as exc:
        return False, -1, "无法加载 ctypes：{}".format(exc)
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.TerminateProcess.restype = wintypes.BOOL
        k32.TerminateProcess.argtypes = [ctypes.c_void_p, wintypes.UINT]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if not h:
            err = ctypes.get_last_error()
            return False, err, _winerr_text(err)
        try:
            if not k32.TerminateProcess(ctypes.c_void_p(h), 1):
                err = ctypes.get_last_error()
                return False, err, _winerr_text(err)
            return True, 0, ""
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception as exc:
        return False, -1, repr(exc)


def _taskkill_pid(pid):
    """兜底：taskkill /F /PID，返回 (返回码, 它自己的错误原文)。"""
    try:
        p = subprocess.run(["taskkill", "/F", "/PID", str(int(pid))],
                           capture_output=True,
                           stdin=subprocess.DEVNULL,
                           creationflags=0x08000000)  # CREATE_NO_WINDOW
    except Exception as exc:
        return -1, repr(exc)
    txt = (p.stderr or b"").decode("mbcs", "replace").strip()
    if not txt:
        txt = (p.stdout or b"").decode("mbcs", "replace").strip()
    return int(p.returncode), txt.replace("\r\n", " ").replace("\n", " ")[:160]


# ---------------------------------------------------------------------------
# 游戏进程监视（对齐胡桃 GameLifeCycle / ProcessFactory 的做法）
#
# 以前是「每 3~5 秒按进程名问一遍在不在」，关了立刻重开就会被当成一直没退出，
# 登录态守卫也就永远等不到收尾。胡桃的做法是拿具体进程的句柄去等它退出：
#   - 判断在跑：同一个 SessionId + 句柄没 signaled + 枚举后已退出的剔掉
#   - 感知退出：句柄退出通知，毫秒级；只有「压根没进程」时才 2 秒重扫一次
#   - 提权游戏拿不到句柄（拒绝访问）→ 降级 2 秒轮询，不报错
#   - 循环里不带「本次启动」状态：旧句柄退出就重扫到新 PID，关了又开自然识别
# ---------------------------------------------------------------------------
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x102
_INFINITE = 0xFFFFFFFF
_MAXIMUM_WAIT_OBJECTS = 60  # 留几个位置给 refresh / stop 句柄

_K32_CACHE = None


def _kernel32():
    """惰性初始化 kernel32 的常用签名，只建一次。"""
    global _K32_CACHE
    if _K32_CACHE is not None:
        return _K32_CACHE
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateEventW.restype = ctypes.c_void_p
    k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k.SetEvent.argtypes = [ctypes.c_void_p]
    k.ResetEvent.argtypes = [ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    k.OpenProcess.restype = ctypes.c_void_p
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k.WaitForMultipleObjects.restype = wintypes.DWORD
    k.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), wintypes.BOOL, wintypes.DWORD,
    ]
    k.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    k.ProcessIdToSessionId.restype = wintypes.BOOL
    _K32_CACHE = (ctypes, wintypes, k)
    return _K32_CACHE


def _session_id_of(pid):
    """进程所属 SessionId，取不到返回 -1。"""
    try:
        ctypes, wintypes, k = _kernel32()
        sid = wintypes.DWORD(0)
        if k.ProcessIdToSessionId(int(pid), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1


def _open_sync(pid):
    """拿一个只等退出的句柄，返回 (handle, 错误码)。打不开通常是权限不足。"""
    try:
        ctypes, _wintypes, k = _kernel32()
        h = k.OpenProcess(_SYNCHRONIZE, False, int(pid))
        if h:
            return int(h), 0
        return 0, ctypes.get_last_error()
    except Exception as exc:
        return 0, getattr(exc, "errno", -1) or -1


def _proc_alive(pid):
    """进程是否还活着（优先句柄等 0 毫秒，打不开退回枚举）。"""
    try:
        ctypes, _wintypes, k = _kernel32()
        h = k.OpenProcess(_SYNCHRONIZE, False, int(pid))
        if h:
            try:
                return int(k.WaitForSingleObject(ctypes.c_void_p(h), 0)) == _WAIT_TIMEOUT
            finally:
                k.CloseHandle(ctypes.c_void_p(h))
    except Exception:
        pass
    return any(p == int(pid) for p, _ in _enum_pids(_EXE_NAMES))


def _wait_exit(pid, timeout_s):
    """等某个 PID 退出，返回 True 表示已退出。拿不到句柄就按存活轮询。"""
    h, _err = _open_sync(pid)
    end = time.time() + max(0.0, float(timeout_s))
    if not h:
        while time.time() < end:
            if not _proc_alive(pid):
                return True
            time.sleep(0.2)
        return not _proc_alive(pid)
    try:
        ctypes, _wintypes, k = _kernel32()
        r = int(k.WaitForSingleObject(ctypes.c_void_p(h), int(max(0.0, timeout_s) * 1000)))
        return r == _WAIT_OBJECT_0
    except Exception:
        return not _proc_alive(pid)
    finally:
        try:
            k.CloseHandle(ctypes.c_void_p(h))
        except Exception:
            pass


def _game_processes(extra_names=()):
    """当前游戏进程 [(pid, 小写名)]，照抄胡桃的三道过滤。"""
    names = list(_EXE_NAMES)
    for n in extra_names:
        if n and n not in names:
            names.append(n)
    sid = _session_id_of(os.getpid())
    out = []
    for pid, name in _enum_pids(names):
        if sid >= 0 and _session_id_of(pid) != sid:
            continue
        if not _proc_alive(pid):
            continue
        out.append((pid, name))
    return out


class _GameWatcher(QObject):
    """游戏进程监视，对齐胡桃 GameLifeCycle.SpinWaitGameExitAsync。

    - 有进程：挂句柄等退出，毫秒级感知；没进程：每 2 秒重扫一次
    - 提权游戏拿不到句柄时降级成 2 秒轮询
    - 循环不携带「本次启动」状态，关了又开能识别成两个不同的会话
    """

    DISCOVERY_MS = 2000

    changed = Signal(bool, list)  # (是否运行中, 当前 PID 列表)
    started = Signal(list)        # 从没进程 → 有进程
    finished = Signal()           # 从有进程 → 没进程

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread = None
        self._refresh_h = 0
        self._stop_h = 0
        self._running = False
        self._pids = []
        self._fallback = False

    @property
    def running(self):
        return self._running

    @property
    def pids(self):
        return list(self._pids)

    def start(self):
        if self._thread is not None:
            return
        try:
            ctypes, _wintypes, k = _kernel32()
            self._refresh_h = int(k.CreateEventW(None, True, False, None) or 0)
            self._stop_h = int(k.CreateEventW(None, True, False, None) or 0)
        except Exception:
            self._refresh_h = self._stop_h = 0
        self._thread = threading.Thread(target=self._loop, name="glp-game-watch", daemon=True)
        self._thread.start()

    def refresh(self):
        """状态被我改过（刚启动/刚结束进程），别等了，立刻重扫。"""
        try:
            if self._refresh_h:
                ctypes, _wintypes, k = _kernel32()
                k.SetEvent(ctypes.c_void_p(self._refresh_h))
        except Exception:
            pass

    def stop(self):
        try:
            if self._stop_h:
                ctypes, _wintypes, k = _kernel32()
                k.SetEvent(ctypes.c_void_p(self._stop_h))
        except Exception:
            pass
        self._thread = None

    # ---- 后台线程 ----
    def _loop(self):
        while True:
            try:
                ctypes, _wintypes, k = _kernel32()
            except Exception:
                return
            if self._refresh_h:
                try:
                    k.ResetEvent(ctypes.c_void_p(self._refresh_h))
                except Exception:
                    pass
            procs = _game_processes()
            pids = [p for p, _ in procs]
            was_running = self._running
            was_pids = self._pids
            self._running = bool(pids)
            self._pids = pids
            if pids != was_pids or self._running != was_running:
                self.changed.emit(self._running, list(pids))
                if self._running and not was_running:
                    self.started.emit(list(pids))
                elif was_running and not self._running:
                    self.finished.emit()
            if not pids:
                if self._wait_any([], self.DISCOVERY_MS):
                    return
                continue
            handles = []
            missing = 0
            for pid in pids[:_MAXIMUM_WAIT_OBJECTS]:
                h, _err = _open_sync(pid)
                if h:
                    handles.append(h)
                else:
                    missing += 1
            try:
                # 有拿不到句柄的进程时不能无限等：那个进程退出不会触发任何句柄
                timeout = self.DISCOVERY_MS if missing else None
                if self._wait_any(handles, timeout):
                    return
            finally:
                for h in handles:
                    try:
                        k.CloseHandle(ctypes.c_void_p(h))
                    except Exception:
                        pass

    def _wait_any(self, handles, timeout_ms):
        """等任意句柄 / refresh / stop。返回 True 表示该退出线程。"""
        hs = list(handles)
        if self._refresh_h:
            hs.append(self._refresh_h)
        if self._stop_h:
            hs.append(self._stop_h)
        if not hs:
            time.sleep(0.5)
            return False
        try:
            ctypes, _wintypes, k = _kernel32()
            arr = (ctypes.c_void_p * len(hs))(*[ctypes.c_void_p(h) for h in hs])
            t = _INFINITE if timeout_ms is None else int(timeout_ms)
            r = int(k.WaitForMultipleObjects(len(hs), arr, False, t))
        except Exception:
            time.sleep(0.5)
            return False
        if r == 0xFFFFFFFF or r == _WAIT_TIMEOUT:
            return False
        idx = r - _WAIT_OBJECT_0
        return bool(self._stop_h) and idx == len(hs) - 1


def _reg_target() -> tuple:
    """返回 (键路径, 值名)：优先国服，其次国际服，都没有默认国服。"""
    try:
        import winreg
        for key, val in ((_REG_KEY_CN, _REG_VAL_CN), (_REG_KEY_OS, _REG_VAL_OS)):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_READ) as k:
                    winreg.QueryValueEx(k, val)
                    return key, val
            except OSError:
                continue
    except Exception:
        pass
    return _REG_KEY_CN, _REG_VAL_CN


def read_sdk() -> bytes:
    key, val = _reg_target()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_READ) as k:
            data, _typ = winreg.QueryValueEx(k, val)
            return data if isinstance(data, (bytes, bytearray)) else b""
    except Exception:
        return b""


def reset_logout_record() -> int:
    """清掉 HKCU\\Software\\miHoYo\\原神 下的 MIHOYOSDK_LOGOUT_RECORD_* 标记。

    这个标记的意思是「本设备上次是主动退出登录」。它还在且为 true 时，游戏一启动
    就落到账号列表，本地免密登录记录等于作废——此时把登录态密文写回注册表也白写。

    胡桃源码里压根不管这个值，原因是它换号从不经过「退出登录」，这个标记根本没
    机会被写成 true。我们是先走过票据退登、之后才改成注册表换号的，设备上已经留
    下了 true，不先清掉，写回密文不会生效。

    只删这个前缀的值，其余一概不碰；删之前把原值写进备份文件，随时可回滚。
    返回清掉的个数。
    """
    removed = []
    try:
        import winreg
        for key in (_REG_KEY_CN, _REG_KEY_OS):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0,
                                    winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as k:
                    hits = []
                    i = 0
                    while True:
                        try:
                            name, val, typ = winreg.EnumValue(k, i)
                        except OSError:
                            break
                        i += 1
                        if isinstance(name, str) and name.startswith(_LOGOUT_PREFIX):
                            hits.append((name, val, typ))
                    for name, val, typ in hits:
                        try:
                            winreg.DeleteValue(k, name)
                            removed.append({"key": key, "name": name,
                                            "value": repr(val), "type": typ})
                        except OSError:
                            pass
            except OSError:
                continue
    except Exception:
        pass
    if removed:
        # 留一份可回滚记录：万一删了反而不对，能照原样写回去
        try:
            os.makedirs(_BAK_DIR, exist_ok=True)
            _bp = os.path.join(_BAK_DIR, "registry_logout_record_backup.json")
            _old = []
            if os.path.isfile(_bp):
                try:
                    with open(_bp, "r", encoding="utf-8") as _f:
                        _old = json.load(_f) or []
                except Exception:
                    _old = []
            _old.extend(removed)
            with open(_bp, "w", encoding="utf-8") as _f:
                json.dump(_old[-40:], _f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return len(removed)


def write_sdk(blob: bytes) -> bool:
    key, val = _reg_target()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
            winreg.SetValueEx(k, val, 0, winreg.REG_BINARY, bytes(blob))
        if read_sdk() != bytes(blob):
            return False
    except Exception:
        return False
    # 登录态既然写回去了，就代表「这台设备现在以此账号登录」，
    # 那么「上次是主动退出登录」的标记必须同步作废，否则游戏照样落到账号列表。
    reset_logout_record()
    return True


def _prune_backups(keep=10):
    """只保留最近 keep 份自动落盘的登录态，临时快照与未认领保底合计计算。

    每次切换账号都备份一份 .bin，实测能堆到 74 个文件 / 186 MB，而用户真正会
    回退的只有最近几份，所以给总数封顶（默认 10 份），超出按修改时间从旧的删。
    命名档案（文件名就是账号名）绝不参与剪枝：那是用户手工登录一次换来的唯一
    一份登录态，剪掉等于该账号的登录记录彻底丢失。
    """
    try:
        keep = max(1, int(keep))
    except Exception:
        keep = 10
    items = []
    try:
        names = os.listdir(_BAK_DIR)
    except Exception:
        return
    for n in names:
        if not n.lower().endswith(".bin"):
            continue
        # 只剪自动落盘的两类：启动前临时快照、未认领保底；命名档案一律不动
        if not (n.startswith(_SNAP_PREFIX) or n.startswith(_UNCLAIMED_PREFIX)):
            continue
        p = os.path.join(_BAK_DIR, n)
        try:
            items.append((os.path.getmtime(p), p))
        except OSError:
            continue
    items.sort(key=lambda x: x[0], reverse=True)
    for _mt, p in items[keep:]:
        try:
            os.remove(p)
        except OSError:
            pass


def _unique_bak_path(prefix: str) -> str:
    """按「前缀+时间戳」取一个不与现有档案重名的路径。

    同一秒内可能连续存好几份不同的登录态，按时间戳直接命名会互相覆盖，
    后一份把前一份写没。重名就往后加序号，任何已有档案都不允许被盖掉。
    """
    base = "{}{}".format(prefix, time.strftime("%Y%m%d_%H%M%S"))
    path = os.path.join(_BAK_DIR, base + ".bin")
    n = 1
    while os.path.exists(path):
        path = os.path.join(_BAK_DIR, "{}_{}.bin".format(base, n))
        n += 1
    return path


def backup_sdk() -> str:
    """备份当前登录态到 data/game_launch_backup/，返回备份文件路径（失败返回空）。"""
    blob = read_sdk()
    if not blob:
        return ""
    try:
        os.makedirs(_BAK_DIR, exist_ok=True)
        path = _unique_bak_path("mihoyo_sdk_")
        with open(path, "wb") as f:
            f.write(blob)
        _prune_backups()
        return path
    except Exception:
        return ""


def _find_archived(blob) -> str:
    """在已有档案里找内容与 blob 完全一致的那一份，返回路径；找不到返回空。

    只比字节，不解密。注册表那份密文覆盖掉就没了，唯一能救的就是文件，
    所以判断「这份登录态到底存过没有」必须精确到字节。
    """
    if not blob:
        return ""
    try:
        names = os.listdir(_BAK_DIR)
    except Exception:
        return ""
    # 命名档案优先：同样字节的内容，能按账号名认出来总比一串时间戳好认，
    # 所以先扫命名档案，扫不到再退回未认领档案。临时快照一律不参与。
    ordered = [n for n in names if n.lower().endswith(".bin") and not n.startswith(_SNAP_PREFIX)]
    ordered.sort(key=lambda n: (n.startswith(_UNCLAIMED_PREFIX), n))
    for n in ordered:
        fp = os.path.join(_BAK_DIR, n)
        try:
            if os.path.getsize(fp) != len(blob):
                continue
            with open(fp, "rb") as f:
                if f.read() == bytes(blob):
                    return fp
        except Exception:
            continue
    return ""


def ensure_sdk_saved() -> str:
    """确保注册表里当前这份登录态已经有持久档案，返回档案路径（失败返回空）。

    注册表只存得下一份密文：换号会覆盖它，走票据会让游戏自己把它作废。
    所以凡是要覆盖、要退登的动作之前，都必须先确认这份登录态在磁盘上有一份
    完整拷贝，否则它就此消失、再也找不回来。

    已有档案（命名档案或未认领档案）与它字节一致时直接复用，不重复落盘；
    没有才新建一份 unclaimed_<时间戳>.bin。这个前缀不进自动剪枝，永久保留。
    """
    blob = read_sdk()
    if not blob:
        return ""
    ex = _find_archived(blob)
    if ex:
        return ex
    if not _sdk_shape_ok(blob):
        return ""
    try:
        os.makedirs(_BAK_DIR, exist_ok=True)
        path = _unique_bak_path(_UNCLAIMED_PREFIX)
        with open(path, "wb") as f:
            f.write(blob)
        # 新建一份就顺手把总数压回上限，否则未认领档案会一直累积
        try:
            _prune_backups()
        except Exception:
            pass
        return path
    except Exception:
        return ""


def restore_sdk(path: str) -> bool:
    try:
        # 还原同样会覆盖注册表里现有的那份密文，先把它保住再写
        try:
            ensure_sdk_saved()
        except Exception:
            pass
        with open(path, "rb") as f:
            blob = f.read()
        return write_sdk(blob)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 游戏服务器（config.ini 的 channel / sub_channel）与 B 服组件
#
# 铁律：只改 channel 与 sub_channel 两个键的「值」，按行替换；
#       绝不动 cps / game_version / uapc / channels，绝不增删键、绝不重排顺序，
#       保留原注释、空行、缩进与换行符（\r\n 或 \n 原样带回）。
# 不做跨区服（国服<->国际服）转换：那需要整包资源转换，本工具不实现。
# 机制依据见 output\胡桃切服务器功能接入分析.md 第二、三章、第六章。
# ---------------------------------------------------------------------------

def game_config_ini_path(exe: str) -> str:
    """游戏目录下的 config.ini（与 exe 同目录）。"""
    if not exe:
        return ""
    return os.path.join(os.path.dirname(exe), "config.ini")


def read_game_channel(exe: str) -> dict:
    """读取当前服务器信息。只读，不写任何文件。

    返回 dict：channel / sub_channel / cps / game_version / is_oversea / error
    is_oversea 按 exe 文件名判定（对齐胡桃 GameFileSystemExtension.cs:181-195：
    YuanShen.exe -> 国服，GenshinImpact.exe -> 国际服，其它记 error）。
    """
    info = {"channel": "", "sub_channel": "", "cps": "",
            "game_version": "", "is_oversea": False, "error": ""}
    if not exe:
        info["error"] = "未配置游戏路径"
        return info

    name = os.path.basename(exe).strip().lower()
    if name == "genshinimpact.exe":
        info["is_oversea"] = True
    elif name != "yuanshen.exe":
        info["error"] = "无法识别的游戏主程序名：{}".format(os.path.basename(exe))

    path = game_config_ini_path(exe)
    if not path or not os.path.isfile(path):
        info["error"] = info["error"] or "未找到 config.ini：{}".format(path or "(路径为空)")
        return info
    try:
        with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as f:
            raw = f.read()
    except OSError as exc:
        info["error"] = "读取 config.ini 失败：{}".format(exc)
        return info

    for line in raw.splitlines():
        s = line.strip()
        # 跳过空行、注释（; 与 #）、section 头
        if not s or s[0] in "#;[" or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip().lower()
        if k in ("channel", "sub_channel", "cps", "game_version"):
            info[k] = v.strip()
    return info


def _backup_single_file(path: str, tag: str = "") -> str:
    """把单个文件备份到 _BAK_DIR（文件名带时间戳），返回备份路径；失败返回空。"""
    try:
        os.makedirs(_BAK_DIR, exist_ok=True)
        stem, ext = os.path.splitext(os.path.basename(path) or "file")
        name = "{}_{}{}".format(stem, time.strftime("%Y%m%d_%H%M%S"),
                                ("_" + tag) if tag else "")
        dst = os.path.join(_BAK_DIR, name + ext)
        i = 1
        while os.path.exists(dst):
            dst = os.path.join(_BAK_DIR, "{}_{}{}".format(name, i, ext))
            i += 1
        shutil.copy2(path, dst)
        return dst
    except Exception:
        return ""


def _prune_ini_backups(tag: str, keep: int):
    """只保留最近 keep 份该类备份，防止每次启动都攒一份把目录撑大。

    _backup_single_file 产出的名字是「config_时间戳_tag.ini」，同一秒内重复备份会
    再补 _1 / _2 序号，所以用正则整名匹配而不是简单后缀判断，否则重名的那几份既
    清不掉也数不到。按 tag 区分用途：启动备份是 launch，切服备份是 before_switch，
    清理只碰自己那一类，绝不误删切服前留的那份。
    """
    try:
        pat = re.compile(r"^config_\d{8}_\d{6}_%s(_\d+)?\.ini$" % re.escape(tag))
        names = [n for n in os.listdir(_BAK_DIR) if pat.match(n)]
    except Exception:
        return
    items = []
    for n in names:
        fp = os.path.join(_BAK_DIR, n)
        try:
            items.append((os.path.getmtime(fp), fp))
        except Exception:
            continue
    items.sort(key=lambda x: x[0], reverse=True)
    for _mt, fp in items[keep:]:
        try:
            os.remove(fp)
        except Exception:
            pass


def backup_game_config_ini(exe: str) -> str:
    """启动前备份游戏目录的 config.ini，返回备份路径；没有该文件或失败返回空。

    胡桃 LaunchExecutionChannelOptionsHandler 每次启动都备份一次 config.ini，
    源码注释写明是为了防「不兼容的启动器把文件删掉」。我们同样每次启动留一份：
    config.ini 里存着 channel / sub_channel / game_version，一旦被别的启动器或
    残留进程写坏，切服判断和版本判断全部失真，有备份就能原样放回去。
    只保留最近 10 份，避免每次启动都攒一份。
    """
    path = game_config_ini_path(exe)
    if not path or not os.path.isfile(path):
        return ""
    dst = _backup_single_file(path, tag="launch")
    if dst:
        _prune_ini_backups("launch", 10)
    return dst


def preflight_launch(cfg: dict, exe: str) -> tuple:
    """启动前统一校验，返回 (是否放行, 提示列表)。

    必须放在切服、切号之前：那些步骤都会写盘，走到一半才发现路径或账号档案有
    问题，前面的改动已经落盘了。胡桃把这类检查摊在 11 个 Handler 的 BeforeAsync
    里各管一段，我们集中成一个函数，宁可启动前一次问清楚。
    """
    notes = []
    if not exe or not os.path.isfile(exe):
        return False, ["未找到游戏主程序，请先在设置里配置原神路径"]

    game_dir = os.path.dirname(exe)
    if not os.path.isdir(game_dir):
        return False, ["游戏目录不存在：{}".format(game_dir)]

    ini = game_config_ini_path(exe)
    if ini and os.path.isfile(ini):
        if not os.access(ini, os.W_OK):
            # 切服要写它，游戏运行时 HoYoKProtect 也会回写；只读说明权限不对
            return False, ["config.ini 不可写：{}（只读或权限不足）".format(ini)]
        notes.append("config.ini 已就绪：{}".format(ini))
    else:
        notes.append("未找到 config.ini，游戏首次启动会自行生成，本次不做切服校验")

    # 账号档案：只在真会用到它的路径上硬拦。开了米游社票据时这份档案不参与启动，
    # 拿它拦启动属于误伤。
    acct_key = str(cfg.get("acct") or "")
    if acct_key.startswith("file:"):
        path = acct_key[5:]
        if not cfg.get("mihoyo_login"):
            if not os.path.isfile(path):
                return False, ["所选账号档案不存在：{}".format(path)]
            try:
                with open(path, "rb") as fp:
                    blob = fp.read()
            except Exception as exc:
                return False, ["读取账号档案失败：{}".format(exc)]
            if not _sdk_shape_ok(blob):
                return False, ["账号档案长度与当前注册表值不匹配，已中止启动：{}".format(path)]
            notes.append("账号档案已校验：{}".format(os.path.basename(path)))
        elif not os.path.isfile(path):
            notes.append("所选账号档案不存在，但本次走米游社票据，不参与启动")
    return True, notes


def patch_game_channel(exe: str, channel: int, sub_channel: int) -> tuple:
    """把 config.ini 的 channel / sub_channel 改成目标值，返回 (ok, msg)。

    实现要点：
      * 按行替换已有的 key=value，只改值，保留缩进与键名原始大小写；
      * 保留文件原有换行符（逐行识别 \r\n / \n / \r 并原样接回）；
      * 注释、空行、其它所有键原样保留，不新增、不删除、不重排；
      * 只在确实需要改动时才备份并写回；写入用 os.replace 保证原子性；
      * 写前备份到 data/game_launch_backup/，写后回读校验。
    """
    path = game_config_ini_path(exe)
    if not path or not os.path.isfile(path):
        return False, "未找到 config.ini：{}".format(path or "(游戏路径为空)")

    target = {"channel": str(int(channel)), "sub_channel": str(int(sub_channel))}
    try:
        with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as f:
            raw = f.read()
    except OSError as exc:
        return False, "读取 config.ini 失败：{}".format(exc)

    seen = {k: False for k in target}
    changed = False
    out = []
    for line in raw.splitlines(keepends=True):
        body, eol = line, ""
        for cand in ("\r\n", "\n", "\r"):
            if line.endswith(cand):
                body, eol = line[: -len(cand)], cand
                break
        s = body.strip()
        if s and s[0] not in "#;[" and "=" in s:
            k_raw, v_raw = s.split("=", 1)
            k = k_raw.strip().lower()
            if k in target:
                seen[k] = True
                if v_raw.strip() != target[k]:
                    indent = body[: len(body) - len(body.lstrip())]
                    body = "{}{}={}".format(indent, k_raw.strip(), target[k])
                    changed = True
        out.append(body + eol)

    missing = [k for k, hit in seen.items() if not hit]
    if missing:
        return False, "config.ini 缺少键：{}（拒绝新增，避免生成不完整配置）".format(
            ", ".join(missing))
    if not changed:
        return True, "当前已是目标服务器，未改动 config.ini"

    bak = _backup_single_file(path, "before_switch")
    if not bak:
        return False, "备份 config.ini 失败，已中止切换"

    tmp = path + ".apk_tmp"
    try:
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.write("".join(out))
        os.replace(tmp, path)
    except OSError as exc:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False, "写入 config.ini 失败：{}".format(exc)

    after = read_game_channel(exe)
    if after["channel"] != target["channel"] or after["sub_channel"] != target["sub_channel"]:
        return False, "写入后回读校验不符（读回 channel={} sub_channel={}）".format(
            after["channel"], after["sub_channel"])
    return True, "已切换：channel={} sub_channel={}".format(
        target["channel"], target["sub_channel"])


def bili_sdk_state(exe: str) -> dict:
    """B 服三个组件的存在状态，供 UI 显示与切换前校验。只读。"""
    game_dir = os.path.dirname(exe) if exe else ""
    st = {"game_dir": game_dir, "dll": False, "blplatform": False,
          "version_file": False, "installed": False}
    if not game_dir or not os.path.isdir(game_dir):
        return st
    st["dll"] = os.path.isfile(os.path.join(game_dir, _BILI_SDK_DLL))
    st["blplatform"] = os.path.isdir(os.path.join(game_dir, _BILI_SDK_DIR))
    st["version_file"] = os.path.isfile(os.path.join(game_dir, _BILI_SDK_VER))
    # PCGameSDK.dll 与 BLPlatform64 是能启动的必要条件；sdk_pkg_version 缺失只提示
    st["installed"] = bool(st["dll"] and st["blplatform"])
    return st


def install_bili_sdk_from_zip(exe: str, zip_path: str) -> tuple:
    """从用户选择的官方 zip 安装 B 服组件。不联网、不改任何配置项。返回 (ok, msg)。

    安全与流程：
      1) 校验包内必须同时含 YuanShen_Data/Plugins/PCGameSDK.dll 与 BLPlatform64/；
      2) 逐个成员做路径越界检查（防 zip slip），必须落在游戏目录内；
      3) 解压前把「将被覆盖的已有文件」备份到 data/game_launch_backup/bili_sdk/<时间戳>/；
      4) 解压到游戏目录根（即 Genshin Impact Game，zip 内自带 YuanShen_Data/... 前缀）；
      5) 解压后回读确认 PCGameSDK.dll 存在。
    """
    if not exe:
        return False, "未配置游戏路径"
    game_dir = os.path.dirname(exe)
    if not os.path.isdir(game_dir):
        return False, "游戏目录不存在：{}".format(game_dir)
    if not zip_path or not os.path.isfile(zip_path):
        return False, "未找到压缩包：{}".format(zip_path or "(未选择)")

    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = [n.replace("\\", "/") for n in zf.namelist()]
            low = [n.lower() for n in names]
            if _BILI_ZIP_DLL not in low:
                return False, "压缩包内缺少 YuanShen_Data/Plugins/PCGameSDK.dll，这不是 B 服组件包"
            if not any(n.startswith(_BILI_ZIP_DIR) for n in low):
                return False, "压缩包内缺少 BLPlatform64 目录，这不是完整的 B 服组件包"

            members = [i for i in zf.infolist() if not i.filename.endswith("/")]
            total = sum(i.file_size for i in members)
            root = os.path.realpath(game_dir)
            planned = []
            for i in members:
                rel = i.filename.replace("\\", "/")
                dst = os.path.realpath(os.path.join(game_dir, *rel.split("/")))
                if dst != root and not dst.startswith(root + os.sep):
                    return False, "压缩包内含越界路径，已拒绝：{}".format(i.filename)
                planned.append((i, rel, dst))

            stamp = time.strftime("%Y%m%d_%H%M%S")
            bdir = os.path.join(_BILI_SDK_BAK, stamp)
            backed = 0
            for _i, rel, dst in planned:
                if not os.path.isfile(dst):
                    continue
                bdst = os.path.join(bdir, *rel.split("/"))
                try:
                    os.makedirs(os.path.dirname(bdst), exist_ok=True)
                    shutil.copy2(dst, bdst)
                    backed += 1
                except OSError as exc:
                    return False, "备份已存在的 {} 失败，已中止安装：{}".format(rel, exc)

            for i, rel, dst in planned:
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    with zf.open(i) as src, open(dst, "wb") as out:
                        shutil.copyfileobj(src, out, 1 << 20)
                except OSError as exc:
                    return False, "解压 {} 失败：{}".format(rel, exc)
    except zipfile.BadZipFile:
        return False, "压缩包已损坏或不是 zip 格式"
    except OSError as exc:
        return False, "读取压缩包失败：{}".format(exc)

    state = bili_sdk_state(exe)
    if not state["dll"]:
        return False, "解压完成但未找到 PCGameSDK.dll，请确认包是否完整"
    msg = "B 服组件已安装（{} 个文件，解压 {:.1f} MB）".format(len(planned), total / 1048576.0)
    if backed:
        msg += "，已备份 {} 个被覆盖文件".format(backed)
    if not state["version_file"]:
        msg += "；注意：未发现 sdk_pkg_version，游戏可能会重新校验组件"
    return True, msg


def uninstall_bili_sdk(exe: str) -> tuple:
    """移除 B 服组件：先备份再删除 PCGameSDK.dll / BLPlatform64 / sdk_pkg_version。"""
    if not exe:
        return False, "未配置游戏路径"
    game_dir = os.path.dirname(exe)
    if not os.path.isdir(game_dir):
        return False, "游戏目录不存在：{}".format(game_dir)

    state = bili_sdk_state(exe)
    if not any((state["dll"], state["blplatform"], state["version_file"])):
        return True, "当前没有 B 服组件，无需移除"

    stamp = time.strftime("%Y%m%d_%H%M%S")
    bdir = os.path.join(_BILI_SDK_BAK, stamp)
    removed = []
    for rel in (_BILI_SDK_DLL, _BILI_SDK_DIR, _BILI_SDK_VER):
        src = os.path.join(game_dir, rel)
        if not os.path.exists(src):
            continue
        dst = os.path.join(bdir, rel)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
        except OSError as exc:
            return False, "备份 {} 失败，已中止移除：{}".format(rel, exc)
        try:
            if os.path.isdir(src):
                shutil.rmtree(src)
            else:
                os.remove(src)
            removed.append(rel)
        except OSError as exc:
            return False, "删除 {} 失败：{}".format(rel, exc)

    if not removed:
        return True, "当前没有 B 服组件，无需移除"
    return True, "已移除 B 服组件：{}（备份在 {}）".format("、".join(removed), bdir)


def apply_server(exe: str, server_key: str) -> tuple:
    """切服编排：运行状态 -> 跨区服 -> B服组件 -> 改 config.ini。返回 (ok, msg)。

    server_key 为空表示「不干预」，直接放行（返回 ok=True, msg=""）。
    ok=False 时调用方必须中止启动，不要把用户送进一个起不来的客户端。
    """
    if not server_key:
        return True, ""
    if server_key not in _SERVER_SCHEMES:
        return False, "未知的服务器选项：{}".format(server_key)
    channel, sub_channel, is_oversea, name = _SERVER_SCHEMES[server_key]

    if game_running():
        return False, "游戏正在运行，请先结束游戏再切换服务器"

    if not exe or not os.path.isfile(exe):
        return False, "未找到游戏主程序，无法切换服务器"

    cur = read_game_channel(exe)
    if cur["error"]:
        return False, "读取当前服务器失败：{}".format(cur["error"])

    # 跨区服（国服 <-> 国际服）需要整包资源转换，本工具不实现，直接拒绝
    if bool(is_oversea) != bool(cur["is_oversea"]):
        return False, ("不支持跨区服切换：当前是{}，目标是{}。国际服需要独立的客户端资源，"
                       "本工具只做同一客户端内的官服/B服切换。").format(
                           "国际服" if cur["is_oversea"] else "国服", name)

    if server_key == "cn_bilibili":
        st = bili_sdk_state(exe)
        if not st["installed"]:
            miss = []
            if not st["dll"]:
                miss.append("PCGameSDK.dll")
            if not st["blplatform"]:
                miss.append("BLPlatform64 目录")
            return False, "切到 B 服还缺组件：{}。请先点「安装B服组件」导入官方 zip 包。".format(
                "、".join(miss))

    ok, msg = patch_game_channel(exe, channel, sub_channel)
    if not ok:
        return False, msg

    # 切回官服时只提示，不自动删除：用户可能还要切回 B 服，
    # 自动删掉就要重新解压 162MB，代价太大。
    if server_key == "cn_official":
        st = bili_sdk_state(exe)
        if st["dll"] or st["blplatform"]:
            msg += "；检测到 B 服组件仍在，如需彻底恢复官服环境可点「移除B服组件」"
    return True, msg


def list_backups():
    """列出登录态档案，**命名账号优先**，临时快照垫底。

    两类文件放在同一目录，靠文件名区分（对齐胡桃 game_accounts 表的语义）：
      * 命名档案：文件名就是账号名，例如「真的憋不住了.bin」——用户登录一次后
        手工命名换来的唯一一份登录态，永久保留；
      * 临时快照：mihoyo_sdk_YYYYMMDD_HHMMSS.bin——每次启动前无条件留的兜底
        快照，只留最近几份，可被自动清剪。

    命名档案必须排在前面：用户下拉框里要一眼看到自己的账号，而不是一堆时间戳。
    """
    saved, snaps = [], []
    try:
        names = os.listdir(_BAK_DIR)
    except Exception:
        return []
    for n in names:
        if not n.lower().endswith(".bin"):
            continue
        p = os.path.join(_BAK_DIR, n)
        try:
            size = os.path.getsize(p)
            mt = os.path.getmtime(p)
        except Exception:
            continue
        if size <= 0:
            continue
        item = {"path": p, "name": os.path.splitext(n)[0], "size": size}
        if n.startswith(_SNAP_PREFIX):
            item["kind"] = "snap"
            snaps.append((mt, item))
        else:
            item["kind"] = "account"
            saved.append((mt, item))
    saved.sort(key=lambda x: x[0], reverse=True)
    snaps.sort(key=lambda x: x[0], reverse=True)
    return [it for _mt, it in saved] + [it for _mt, it in snaps]


def _slug_name(name):
    """账号名转成可用作文件名的形式。

    与「检测账号」保存档案时的清洗口径保持一致，否则名字里带空格或斜杠的
    账号永远匹配不到自己的档案。
    """
    return re.sub(r'[\\/:*?"<>|\s]+', "_", str(name or "").strip())


def account_blob_for(acct) -> bytes:
    """按米游社账号找到对应的命名登录态档案，返回注册表密文；找不到返回空。

    这是「胡桃思路」里 game_accounts 表的查询动作：胡桃按 MihoyoSDK 或 Mid
    反查账号，我们按账号名 / ltuid / 游戏 UID / mid 顺着找文件名，命中即返回。
    只认命名档案（不带 mihoyo_sdk_ 前缀），临时快照里坐的是谁无从判断，
    拿它换号就是串号。
    """
    if not isinstance(acct, dict):
        return b""
    cands = []
    for k in ("name", "ltuid", "ltuid_v2", "game_uid", "_game_uid", "mid"):
        v = str(acct.get(k) or "").strip()
        if not v:
            continue
        cands.append(v)
        s = _slug_name(v)
        if s and s != v:
            cands.append(s)
    if not cands:
        return b""
    try:
        names = os.listdir(_BAK_DIR)
    except Exception:
        return b""
    saved = {}
    for n in names:
        if not n.lower().endswith(".bin") or n.startswith(_SNAP_PREFIX):
            continue
        saved[os.path.splitext(n)[0]] = os.path.join(_BAK_DIR, n)
    for c in cands:
        pth = saved.get(c)
        if not pth:
            continue
        try:
            with open(pth, "rb") as f:
                blob = f.read()
        except Exception:
            continue
        if blob and _sdk_shape_ok(blob):
            return blob
    return b""


def decode_hutao_sdk(v) -> bytes:
    """胡桃库 MihoyoSDK 列存的是 base64 文本，还原成注册表同款二进制。"""
    if isinstance(v, (bytes, bytearray)):
        raw = bytes(v)
    elif isinstance(v, str):
        try:
            raw = base64.b64decode(v + "=" * (-len(v) % 4))
        except Exception:
            raw = v.encode("utf-8", "ignore")
    else:
        return b""
    return raw


def archive_sdk_as_account(acct, prev_blob=None) -> tuple:
    """把当前注册表里的登录态存成该账号的命名档案，返回 (是否成功, 说明)。

    为什么需要这一步：米游社票据登录会让游戏先对现有账号退出登录，本地那份
    免密记录当场作废；但登录成功后 SDK 会把该账号的登录态重新写回注册表。
    此刻读出来的就是这份新密文，立刻按账号名归档，下次启动就能走注册表换号，
    不再退登、不再丢记录。等于用一次票据换来永久免登录损耗。

    prev_blob 是启动前的注册表值。传了就要求当前值必须与它不同才算登录成功，
    防止游戏还停在账号列表、注册表尚未刷新时把上一个账号的密文错存成本账号的
    （串号）。这个判断不需要解密，比对字节即可。
    """
    if not isinstance(acct, dict):
        return False, "账号信息无效"
    name = _slug_name(acct.get("name") or "")
    if not name:
        name = _slug_name(acct.get("ltuid") or "")
    if not name:
        return False, "该账号没有可用的名称"
    blob = read_sdk()
    if not blob:
        return False, "注册表里没有登录态"
    if prev_blob is not None and bytes(blob) == bytes(prev_blob):
        return False, "注册表登录态未发生变化，游戏可能还没登录成功"
    if not _sdk_shape_ok(blob):
        return False, "登录态长度与当前游戏版本不匹配"
    path = os.path.join(_BAK_DIR, "{}.bin".format(name))
    try:
        os.makedirs(_BAK_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(blob)
    except Exception as exc:
        return False, "写入档案失败：{}".format(exc)
    return True, path


def _sdk_shape_ok(blob: bytes) -> bool:
    """登录态能否直接写注册表：长度必须与当前注册表值同量级。

    实测胡桃库里的登录态是 base64 文本解出来的旧格式（约 2.6KB），而当前版本
    注册表值是 14.7KB；直接写入会让登录态彻底失效，因此这里硬性拦掉。
    """
    if not blob or len(blob) < 64:
        return False
    cur = read_sdk()
    if not cur:
        return True
    ratio = len(blob) / float(len(cur))
    return 0.8 <= ratio <= 1.25


_GENERIC_MONITOR_NAMES = {
    "generic pnp monitor",
    "generic non-pnp monitor",
    "通用即插即用监视器",
    "通用非即插即用监视器",
}


def _monitor_hwid(device_id):
    """从 MONITOR\\CMN1602\\{...}\\0002 里取出硬件 ID「CMN1602」。"""
    parts = str(device_id or "").split("\\")
    return parts[1].strip().upper() if len(parts) > 1 else ""


def _parse_edid_name(edid):
    """从 EDID 的4个描述符块里解析型号名，取不到返回空串。

    标准的显示器友好名在 0xFC（Monitor Name）块，但不少面板（如本机的
    CMN1602 / N161HCA-GA1）不用 0xFC，而是把「厂商缩写 + 面板型号」塞进两个
    0xFE（ASCII string）块。以前只认 DeviceString，这类屏就永远只能拿到
    「Generic PnP Monitor」，型号名丢失，所以这里把 0xFE 也一并解析。
    """
    data = bytes(edid or b"")
    if len(data) < 128:
        return ""
    found = {0xFC: [], 0xFE: []}
    for i in range(4):
        off = 54 + i * 18
        blk = data[off:off + 18]
        if len(blk) < 18 or blk[0] or blk[1]:
            continue  # 非描述符块（像素时钟/时序块）
        tag = blk[3]
        if tag not in found:
            continue
        raw = blk[5:18]
        end = raw.find(b"\x0a")
        if end >= 0:
            raw = raw[:end]
        text = " ".join(raw.decode("ascii", "ignore").replace("\x00", " ").split())
        if text:
            found[tag].append(text)
    if found[0xFC]:
        return found[0xFC][0][:40]
    # 0xFE 常见是「厂商缩写」+「面板型号」两段，选带数字的那段（型号特征）
    candidates = found[0xFE]
    scored = []
    for text in candidates:
        digits = sum(ch.isdigit() for ch in text)
        scored.append((digits > 0 and len(text) >= 4, digits, len(text), text))
    scored.sort(reverse=True)
    if scored and scored[0][0]:
        return scored[0][3][:40]
    return candidates[0][:40] if candidates else ""


def _edid_monitor_name(hwid):
    """按硬件 ID 去注册表读显示器 EDID，解析型号名；失败返回空串。"""
    if not hwid:
        return ""
    try:
        import winreg
    except Exception:
        return ""
    try:
        root = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Enum\DISPLAY\%s" % hwid)
    except OSError:
        return ""
    try:
        i = 0
        while True:
            try:
                sub = winreg.EnumKey(root, i)
                i += 1
            except OSError:
                break
            try:
                with winreg.OpenKey(root, sub + r"\Device Parameters") as k:
                    edid = winreg.QueryValueEx(k, "EDID")[0]
            except OSError:
                continue
            name = _parse_edid_name(edid)
            if name:
                return name
    except Exception:
        return ""
    finally:
        try:
            root.Close()
        except Exception:
            pass
    return ""


def _monitor_names():
    r"""设备名 → 显示器型号名（如 "DELL U2419H"）；取不到返回空 dict。

    思路：EnumDisplayDevices 第一层枚举的是显示适配器（DeviceName 就是
    r"\\.\DISPLAY1"，DeviceString 是显卡名，不能当显示器名用）；对每个适配器
    再枚举第二层，挂在上面的才是显示器。第二层的 DeviceString 只在系统装了
    厂商驱动/TV 这类设备上才有意义，笔记本内屏普遍是 "Generic PnP Monitor"，
    这时退回读该显示器的 EDID 解析型号名（0xFC 优先，0xFE 兜底）。
    两条路都取不到才不收录，由界面兜底成「显示器 N」。
    """
    out = {}
    try:
        import ctypes
        from ctypes import wintypes

        class _DISPLAY_DEVICEW(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD),
                        ("DeviceName", wintypes.WCHAR * 32),
                        ("DeviceString", wintypes.WCHAR * 128),
                        ("StateFlags", wintypes.DWORD),
                        ("DeviceID", wintypes.WCHAR * 128),
                        ("DeviceKey", wintypes.WCHAR * 128)]

        enum_dev = ctypes.windll.user32.EnumDisplayDevicesW
        for i in range(16):
            ad = _DISPLAY_DEVICEW()
            ad.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
            if not enum_dev(None, i, ctypes.byref(ad), 0):
                break
            if not ad.DeviceName:
                continue
            mon = _DISPLAY_DEVICEW()
            mon.cb = ctypes.sizeof(_DISPLAY_DEVICEW)
            if not enum_dev(ad.DeviceName, 0, ctypes.byref(mon), 0):
                continue
            name = str(mon.DeviceString or "").strip()
            if not name or name.lower() in _GENERIC_MONITOR_NAMES:
                # 通用名没有信息量：改读 EDID，实在没有才用硬件 ID（如 CMN1602）
                hwid = _monitor_hwid(mon.DeviceID)
                name = _edid_monitor_name(hwid) or hwid
            if name:
                out[str(ad.DeviceName).strip().upper()] = name
    except Exception:
        return {}
    return out


def _monitor_label(mon, total=1, dup_names=None):
    """显示器下拉的显示文本。

    左侧「显示器」标签已经说明了这是什么，值里不再重复：
    - 有型号名：直接上型号（同型号多屏才追加序号区分）；
    - 无型号名（笔记本内屏常见）：序号 + 分辨率，例如「1 · 1920×1080」；
    - 只有多屏时才标「主屏」，单屏标了纯属噪音。
    """
    name = str(mon.get("name") or "").strip()
    idx = mon.get("index")
    if name:
        dup = (dup_names or {}).get(name, 0) > 1
        parts = ["%s %s" % (name, idx) if dup else name]
    else:
        parts = ["%s · %d×%d" % (idx,
                                 int(mon.get("width") or 0),
                                 int(mon.get("height") or 0))]
    if int(total or 1) > 1 and mon.get("primary"):
        parts.append("主屏")
    return " · ".join(parts)


def list_monitors():
    """枚举本机显示器（枚举顺序即 -monitor 使用的序号，从 1 起）。

    返回 [{"index": 1, "device": r"\\\\.\\DISPLAY1", "width": 1920,
           "height": 1080, "primary": True, "name": "DELL U2419H"}, ...]；
    取不到时返回空列表。"name" 是显示器型号名，EDID 没有友好名时为空串。
    """
    result = []
    try:
        import ctypes
        from ctypes import wintypes

        # 与胡桃（WPF per-monitor DPI aware）对齐：不声明感知时拿到的是缩放后的虚拟分辨率
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

        class _RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                        ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        class _MONITORINFOEXW(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD),
                        ("rcMonitor", _RECT),
                        ("rcWork", _RECT),
                        ("dwFlags", wintypes.DWORD),
                        ("szDevice", wintypes.WCHAR * 32)]

        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HANDLE, wintypes.HDC,
                                       ctypes.POINTER(_RECT), wintypes.LPARAM)

        def _cb(hmon, _hdc, _lprc, _lparam):
            mi = _MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                result.append({
                    "index": len(result) + 1,
                    "device": str(mi.szDevice or ""),
                    "width": int(mi.rcMonitor.right - mi.rcMonitor.left),
                    "height": int(mi.rcMonitor.bottom - mi.rcMonitor.top),
                    "primary": bool(mi.dwFlags & 1),
                })
            return 1

        ctypes.windll.user32.EnumDisplayMonitors(None, None, enum_proc(_cb), 0)
    except Exception:
        return []
    # 设备名（\\.\DISPLAY1）对用户没有意义，补一层显示器型号名供界面显示；取不到留空
    names = _monitor_names()
    for mon in result:
        mon["name"] = names.get(str(mon.get("device") or "").strip().upper(), "")
    return result


def _primary_screen_size():
    """主屏分辨率 (宽, 高)：等价胡桃 DisplayArea.Primary.OuterBounds，取不到时兜底 1920x1080。"""
    mons = list_monitors()
    for mon in mons:
        if mon.get("primary"):
            return int(mon["width"]), int(mon["height"])
    if mons:
        return int(mons[0]["width"]), int(mons[0]["height"])
    return 1920, 1080


def build_args(cfg: dict) -> str:
    """拼启动参数（不含 exe 路径）：逐字照胡桃 GameProcessFactory.CreateForDefault。

    顺序与胡桃完全一致：-popupwindow → -window-mode exclusive → -screen-fullscreen
    → -screen-width → -screen-height → -monitor → -platform_type。
    与旧实现的差异：总开关关闭时返回空串；-screen-fullscreen 无条件输出 1/0；
    宽高为空时取主屏分辨率；-monitor 未选时兜底 1；-platform_type 只接受枚举名。
    """
    if not bool(cfg.get("args_on", True)):
        return ""
    args = []
    if bool(cfg.get("popup")):
        args.append("-popupwindow")
    if bool(cfg.get("exclusive")):
        args.append("-window-mode exclusive")
    # 胡桃是无条件输出 1/0：全屏关掉也必须显式传 0，否则游戏沿用上次状态
    args.append("-screen-fullscreen {}".format(1 if bool(cfg.get("fullscreen")) else 0))
    if bool(cfg.get("w_on")):
        w = str(cfg.get("width") or "").strip() or str(_primary_screen_size()[0])
        if w.isdigit():
            args.append("-screen-width {}".format(int(w)))
    if bool(cfg.get("h_on")):
        h = str(cfg.get("height") or "").strip() or str(_primary_screen_size()[1])
        if h.isdigit():
            args.append("-screen-height {}".format(int(h)))
    if bool(cfg.get("mon_on")):
        mon = str(cfg.get("monitor") or "1").strip()
        args.append("-monitor {}".format(int(mon) if mon.isdigit() and int(mon) > 0 else 1))
    if bool(cfg.get("platform_on")):
        ptype = str(cfg.get("platform_type") or "").strip() or "PC"
        if ptype not in _PLATFORM_TYPES:
            ptype = "PC"
        args.append("-platform_type {}".format(ptype))
    return " ".join(args)


def launch_game(exe: str, args: str, elevate: bool = False) -> int:
    """启动游戏：默认普通权限，elevate=True 时改用 runas 提权。

    默认不提权的原因：BetterGI 一般以普通权限运行，游戏若跑在管理员权限下，联动时
    注入和取窗口都会失败；而且每次启动都弹一次 UAC 也很烦。

    两种顺序：
      * elevate=False：先 open，只在系统返回「拒绝访问 / 共享冲突」时才补一次 runas；
      * elevate=True：只用 runas。UAC 被点「否」时返回 5（拒绝访问），此时不再退回
        open——用户刚拒绝了提权，绕过他的选择偷偷用普通权限起来更糟。
    """
    try:
        import ctypes
        game_dir = os.path.dirname(exe)
        order = ("runas",) if elevate else ("open", "runas")
        rc = 0
        for verb in order:
            rc = int(ctypes.windll.shell32.ShellExecuteW(
                None, verb, exe, (args or None), game_dir, 1))
            if rc > 32:
                return rc
            # 5=拒绝访问 32=共享冲突，其余错误换动词也救不回来，直接返回
            if rc not in (5, 32):
                return rc
        return rc
    except Exception:
        return 0


_ACCT_MAGIC = b"GMT_DPAPI1\n"


def _dpapi_unprotect(data: bytes) -> bytes:
    """用当前用户的 DPAPI 解密账号文件（与主程序 mihoyo_notes 同一套加密）。"""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return b""

    class _BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    try:
        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _BLOB()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        if not crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None,
                                          None, 0, ctypes.byref(blob_out)):
            return b""
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    except Exception:
        return b""


def _load_account_json(path: str) -> dict:
    """读账号文件：兼容主程序的 DPAPI 密文与明文 JSON，解密不依赖主程序模块。"""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return {}
    if raw.startswith(_ACCT_MAGIC):
        try:
            plain = _dpapi_unprotect(base64.b64decode(raw[len(_ACCT_MAGIC):].strip()))
        except Exception:
            plain = b""
        if not plain:
            return {}
        try:
            j = json.loads(plain.decode("utf-8", "ignore"))
        except Exception:
            return {}
        return j if isinstance(j, dict) else {}
    try:
        j = json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        return {}
    return j if isinstance(j, dict) else {}


def _acct_cookies(j: dict) -> dict:
    """账号字段既可能是顶层平铺，也可能收在 cookies 节点下，统一取成一层。"""
    ck = j.get("cookies")
    return ck if isinstance(ck, dict) and ck else j


def mihoyo_accounts() -> list:
    """读取 data/accounts/*.json 里已登录的米游社账号（含登录态是否完整）。

    不 import gmt_backend：账号文件用 DPAPI 逐条解密，避免主程序被二次执行。
    """
    d = os.path.join(_data_dir(), "accounts")
    out = []
    try:
        names = sorted(os.listdir(d))
    except Exception:
        return out
    for fn in names:
        if not fn.lower().endswith(".json"):
            continue
        path = os.path.join(d, fn)
        # 账号文件是 DPAPI 密文，必须先解密；早先直接 json.load 明文会把真账号全跳过
        j = _load_account_json(path)
        if not j:
            continue
        ck = _acct_cookies(j)
        if not (ck.get("stoken") or ck.get("stoken_v2") or j.get("stoken")
                or j.get("stoken_v2")):
            continue
        lt = str(j.get("ltuid") or ck.get("ltuid") or ck.get("ltuid_v2")
                 or os.path.splitext(fn)[0])
        nm = str(j.get("_display_name") or j.get("name") or j.get("nickname") or lt)
        gu = str(j.get("_game_uid") or ck.get("_game_uid") or "")
        ok = bool((ck.get("stoken") or ck.get("stoken_v2"))
                  and (ck.get("mid") or j.get("mid")))
        out.append({"ltuid": lt, "name": nm, "path": path, "ok": ok,
                    "game_uid": gu, "cookies": ck})
    return out


def _post_json(url: str, body: dict, headers: dict, timeout=20) -> dict:
    import urllib.request
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def auth_ticket(ck: dict) -> str:
    """按胡桃 HoyoPlayPassportClient 的做法换取 login_auth_ticket（国服优先，回退国际服）。

    国服：Cookie 带 ltoken，体 game_biz/mid/stoken/uid，x-rpc-app_id=ddxf5dufpuyo
    国际服：不带 Cookie，体 biz_name/mid/stoken，x-rpc-app_id=ddxf6vlr1reo + device_id
    取不到票据返回空串，调用方必须中止启动，不能给出「已用米游社登录」的假象。
    """
    stoken = str(ck.get("stoken") or ck.get("stoken_v2") or "")
    mid = str(ck.get("mid") or ck.get("ltmid_v2") or "")
    ltuid = str(ck.get("ltuid") or ck.get("ltuid_v2") or "")
    ltoken = str(ck.get("ltoken_v2") or ck.get("ltoken") or "")
    if not stoken or not mid:
        return ""
    base = {
        "User-Agent": "HYPContainer/1.1.4.133",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if ltoken and ltuid.isdigit():
        h = dict(base)
        h["x-rpc-app_id"] = "ddxf5dufpuyo"
        h["x-rpc-client_type"] = "3"
        h["Cookie"] = "ltoken={}".format(ltoken)
        try:
            obj = _post_json(
                "https://passport-api.mihoyo.com/account/ma-cn-verifier/app/"
                "createAuthTicketByGameBiz",
                {"game_biz": "hk4e_cn", "mid": mid, "stoken": stoken,
                 "uid": int(ltuid)}, h)
            if int(obj.get("retcode", -1)) == 0:
                ticket = str((obj.get("data") or {}).get("ticket") or "")
                if ticket:
                    return ticket
        except Exception:
            pass
    import random
    h = dict(base)
    h["x-rpc-app_id"] = "ddxf6vlr1reo"
    h["x-rpc-client_type"] = "3"
    h["x-rpc-device_id"] = "".join(
        random.choice("0123456789abcdefghijklmnopqrstuvwxyz") for _ in range(53))
    try:
        obj = _post_json(
            "https://sg-public-api.hoyoverse.com/account/ma-verifier/api/"
            "createAuthTicketBySToken",
            {"biz_name": "hk4e_global", "mid": mid, "stoken": stoken}, h)
        if int(obj.get("retcode", -1)) == 0:
            return str((obj.get("data") or {}).get("ticket") or "")
    except Exception:
        pass
    return ""


def bettergi_protocol() -> str:
    """读取 bettergi:// 协议注册的启动命令；未注册返回空串（胡桃也是先查再拉起）。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT,
                            r"bettergi\shell\open\command") as k:
            return str(winreg.QueryValueEx(k, "")[0] or "")
    except Exception:
        return ""


def launch_bettergi_by_uri() -> tuple:
    """胡桃的做法：Shell 打开 bettergi://start，等价于在 BetterGI 里点「启动」。"""
    if not bettergi_protocol():
        return False, "bettergi:// 协议未注册"
    try:
        os.startfile("bettergi://start")
        return True, ""
    except Exception as exc:
        return False, str(exc)


def _reg_key_for_exe(exe) -> str:
    """按本次要启动的 exe 判国服/国际服注册表键（胡桃按 TargetScheme.IsOversea 判，同一口径）。"""
    if os.path.basename(str(exe or "")).lower() == "genshinimpact.exe":
        return _REG_KEY_OS
    return _REG_KEY_CN


def set_windows_hdr(exe) -> tuple:
    """胡桃 RegistryInterop.SetWindowsHDR：往对应游戏的注册表写 WINDOWS_HDR_ON=1。

    胡桃只写 1、不写 0，关 HDR 交给游戏自己的画面设置，这里保持同一口径。
    """
    key = _reg_key_for_exe(exe)
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, _REG_HDR_VAL, 0, winreg.REG_DWORD, 1)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def launch_starward_playtime(exe) -> tuple:
    """胡桃 LaunchExecutionStarwardPlayTimeStatisticsHandler：拉起 starward://playtime/<biz>。"""
    biz = "hk4e_global" if _reg_key_for_exe(exe) == _REG_KEY_OS else "hk4e_cn"
    uri = "starward://playtime/" + biz
    try:
        os.startfile(uri)
        return True, uri
    except Exception as exc:
        return False, str(exc)


def launch_bettergi_exe(path) -> tuple:
    """胡桃的自定义路径分支：配了 BetterGI 主程序就直接起 exe，不再走 bettergi://start。"""
    exe = str(path or "").strip()
    if not exe:
        return False, "路径为空"
    if not os.path.isfile(exe):
        return False, "文件不存在"
    try:
        subprocess.Popen([exe], cwd=os.path.dirname(exe) or None)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def game_window_ready() -> bool:
    """游戏主窗口出现：胡桃在此时才拉起 BetterGI（原神窗口类名 UnityWndClass）。"""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return False
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        hit = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lparam):
            if not u32.IsWindowVisible(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(64)
            u32.GetClassNameW(hwnd, buf, 64)
            if buf.value == "UnityWndClass":
                hit.append(hwnd)
                return False
            return True

        u32.EnumWindows(_cb, 0)
        return bool(hit)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 自绘控件（零 QSS）
# ---------------------------------------------------------------------------
def _cv(key, t=None, fallback="C_TEXT"):
    """token 名或 "#RRGGBB" 直值 → QColor。

    主色（蓝/绿/红）按钮的文字恒白，调用方直接传 "#FFFFFF"：这类值不是
    token 名，_tk() 里查不到，必须原样直取，否则会 fallback 到 C_TEXT，
    浅色主题下变成 #303133 深灰，出现「蓝底深字」不可读。
    """
    t = _tk() if t is None else t
    if isinstance(key, str) and key.startswith("#"):
        return QColor(key)
    return QColor(t.get(key, t.get(fallback, "#FFFFFF")))


class _Label(QLabel):
    """纯 palette 上色的文字标签（切主题只需重设 palette）。"""

    def __init__(self, text="", size=11, bold=False, color_key="C_TEXT",
                 wrap=False, parent=None):
        super().__init__(text, parent)
        self._size = size
        self._bold = bold
        self._color_key = color_key
        if wrap:
            self.setWordWrap(True)
        self._apply()

    def set_color_key(self, key):
        self._color_key = key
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


class _FlatBtn(QAbstractButton):
    """自绘圆角按钮：常态 / 悬停 / 按下 / 禁用四态，颜色取自主题 token。"""

    def __init__(self, text, bg="C_ACC", hover="C_BTN_H", fg="#FFFFFF",
                 radius=4, font_px=11, pad_x=10, border=None, parent=None):
        super().__init__(parent)
        self.setText(text)
        self._bg, self._hover, self._fg = bg, hover, fg
        self._radius = radius
        self._font_px = font_px
        self._pad_x = pad_x
        self._border = border      # None 不描边；否则为 token 名
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self._apply()

    def set_colors(self, bg=None, hover=None, fg=None):
        """运行时切换配色（走主题 token），无 setStyleSheet。"""
        if bg is not None:
            self._bg = bg
        if hover is not None:
            self._hover = hover
        if fg is not None:
            self._fg = fg
        self.update()

    def _apply(self):
        f = self.font()
        f.setPixelSize(self._font_px)
        self.setFont(f)
        self.update()

    def sizeHint(self):
        fm = QFontMetrics(self.font())
        return QSize(fm.horizontalAdvance(self.text()) + 2 * self._pad_x + 2, 24)

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = float(self._radius)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if not self.isEnabled():
            bg, fg = QColor(t["C_DIS_BG"]), QColor(t["C_DIS_T"])
        else:
            fg = _cv(self._fg, t)
            if self.isDown():
                bg = QColor(t.get(self._hover, t["C_ACC"])).darker(112)
            elif self.underMouse():
                bg = QColor(t.get(self._hover, t["C_ACC"]))
            else:
                bg = QColor(t.get(self._bg, t["C_ACC"]))
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(rect, r, r)
        if self._border:
            p.setPen(QPen(QColor(t.get(self._border, t["C_LINE"])), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(rect, r, r)
        p.setPen(fg)
        p.drawText(self.rect(), Qt.AlignCenter, self.text())


class _Switch(QAbstractButton):
    """36x18 圆角开关：开=主色，关=深灰，滑块矩形，无动画（切主题不重绘整树）。"""

    def __init__(self, checked=False, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(bool(checked))
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(36, 18)
        self.setFocusPolicy(Qt.NoFocus)

    def _apply(self):
        self.update()

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rad = self.height() / 2.0
        rect = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        on = self.isChecked()
        # 配色对齐主程序 main.py 的 Switch：关态轨道两主题都给对比度足够的灰
        # （深 #3B3B3B / 浅 #D3D7DE）并描边，开态走主色蓝，滑块恒白。
        # 此前关态轨道用了 C_DIS_BG，浅色主题下 #F2F3F5 与卡片底几乎同值，
        # 关态开关近乎隐形，看着就像「样式不对」。
        if t.get("_dark"):
            off_bg, off_edge = "#3B3B3B", "#5A5A5A"
        else:
            off_bg, off_edge = "#D3D7DE", "#C0C4CC"
        p.setPen(QPen(QColor(t["C_EDIT"] if on else off_edge), 1))
        p.setBrush(QColor(t["C_EDIT"] if on else off_bg))
        p.drawRoundedRect(rect, rad, rad)
        d = self.height() - 6
        x = self.width() - d - 3 if on else 3
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(x, 3, d, d))


class _OptRow(QWidget):
    """下拉面板单行选项：自绘，hover 用 C_ITEM_H，选中用主色底白字。"""

    def __init__(self, text, index, owner, parent=None):
        super().__init__(parent)
        self._text = str(text)
        self._index = int(index)
        self._owner = owner
        self._hot = False
        self.setFixedHeight(24)
        self.setCursor(Qt.PointingHandCursor)

    def enterEvent(self, _e):
        self._hot = True
        self.update()

    def leaveEvent(self, _e):
        self._hot = False
        self.update()

    def _apply(self):
        self.update()

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        sel = self._owner.currentIndex() == self._index
        if sel or self._hot:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(t["C_EDIT"] if sel else t["C_ITEM_H"]))
            p.drawRoundedRect(QRectF(2.0, 1.0, self.width() - 4.0, self.height() - 2.0), 4, 4)
        f = self.font()
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(QColor("#FFFFFF" if sel else t["C_TEXT"]))
        fm = QFontMetrics(f)
        txt = fm.elidedText(self._text, Qt.ElideRight, max(0, self.width() - 16))
        p.drawText(QRectF(8.0, 0.0, self.width() - 16.0, float(self.height())),
                   Qt.AlignLeft | Qt.AlignVCenter, txt)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._owner._pick(self._index)
            return
        super().mouseReleaseEvent(e)


class _PopPanel(QFrame):
    """自绘圆角下拉面板（Qt.Popup 无边框，零 QSS）。"""

    def __init__(self, owner):
        super().__init__(owner, Qt.Popup | Qt.FramelessWindowHint
                         | Qt.NoDropShadowWindowHint)
        self._owner = owner
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._v = QVBoxLayout(self)
        self._v.setContentsMargins(6, 6, 6, 6)
        self._v.setSpacing(1)

    def _apply(self):
        for w in self.findChildren(QWidget):
            fn = getattr(w, "_apply", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        self.update()

    def hideEvent(self, e):
        super().hideEvent(e)
        try:
            self._owner.update()
        except Exception:
            pass

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor(t["C_LINE"]), 1))
        p.setBrush(QColor(t["C_ACC"]))
        p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0), 6, 6)


class _Combo(QAbstractButton):
    """自绘下拉：圆角 6 + 右侧三角，弹出面板同样自绘，主题切换只 update。

    API 对齐 QComboBox 常用子集（addItem / clear / findData / findText /
    currentIndex / currentData / currentText / setCurrentIndex），
    供本页替换原生 QComboBox，避免系统弹层与 QSS 配色不同步。
    """

    currentIndexChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items = []          # [(text, data)]
        self._cur = -1
        self._panel = None
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(26)
        self.setMinimumWidth(90)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.clicked.connect(self._toggle)

    # ---- 数据接口 ----
    def addItem(self, text, data=None):
        self._items.append((str(text), str(text) if data is None else data))
        if self._cur < 0:
            self._cur = 0
        self.update()

    def clear(self):
        self._items = []
        self._cur = -1
        self.update()

    def findData(self, data):
        for i, (_t, d) in enumerate(self._items):
            if d == data or str(d) == str(data):
                return i
        return -1

    def findText(self, text):
        for i, (t, _d) in enumerate(self._items):
            if t == text:
                return i
        return -1

    def currentIndex(self):
        return self._cur

    def setCurrentIndex(self, idx):
        try:
            idx = int(idx)
        except Exception:
            idx = -1
        if not self._items:
            idx = -1
        elif idx < 0:
            idx = 0
        elif idx >= len(self._items):
            idx = len(self._items) - 1
        if idx == self._cur:
            self.update()
            return
        self._cur = idx
        self.update()
        self.currentIndexChanged.emit(idx)

    def currentData(self):
        if 0 <= self._cur < len(self._items):
            return self._items[self._cur][1]
        return None

    def currentText(self):
        if 0 <= self._cur < len(self._items):
            return self._items[self._cur][0]
        return ""

    # ---- 主题 ----
    def _apply(self):
        self.update()
        if self._panel is not None and self._panel.isVisible():
            self._panel._apply()

    # ---- 绘制 ----
    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        opened = self._panel is not None and self._panel.isVisible()
        enabled = self.isEnabled()
        hot = self.underMouse() and not opened and enabled
        if not enabled:
            bg = t["C_DIS_BG"]
        elif hot or opened:
            bg = t["C_INPUT_H"]
        else:
            bg = t["C_INPUT"]
        p.setPen(QPen(QColor(t["C_EDIT"] if opened else t["C_LINE"]), 1))
        p.setBrush(QColor(bg))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 6, 6)
        # 右侧三角
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["C_TEXT_DIM"] if enabled else t["C_DIS_T"]))
        ax = w - 14.0
        ay = h / 2.0 - 2.0
        p.drawPolygon(QPolygonF([QPointF(ax, ay), QPointF(ax + 8.0, ay),
                                 QPointF(ax + 4.0, ay + 5.0)]))
        # 文本
        f = self.font()
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(QColor(t["C_TEXT"] if enabled else t["C_DIS_T"]))
        avail = max(0, w - 8 - 24)
        txt = QFontMetrics(f).elidedText(self.currentText(), Qt.ElideRight, avail)
        p.drawText(QRectF(8.0, 0.0, float(avail), float(h)),
                   Qt.AlignLeft | Qt.AlignVCenter, txt)

    # ---- 弹出 ----
    def _toggle(self):
        if self._panel is not None and self._panel.isVisible():
            self._panel.hide()
            self.update()
            return
        self._open()

    def _open(self):
        if not self._items:
            return
        if self._panel is None:
            self._panel = _PopPanel(self)
        else:
            while self._panel._v.count():
                it = self._panel._v.takeAt(0)
                w = it.widget()
                if w is not None:
                    w.setParent(None)
                    w.deleteLater()
        for i, (text, _d) in enumerate(self._items):
            self._panel._v.addWidget(_OptRow(text, i, self, self._panel))
        # 弹层宽度按最长项自适应：主控件为了排版必须窄，但选项里可能有长设备名，
        # 固定跟主控件同宽会被省略成「显示器 1 · 1920…」，看不出是哪块屏。
        f = self.font()
        f.setPixelSize(11)
        fm = QFontMetrics(f)
        need = max([fm.boundingRect(t).width() for t, _d in self._items] + [0]) + 24
        pw = max(self.width(), 120, min(int(need), 460))
        ph = min(len(self._items) * 25 + 12, 260)
        self._panel.setFixedSize(pw, ph)
        pos = self.mapToGlobal(QPoint(0, self.height() + 2))
        # 放宽后可能顶出屏幕右缘：贴边时改为右对齐控件，不再整块甩到屏幕外
        try:
            avail = self.screen().availableGeometry()
            if pos.x() + pw > avail.right():
                pos.setX(max(avail.left(), avail.right() - pw))
        except Exception:
            pass
        self._panel.move(pos)
        self._panel.show()
        self.update()

    def _pick(self, idx):
        if self._panel is not None:
            self._panel.hide()
        self.setCurrentIndex(idx)
        self.update()


class _Card(QWidget):
    """圆角卡片：31px 标题行（11px 粗体）+ 分隔线 + 内容体。"""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self._radius = 8
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        head = QWidget(self)
        head.setFixedHeight(31)
        hl = QHBoxLayout(head)
        hl.setContentsMargins(11, 0, 8, 0)
        hl.setSpacing(6)
        self.title_lb = _Label(title, size=11, bold=True, color_key="C_TEXT")
        hl.addWidget(self.title_lb)
        hl.addStretch(1)
        self.head_layout = hl
        self._head = head
        lay.addWidget(head)
        self.body = QWidget(self)
        self.body.setAttribute(Qt.WA_TranslucentBackground, True)
        self.v = QVBoxLayout(self.body)
        self.v.setContentsMargins(12, 8, 12, 10)
        self.v.setSpacing(6)
        lay.addWidget(self.body)

    def paintEvent(self, _e):
        t = _tk()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(t["C_LOG"]))
        p.drawRoundedRect(QRectF(0, 0, self.width(), self.height()),
                          float(self._radius), float(self._radius))
        p.setPen(QPen(QColor(128, 128, 128, 90), 1))
        p.drawLine(11, 31, self.width() - 11, 31)


def _style_input(w):
    """输入类控件只改 palette，不写 QSS。"""
    t = _tk()
    p = w.palette()
    p.setColor(QPalette.Base, QColor(t["C_INPUT"]))
    p.setColor(QPalette.Window, QColor(t["C_INPUT"]))
    p.setColor(QPalette.Button, QColor(t["C_INPUT"]))
    p.setColor(QPalette.Text, QColor(t["C_TEXT"]))
    p.setColor(QPalette.WindowText, QColor(t["C_TEXT"]))
    p.setColor(QPalette.ButtonText, QColor(t["C_TEXT"]))
    p.setColor(QPalette.Highlight, QColor(t["C_EDIT"]))
    p.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
    p.setColor(QPalette.Disabled, QPalette.Text, QColor(t["C_DIS_T"]))
    p.setColor(QPalette.Disabled, QPalette.Base, QColor(t["C_DIS_BG"]))
    w.setPalette(p)
# ---------------------------------------------------------------------------
# 页面（布局对标胡桃工具箱「启动游戏」页，胡桃没有的控件一律不加）
# ---------------------------------------------------------------------------
class GameLaunchPage(QWidget):
    """「启动游戏」页：游戏路径 + 启动/结束进程、账号、启动参数、自动化任务。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._last_dark = _theme_dark()
        self._cfg = load_cfg()
        self._wait_started_at = 0.0
        self._pending_bettergi = False
        self._bg_pending = False
        self._bg_deadline = 0.0
        # 界面上当前显示的运行状态：按钮文本与点击行为都以它为准，绝不各判一套
        self._ui_running = False
        # 本轮启动实际看到的进程 PID：登录态守卫只等这几个，不再按进程名问
        self._launch_pids = []
        self._guard_timer = None
        self._build()
        self._apply_theme()
        self._hook_theme()
        self._timers()

    # ---------------- 构建 ----------------
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setAttribute(Qt.WA_TranslucentBackground, True)
        self._scroll.viewport().setAutoFillBackground(False)

        body = QWidget()
        body.setAttribute(Qt.WA_TranslucentBackground, True)
        v = QVBoxLayout(body)
        v.setContentsMargins(12, 6, 12, 6)
        v.setSpacing(8)

        v.addWidget(self._head())
        v.addWidget(self._card_server())
        v.addWidget(self._card_account())
        v.addWidget(self._card_params())
        v.addWidget(self._card_auto())
        v.addStretch(1)

        self._scroll.setWidget(body)
        root.addWidget(self._scroll)

    def _row(self, label, widget, label_w=76, hint=None):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        lb = _Label(label, size=11, color_key="C_TEXT_DIM")
        lb.setFixedWidth(label_w)
        row.addWidget(lb)
        row.addWidget(widget, 1)
        if hint:
            row.addWidget(_Label(hint, size=11, color_key="C_HINT"))
        return row

    def _switch_row(self, text, checked, hint=None):
        """开关行：胡桃的每项参数都是一个开关 + 说明文字。"""
        sw = _Switch(bool(checked))
        sw.toggled.connect(lambda *_: self._save_ui())
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(sw)
        row.addWidget(_Label(text, size=11, color_key="C_TEXT"))
        row.addStretch(1)
        if hint:
            row.addWidget(_Label(hint, size=11, color_key="C_HINT"))
        return sw, row

    def _head(self):
        """页首：游戏名 + 运行状态 + 提示 + 右上角启动/结束进程；下一行游戏路径。"""
        wrap = QWidget(self)
        wrap.setAttribute(Qt.WA_TranslucentBackground, True)
        v = QVBoxLayout(wrap)
        v.setContentsMargins(12, 6, 12, 0)
        v.setSpacing(8)

        r1 = QHBoxLayout()
        r1.setSpacing(8)
        r1.addWidget(_Label("原神", size=15, bold=True))
        self.lab_state = _Label("未运行", size=11, color_key="C_HINT")
        r1.addWidget(self.lab_state)
        self.lab_msg = _Label("", size=11, color_key="C_HINT")
        r1.addWidget(self.lab_msg, 1)
        self.btn_launch = _FlatBtn("启动游戏", bg="C_EDIT", hover="C_ADD",
                                   fg="#FFFFFF", border=None, pad_x=18)
        self.btn_launch.setFixedHeight(30)
        self.btn_launch.clicked.connect(self._on_launch_clicked)
        r1.addWidget(self.btn_launch)
        v.addLayout(r1)

        self.lab_path = _Label("", size=11, color_key="C_HINT")
        v.addWidget(self.lab_path)
        self._refresh_path()
        return wrap

    def _card_server(self):
        """服务器：当前状态（只读）+ 启动时切换目标 + B 服组件安装/移除。

        只改游戏目录 config.ini 的 channel / sub_channel，不碰其它键。
        国际服不在下拉框里：它需要独立客户端资源，本工具不做跨区服转换。
        """
        card = _Card("服务器", self)

        # 当前服务器：只读，来自游戏目录 config.ini（读不到就显示原因）
        self.lab_server_now = _Label("", size=11, color_key="C_HINT")
        card.v.addWidget(self.lab_server_now)

        # 启动时切换：默认「不干预」，选中只存配置，不立即改文件
        self.cb_server = _Combo()
        self.cb_server.addItem("不干预（保持现状）", "")
        for _key, _v in _SERVER_SCHEMES.items():
            if _key == "oversea":
                continue
            self.cb_server.addItem(_v[3], _key)
        _cur_srv = str(self._cfg.get("server") or "")
        _idx = self.cb_server.findData(_cur_srv)
        self.cb_server.setCurrentIndex(_idx if _idx >= 0 else 0)
        self.cb_server.currentIndexChanged.connect(lambda *_: self._on_server_changed())
        card.v.addLayout(self._row("启动时切换", self.cb_server))

        # B 服组件状态（只读）
        self.lab_bili = _Label("", size=11, color_key="C_HINT")
        card.v.addWidget(self.lab_bili)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.btn_bili_install = _FlatBtn("安装B服组件", bg="C_EDIT", hover="C_ADD",
                                         fg="#FFFFFF", border=None, pad_x=12)
        self.btn_bili_install.setFixedHeight(24)
        self.btn_bili_install.clicked.connect(self._on_install_bili)
        row.addWidget(self.btn_bili_install)

        self.btn_bili_remove = _FlatBtn("移除B服组件", bg="C_EDIT", hover="C_DEL",
                                        fg="#FFFFFF", border=None, pad_x=12)
        self.btn_bili_remove.setFixedHeight(24)
        self.btn_bili_remove.clicked.connect(self._on_remove_bili)
        row.addWidget(self.btn_bili_remove)
        row.addStretch(1)
        card.v.addLayout(row)

        self._refresh_server()
        return card

    def _refresh_server(self):
        """刷新「当前服务器」与「B 服组件」两行只读显示。"""
        lab_now = getattr(self, "lab_server_now", None)
        if lab_now is not None:
            exe = _game_exe()
            if not exe:
                lab_now.setText("当前服务器：未配置游戏路径")
                lab_now.set_color_key("C_HINT")
            else:
                info = read_game_channel(exe)
                if info["error"]:
                    lab_now.setText("当前服务器：读取失败（{}）".format(info["error"]))
                    lab_now.set_color_key("C_DEL")
                else:
                    nm = ""
                    for _k, _v in _SERVER_SCHEMES.items():
                        if (str(_v[0]) == info["channel"]
                                and str(_v[1]) == info["sub_channel"]
                                and bool(_v[2]) == bool(info["is_oversea"])):
                            nm = _v[3]
                            break
                    lab_now.setText("当前服务器：{}（channel={} / sub_channel={}）".format(
                        nm or "未收录的渠道", info["channel"] or "?", info["sub_channel"] or "?"))
                    lab_now.set_color_key("C_TEXT" if nm else "C_HINT")

        lab_bili = getattr(self, "lab_bili", None)
        if lab_bili is None:
            return
        exe = _game_exe()
        if not exe:
            lab_bili.setText("B服组件：未知（未配置游戏路径）")
            lab_bili.set_color_key("C_HINT")
            return
        st = bili_sdk_state(exe)
        if st["installed"]:
            extra = "" if st["version_file"] else "（缺 sdk_pkg_version）"
            lab_bili.setText("B服组件：已安装{}".format(extra))
            lab_bili.set_color_key("C_ADD")
        else:
            miss = []
            if not st["dll"]:
                miss.append("PCGameSDK.dll")
            if not st["blplatform"]:
                miss.append("BLPlatform64")
            lab_bili.setText("B服组件：未安装（缺 {}）".format("、".join(miss)))
            lab_bili.set_color_key("C_HINT")

    def _on_server_changed(self):
        self._save_ui()
        self._refresh_server()

    def _on_install_bili(self):
        """选择本地官方 zip 安装 B 服组件（不联网下载）。"""
        if game_running():
            self._note("游戏正在运行，请先结束游戏再安装 B 服组件", True)
            return
        exe = _game_exe()
        if not exe or not os.path.isfile(exe):
            self._note("未找到游戏主程序，请先在设置里配置原神路径", True)
            return
        path, _sel = QFileDialog.getOpenFileName(
            self, "选择 B 服组件压缩包", "", "压缩包 (*.zip);;所有文件 (*.*)")
        if not path:
            return
        self._note("正在安装 B 服组件，请稍候…")
        try:
            from PySide6.QtWidgets import QApplication
            QApplication.processEvents()
        except Exception:
            pass
        ok, msg = install_bili_sdk_from_zip(exe, path)
        self._note(msg, not ok)
        self._refresh_server()

    def _on_remove_bili(self):
        """移除 B 服组件（先备份到 data/game_launch_backup/bili_sdk/ 再删）。"""
        if game_running():
            self._note("游戏正在运行，请先结束游戏再移除 B 服组件", True)
            return
        exe = _game_exe()
        if not exe or not os.path.isfile(exe):
            self._note("未找到游戏主程序，请先在设置里配置原神路径", True)
            return
        ok, msg = uninstall_bili_sdk(exe)
        self._note(msg, not ok)
        self._refresh_server()

    def _card_account(self):
        """账号：检测账号（保存当前登录状态）+ 账号切换。"""
        card = _Card("账号", self)
        btn = _FlatBtn("检测账号", bg="C_EDIT", hover="C_ADD", fg="#FFFFFF",
                       border=None, pad_x=12)
        btn.setFixedHeight(24)
        btn.clicked.connect(self._on_detect_account)
        card.head_layout.addWidget(btn)

        self.cb_acct = _Combo()
        self.cb_acct.currentIndexChanged.connect(lambda *_: self._on_acct_changed())
        row = self._row("账号切换", self.cb_acct)

        # 改名 / 删除：与胡桃的 ModifyGameAccountCommand、
        # RemoveGameAccountCommand 对应，让用户能自定义并维护账号名称。
        self.btn_acct_edit = _FlatBtn("改名", bg="C_EDIT", hover="C_ADD",
                                      fg="#FFFFFF", border=None, pad_x=10)
        self.btn_acct_edit.setFixedHeight(24)
        self.btn_acct_edit.clicked.connect(self._on_rename_account)
        row.addWidget(self.btn_acct_edit)

        self.btn_acct_del = _FlatBtn("删除", bg="C_EDIT", hover="C_DEL",
                                     fg="#FFFFFF", border=None, pad_x=10)
        self.btn_acct_del.setFixedHeight(24)
        self.btn_acct_del.clicked.connect(self._on_remove_account)
        row.addWidget(self.btn_acct_del)

        card.v.addLayout(row)
        return card

    def _param_row(self, text, checked, widget=None, flag=None):
        """参数行：开关 + 参数名 + 参数控件 + 右侧原始参数（与胡桃逐项一致）。"""
        sw = _Switch(bool(checked))
        sw.toggled.connect(lambda *_: self._save_ui())
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(sw)
        lb = _Label(text, size=11, color_key="C_TEXT")
        lb.setFixedWidth(76)
        row.addWidget(lb)
        if widget is not None:
            row.addWidget(widget)
        row.addStretch(1)
        if flag:
            fw = _Label(flag, size=11, color_key="C_HINT")
            fw.setFixedWidth(158)
            fw.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            row.addWidget(fw)
        return sw, row

    def _card_params(self):
        """启动参数：米游社登录 + 胡桃同款全部参数（独占全屏 / 全屏 / 无边框 /
        平台类型 / 分辨率 / 宽 / 高 / 显示器）。"""
        card = _Card("启动参数", self)

        self.sw_mihoyo, row = self._switch_row("使用米游社 / HoYoLAB 登录",
                                              self._cfg.get("mihoyo_login"))
        card.v.addLayout(row)

        # 命令行参数总开关：等价胡桃 AreCommandLineArgumentsEnabled，关掉后整串不拼、票据也不传
        self.sw_args, row = self._param_row(
            "命令行参数", self._cfg.get("args_on", True), None, "总开关")
        self.sw_args.toggled.connect(lambda *_: self._apply_args_enabled())
        card.v.addLayout(row)

        # 以下顺序与胡桃 GameProcessFactory.CreateForDefault 的拼装顺序一致
        self.sw_popup, row = self._param_row(
            "无边框", self._cfg.get("popup"), None, "-popupwindow")
        card.v.addLayout(row)
        self.sw_exclusive, row = self._param_row(
            "独占全屏", self._cfg.get("exclusive"), None, "-window-mode exclusive")
        card.v.addLayout(row)
        self.sw_fullscreen, row = self._param_row(
            "全屏", self._cfg.get("fullscreen"), None, "-screen-fullscreen")
        card.v.addLayout(row)

        # -platform_type：胡桃是下拉框，取值只能是枚举名
        self.cb_ptype = _Combo()
        for _name in _PLATFORM_TYPES:
            self.cb_ptype.addItem(_name, _name)
        self.cb_ptype.setFixedWidth(190)
        _cur_pt = str(self._cfg.get("platform_type") or "PC")
        self.cb_ptype.setCurrentIndex(max(0, self.cb_ptype.findData(_cur_pt)))
        self.cb_ptype.currentIndexChanged.connect(lambda *_: self._save_ui())
        self.sw_ptype, row = self._param_row(
            "平台类型", self._cfg.get("platform_on"), self.cb_ptype, "-platform_type")
        card.v.addLayout(row)

        # 分辨率：胡桃是「宽高比历史」下拉，选中即回填宽高
        res_row = QHBoxLayout()
        res_row.setContentsMargins(0, 0, 0, 0)
        res_row.setSpacing(8)
        res_row.addSpacing(44)  # 与上方开关列对齐（开关 36 + 间距 8）
        lb = _Label("分辨率", size=11, color_key="C_TEXT_DIM")
        lb.setFixedWidth(76)
        res_row.addWidget(lb)
        self.cb_res = _Combo()
        self._fill_res_combo()
        self.cb_res.setFixedWidth(150)
        self.cb_res.currentIndexChanged.connect(lambda *_: self._on_res_changed())
        res_row.addWidget(self.cb_res)
        res_row.addStretch(1)
        fw = _Label("快捷设置分辨率", size=11, color_key="C_HINT")
        fw.setFixedWidth(158)
        fw.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        res_row.addWidget(fw)
        card.v.addLayout(res_row)

        # -screen-width / -screen-height：各自独立开关 + 输入框
        self.ed_w = QLineEdit(str(self._cfg.get("width") or ""))
        self.ed_h = QLineEdit(str(self._cfg.get("height") or ""))
        for ed, ph in ((self.ed_w, "如 1920"), (self.ed_h, "如 1080")):
            ed.setPlaceholderText(ph)
            ed.setFixedHeight(26)
            ed.setFixedWidth(110)
            ed.editingFinished.connect(self._save_ui)
        self.sw_w, row = self._param_row(
            "宽度", self._cfg.get("w_on"), self.ed_w, "-screen-width")
        card.v.addLayout(row)
        self.sw_h, row = self._param_row(
            "高度", self._cfg.get("h_on"), self.ed_h, "-screen-height")
        card.v.addLayout(row)

        # -monitor：胡桃没有「自动」项，默认第一个显示器，未选时兜底传 1
        # 显示文本只放人话（型号名 / 序号 + 分辨率），设备路径 \\.\DISPLAY1 收进悬停提示
        self.cb_mon = _Combo()
        mons = list_monitors()
        dup_names = {}
        for mon in mons:
            nm = str(mon.get("name") or "").strip()
            if nm:
                dup_names[nm] = dup_names.get(nm, 0) + 1
        mon_tips = {}
        for mon in mons:
            self.cb_mon.addItem(_monitor_label(mon, len(mons), dup_names),
                                str(mon["index"]))
            mon_tips[str(mon["index"])] = "%d · %s · %d×%d%s" % (
                mon["index"], mon.get("device") or "未知设备",
                mon["width"], mon["height"],
                "（主屏）" if mon["primary"] else "")
        cur_mon = str(self._cfg.get("monitor") or "1")
        if self.cb_mon.findData(cur_mon) < 0:
            # 配置里的序号在当前机器上找不到对应屏（换过显示器 / 拔掉了）
            self.cb_mon.addItem("%s · 未检测到" % cur_mon, cur_mon)
        self.cb_mon.setFixedWidth(190)
        self.cb_mon.setCurrentIndex(max(0, self.cb_mon.findData(cur_mon)))
        self.cb_mon.currentIndexChanged.connect(lambda *_: self._save_ui())

        def _sync_mon_tip(*_):
            """主文本放不下时，悬停仍能看到完整设备信息。"""
            d = str(self.cb_mon.currentData() or "")
            self.cb_mon.setToolTip(mon_tips.get(d) or self.cb_mon.currentText())

        self.cb_mon.currentIndexChanged.connect(_sync_mon_tip)
        _sync_mon_tip()
        self.sw_mon, row = self._param_row(
            "显示器", self._cfg.get("mon_on"), self.cb_mon, "-monitor")
        card.v.addLayout(row)

        # 胡桃 WindowsHDR handler 同款：启动前写 WINDOWS_HDR_ON=1（不是命令行参数，
        # 所以不受命令行总开关禁用）
        self.sw_hdr, row = self._param_row(
            "Windows HDR", self._cfg.get("hdr_on", False), None, _REG_HDR_VAL)
        card.v.addLayout(row)

        # 提权启动：默认关闭。游戏跑在管理员权限下时，普通权限的 BetterGI 联动会
        # 取不到窗口、注入失败，所以只在确实需要时手动打开。
        self.sw_elevate, row = self._param_row(
            "管理员启动", self._cfg.get("elevate", False), None, "runas 提权")
        card.v.addLayout(row)

        # 启动后收起主窗口：游戏全屏时主窗口留着只占任务栏，退出后再放回来。
        self.sw_hidewin, row = self._param_row(
            "启动后隐藏主窗口", self._cfg.get("hide_on_launch", False), None,
            "游戏退出后恢复")
        card.v.addLayout(row)

        # 总开关关闭时禁用全部参数控件（等价胡桃 SettingsExpander.ItemsEnabled）
        self._arg_ctrls = [self.sw_popup, self.sw_exclusive, self.sw_fullscreen,
                           self.sw_ptype, self.cb_ptype, self.cb_res,
                           self.sw_w, self.ed_w, self.sw_h, self.ed_h,
                           self.sw_mon, self.cb_mon]
        self._apply_args_enabled()
        return card

    def _apply_args_enabled(self):
        """命令行参数总开关：关闭后禁用全部参数控件（同胡桃 ItemsEnabled）。"""
        try:
            on = bool(self.sw_args.isChecked())
        except Exception:
            return
        for w in getattr(self, "_arg_ctrls", []) or []:
            try:
                w.setEnabled(on)
            except Exception:
                pass

    def _fill_res_combo(self):
        """分辨率下拉：胡桃式宽高比历史（每次启动自动追加当前宽高）。"""
        self.cb_res.clear()
        w = str(self._cfg.get("width") or "").strip()
        h = str(self._cfg.get("height") or "").strip()
        cur = "%sx%s" % (w, h) if (w.isdigit() and h.isdigit()) else ""
        hist = [s for s in (self._cfg.get("aspect_ratios") or [])
                if isinstance(s, str) and "x" in s]
        if cur and cur not in hist:
            hist = [cur] + hist
        self.cb_res.addItem("自定义", "custom")
        for s in hist:
            sw_, sh_ = s.split("x", 1)
            if sw_.isdigit() and sh_.isdigit():
                self.cb_res.addItem("%s×%s" % (sw_, sh_), s)
        self.cb_res.setCurrentIndex(max(0, self.cb_res.findData(cur)) if cur else 0)

    def _on_res_changed(self):
        """分辨率下拉：选中历史宽高即回填宽高（同胡桃，只改宽高值不动开关）。"""
        data = str(self.cb_res.currentData() or "custom")
        if data != "custom" and "x" in data:
            w, h = data.split("x", 1)
            if w.isdigit() and h.isdigit():
                self.ed_w.setText(w)
                self.ed_h.setText(h)
        self._save_ui()

    def _card_auto(self):
        """自动化任务：Better GI 联动 + 外部工具挂接（口径与胡桃 handler 一致）。"""
        card = _Card("自动化任务", self)
        self.sw_bettergi, row = self._switch_row(
            "Better GI 联动", self._cfg.get("bettergi", True))
        card.v.addLayout(row)

        # 胡桃的分支：配了主程序就直接起 exe，没配才走 bettergi://start
        self.ed_bgpath = QLineEdit()
        self.ed_bgpath.setText(str(self._cfg.get("bettergi_exe") or ""))
        self.ed_bgpath.setPlaceholderText("留空则通过 bettergi://start 协议触发")
        self.ed_bgpath.setFixedHeight(26)
        _style_input(self.ed_bgpath)
        self.ed_bgpath.editingFinished.connect(lambda: self._save_ui())
        card.v.addLayout(self._row("BetterGI 路径", self.ed_bgpath, 96))

        self.lab_bettergi = _Label("", size=11, color_key="C_HINT", wrap=True)
        card.v.addWidget(self.lab_bettergi)

        # 胡桃 Starward 时长统计 handler 同款：进程起来后拉起 starward://playtime/<biz>
        self.sw_starward, row = self._switch_row(
            "Starward 时长统计", self._cfg.get("starward_pt", False))
        card.v.addLayout(row)
        self._refresh_bettergi_hint()
        return card

    def _refresh_bettergi_hint(self):
        """说明联动方式：配了主程序就直接起 exe，没配才走 bettergi://start（同胡桃）。"""
        _ed = getattr(self, "ed_bgpath", None)
        _p = str(_ed.text() or "").strip() if _ed is not None else ""
        if not _p:
            _p = str(self._cfg.get("bettergi_exe") or "").strip()
        if _p:
            if os.path.isfile(_p):
                self.lab_bettergi.setText("游戏窗口出现后直接启动：{}".format(_p))
                self.lab_bettergi.set_color_key("C_HINT")
            else:
                self.lab_bettergi.setText(
                    "填写的 BetterGI 路径不存在，仍会回退到 bettergi://start")
                self.lab_bettergi.set_color_key("C_DEL")
            return
        cmd = bettergi_protocol()
        exe = _bettergi_exe() or cmd
        if cmd:
            self.lab_bettergi.setText(
                "游戏窗口出现后通过 bettergi://start 触发 BetterGI 启动：{}".format(exe))
            self.lab_bettergi.set_color_key("C_HINT")
        else:
            self.lab_bettergi.setText(
                "未检测到 bettergi:// 协议注册，请先安装并启动一次 Better Genshin Impact")
            self.lab_bettergi.set_color_key("C_DEL")

    def _ask_text(self, title, label, default=""):
        """文本输入：主程序已加载就用它的深色输入框，取不到回退原生对话框。"""
        mod = _main_module()
        fn = getattr(getattr(mod, "QInputDialog2", None), "get_text", None)
        if callable(fn):
            try:
                return fn(self, title, label, default)
            except Exception:
                pass
        txt, ok = QInputDialog.getText(self, title, label, text=default)
        return txt, ok

    # ---------------- 主题 ----------------
    def _hook_theme(self):
        mod = _main_module()
        tm = getattr(mod, "ThemeManager", None)
        _hooked = False
        if tm is not None:
            try:
                sig = getattr(tm.instance(), "theme_changed", None)
                if sig is not None:
                    sig.connect(lambda *_: self._apply_theme())
                    _hooked = True
            except Exception:
                pass
        # 兜底轮询：仅在信号缺失时才启动。
        # 信号存在时本页由 theme_changed 与主窗口 _refresh_theme_pages()
        # 同步驱动，1.2s 轮询纯属多余，且会让本页比主窗口其它区域晚一拍
        # 上色（切换主题时可见「这页先变、那页后变」）。
        if _hooked:
            self._theme_timer = None
            return
        self._theme_timer = QTimer(self)
        self._theme_timer.setInterval(1200)
        self._theme_timer.timeout.connect(self._poll_theme)
        self._theme_timer.start()

    def _poll_theme(self):
        d = _theme_dark()
        if d != self._last_dark:
            self._apply_theme()

    def _apply_theme(self):
        """重设 palette 并 update：全程不走 setStyleSheet，切主题零样式重算。"""
        self._last_dark = _theme_dark()
        for w in self.findChildren(QWidget):
            fn = getattr(w, "_apply", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
            elif isinstance(w, (QLineEdit, QComboBox)):
                _style_input(w)
        self._scroll.viewport().setAutoFillBackground(False)
        self._scroll.setPalette(self.palette())
        self.update()

    # ---------------- 定时器 / 状态 ----------------
    def _timers(self):
        # 进程状态由 _GameWatcher 事件驱动（句柄等退出，毫秒级）；
        # 这个定时器只做兜底重放，不再承担「发现进程」的职责
        self._state_timer = QTimer(self)
        self._state_timer.setInterval(3000)
        self._state_timer.timeout.connect(self._refresh_state)
        self._state_timer.start()
        self._watcher = _GameWatcher(self)
        self._watcher.changed.connect(self._on_watcher_changed)
        self._watcher.started.connect(self._on_watcher_started)
        self._watcher.finished.connect(self._on_game_finished)
        self._watcher.start()
        self.destroyed.connect(self._watcher.stop)
        QTimer.singleShot(120, self._bootstrap)

    def showEvent(self, ev):
        """切到本页时才轮询进程状态，隐藏期间不做任何进程枚举。"""
        super().showEvent(ev)
        self._refresh_path()
        QTimer.singleShot(0, self._refresh_state)

    def _bootstrap(self):
        self._refresh_path()
        self._load_accounts()
        self._refresh_state()

    def _load_accounts(self):
        backups = list_backups()
        cur = str(self._cfg.get("acct") or "")
        self.cb_acct.blockSignals(True)
        self.cb_acct.clear()
        self.cb_acct.addItem("不切换（保持当前登录状态）", "")
        for b in backups:
            # 三类文件在同一个下拉框里，必须一眼分得清：
            #   命名档案 → 直接显示账号名
            #   未认领   → 加「未认领」前缀，是保底存下来的陌生登录态
            #   临时快照 → 加「快照」前缀，会被自动清剪，仅供临时回退
            nm = b["name"]
            if nm.startswith(_UNCLAIMED_PREFIX):
                text = "未认领 " + nm[len(_UNCLAIMED_PREFIX):]
            elif nm.startswith(_SNAP_PREFIX):
                text = "快照 " + nm[len(_SNAP_PREFIX):]
            else:
                text = nm
            self.cb_acct.addItem(text, "file:" + b["path"])
        idx = self.cb_acct.findData(cur) if cur else 0
        self.cb_acct.setCurrentIndex(idx if idx >= 0 else 0)
        self.cb_acct.blockSignals(False)


    def _selected_mihoyo(self):
        """与胡桃一致：启动页不提供账号下拉，直接用主程序当前登录的米游社账号。"""
        accs = [a for a in mihoyo_accounts() if a.get("ok")]
        if not accs:
            return None
        want = ""
        try:
            with open(_MAIN_CFG_PATH, "r", encoding="utf-8") as f:
                want = str(((json.load(f).get("login") or {}).get("current_account")) or "")
        except Exception:
            want = ""
        if want:
            for a in accs:
                if want in (str(a.get("ltuid") or ""), str(a.get("name") or "")):
                    return a
        return accs[0]


    def _save_ui(self):
        """任何控件改动即时落盘，不依赖点「启动游戏」才保存。"""
        try:
            self._cfg = self._cfg_from_ui()
            save_cfg(self._cfg)
        except Exception:
            pass

    def _on_acct_changed(self):
        self._save_ui()

    def _on_detect_account(self):
        """检测账号：把当前注册表里的登录状态存成账号记录，供以后一键切换。"""
        if game_running():
            self._note("请先退出游戏再检测账号：登录态要等游戏退出后才会写进注册表", True)
            return
        blob = read_sdk()
        if not blob:
            self._note("未检测到登录状态，请先在游戏里登录一次", True)
            return
        if not _sdk_shape_ok(blob):
            self._note("当前登录状态长度 {} 字节与游戏版本不匹配".format(len(blob)), True)
            return
        default = "acct_" + time.strftime("%m%d_%H%M")
        name, ok = self._ask_text("检测账号", "为该账号命名：", default)
        if not ok:
            return
        name = re.sub(r'[\\/:*?"<>|\s]+', "_", (name or "").strip()) or default
        try:
            os.makedirs(_BAK_DIR, exist_ok=True)
            path = os.path.join(_BAK_DIR, "{}.bin".format(name))
            # 名称由用户自己起，可能撞已有存档，覆盖前必须先问一声
            if os.path.exists(path) and not self._confirm(
                    "名称重复",
                    "已存在名为「{}」的账号，是否覆盖原来的存档？".format(name),
                    ok_text="覆盖"):
                return
            with open(path, "wb") as f:
                f.write(blob)
        except Exception as exc:
            self._note("保存账号失败：{}".format(exc), True)
            return
        self._load_accounts()
        idx = self.cb_acct.findData("file:" + path)
        if idx >= 0:
            self.cb_acct.setCurrentIndex(idx)
        self._note("已保存账号：{}".format(name))

    # ------------------------------------------------------------------
    # 账号存档维护：改名 / 删除
    # 对应胡桃的 ModifyGameAccountCommand 与 RemoveGameAccountCommand，
    # 让用户自己起的名字事后也能改、能删，三个来源的账号才不会混淆。
    # ------------------------------------------------------------------
    def _cur_backup(self):
        """当前选中的账号存档：返回 (path, name)；选中「不切换」时返回 (None, "")。"""
        data = str(self.cb_acct.currentData() or "")
        if not data.startswith("file:"):
            return None, ""
        path = data[len("file:"):]
        return path, os.path.splitext(os.path.basename(path))[0]

    def _confirm(self, title, text, ok_text="确认删除"):
        """确认弹窗：用主程序深色 _ConfirmDlg，取不到回退原生 QMessageBox。"""
        mod = _main_module()
        cls = getattr(mod, "_ConfirmDlg", None) if mod is not None else None
        if cls is not None and hasattr(cls, "ask"):
            try:
                return bool(cls.ask(self, title, text, ok_text=ok_text))
            except Exception:
                pass
        from PySide6.QtWidgets import QMessageBox
        return QMessageBox.question(self, title, text) == QMessageBox.Yes

    def _on_rename_account(self):
        """改名：只重命名账号存档文件，不动注册表、不动游戏登录态。"""
        path, old = self._cur_backup()
        if not path:
            self._note("请先在下拉框里选一个已保存的账号再改名", True)
            return
        name, ok = self._ask_text("重命名账号", "新的账号名称：", old)
        if not ok:
            return
        name = re.sub(r'[\\/:*?"<>|\s]+', "_", (name or "").strip())
        if not name:
            return
        if name == old:
            self._note("名称未变化")
            return
        new_path = os.path.join(os.path.dirname(path), "{}.bin".format(name))
        if os.path.exists(new_path):
            self._note("已存在同名账号：{}".format(name), True)
            return
        try:
            os.rename(path, new_path)
        except Exception as exc:
            self._note("改名失败：{}".format(exc), True)
            return
        self._load_accounts()
        idx = self.cb_acct.findData("file:" + new_path)
        if idx >= 0:
            self.cb_acct.setCurrentIndex(idx)   # 顺带触发 _save_ui 落盘新路径
        else:
            self._save_ui()
        self._note("已改名为：{}".format(name))

    def _on_remove_account(self):
        """删除：删掉账号存档文件，不动注册表里的当前登录状态。"""
        path, name = self._cur_backup()
        if not path:
            self._note("请先在下拉框里选一个已保存的账号再删除", True)
            return
        if not self._confirm("删除账号", "确定删除账号「{}」吗？".format(name)):
            return
        try:
            os.remove(path)
        except Exception as exc:
            self._note("删除失败：{}".format(exc), True)
            return
        self._load_accounts()
        self._save_ui()
        self._note("已删除账号：{}".format(name))

    def _refresh_state(self):
        """兜底重放：运行状态由监视器事件驱动，这里只把当前值刷到界面。"""
        self._apply_running(self._watcher.running)

    def _on_watcher_changed(self, running, pids):
        self._apply_running(running)

    def _on_watcher_started(self, pids):
        """本轮启动看到的第一批进程：登录态守卫只认这几个 PID。"""
        if (getattr(self, "_pending_archive_acct", None) or
                getattr(self, "_restore_sdk_blob", None) is not None):
            self._launch_pids = list(pids)

    def _main_window(self):
        """拿到承载本页的主窗口；本页自己就是顶层窗口时返回 None。"""
        try:
            w = self.window()
        except Exception:
            return None
        return w if w is not self else None

    def _maybe_hide_window(self):
        """启动游戏后收起主窗口：游戏全屏时它留着只占任务栏和内存。

        两个前提：开关打开；托盘图标在位。托盘是唤回窗口的唯一入口，没有它就把
        窗口藏起来，用户会以为程序没了。窗口用 hide 而不是销毁重建——主窗口构造
        里注册了全局热键、便签轮询、托盘和调度器，真销毁再建会把这些重复拉起。
        """
        if not bool(self._cfg.get("hide_on_launch")):
            return
        w = self._main_window()
        if w is None:
            return
        if getattr(w, "_tray", None) is None:
            self._note("未启用托盘图标，跳过隐藏主窗口")
            return
        if not w.isVisible():
            return
        try:
            w.hide()
            self._hidden_by_launch = True
            self._note("主窗口已收起，游戏退出后自动恢复（也可从托盘打开）")
        except Exception:
            self._hidden_by_launch = False

    def _maybe_show_window(self):
        """游戏退出后把收起的主窗口放回来；没藏过就什么也不做。"""
        if not getattr(self, "_hidden_by_launch", False):
            return
        self._hidden_by_launch = False
        w = self._main_window()
        if w is None:
            return
        try:
            w.show()
            w.setWindowState(w.windowState() & ~Qt.WindowMinimized)
            w.raise_()
            w.activateWindow()
        except Exception:
            pass

    def _on_game_finished(self):
        """本次会话的进程全退了：立刻收尾，不再等 5 秒轮询。

        以前靠「还有没有叫这名字的进程」判退出，关了立刻重开就会一直看到有进程，
        归档和还原永远等不到收尾；现在只等本次启动那几个 PID 退出。
        """
        if (getattr(self, "_pending_archive_acct", None) or
                getattr(self, "_restore_sdk_blob", None) is not None):
            self._stop_guard_timer()
            self._launch_pids = []
            self._finish_launch_guard()
        self._maybe_show_window()

    def _apply_running(self, running):
        """运行状态刷到界面。按钮文本与点击行为都以 _ui_running 为准，不各判一套。"""
        running = bool(running)
        if not running:
            # 监视器「没进程」时每 2 秒才重扫一次，这中间新起的进程用实时枚举补上，
            # 否则界面写着「启动游戏」、点下去却走结束进程分支
            running = game_running()
        self._ui_running = running
        self.lab_state.setText("运行中" if running else "未运行")
        self.lab_state.set_color_key("C_ADD" if running else "C_HINT")
        self.btn_launch.setText("结束进程" if running else "启动游戏")
        # 运行中=结束进程（红），未运行=启动游戏（蓝，原样不动）
        if running:
            self.btn_launch.set_colors(bg="C_DEL", hover="C_DEL")
        else:
            self.btn_launch.set_colors(bg="C_EDIT", hover="C_ADD")
        # 运行中禁改服务器与增删 B 服组件：
        # config.ini 会被 HoYoKProtect.sys 回写，Plugins 下的 dll 也被进程占用
        if getattr(self, "_last_running", None) is not running:
            self._last_running = running
            for _attr in ("cb_server", "btn_bili_install", "btn_bili_remove"):
                _w = getattr(self, _attr, None)
                if _w is not None:
                    _w.setEnabled(not running)
            try:
                self._refresh_server()
            except Exception:
                pass
        # 启动等待阶段：轮询到进程出现即结束等待
        if self._wait_started_at:
            if running:
                self._wait_started_at = 0.0
                self.btn_launch.setEnabled(True)
                self._note("游戏已启动")
                if self._pending_bettergi:
                    self._pending_bettergi = False
                    self._bg_pending = True
                    self._bg_deadline = time.time() + 120
                    QTimer.singleShot(300, self._wait_window_then_bettergi)
                self._maybe_hide_window()
            elif time.time() - self._wait_started_at > 60:
                self._wait_started_at = 0.0
                self.btn_launch.setEnabled(True)
                self._note("等待 60 秒仍未检测到游戏进程：启动可能被安全软件拦截，或在另一窗口等待操作", True)
        # 游戏退出后把收起的主窗口放回来（开关打开过才有效）
        if not self._ui_running:
            self._maybe_show_window()

    # ---------------- 动作 ----------------
    def _cfg_from_ui(self) -> dict:
        cfg = dict(self._cfg)
        cfg["exclusive"] = bool(self.sw_exclusive.isChecked())
        cfg["fullscreen"] = bool(self.sw_fullscreen.isChecked())
        cfg["popup"] = bool(self.sw_popup.isChecked())
        cfg["platform_on"] = bool(self.sw_ptype.isChecked())
        _cb_pt = getattr(self, "cb_ptype", None)
        cfg["platform_type"] = str(_cb_pt.currentData() or "PC") if _cb_pt else "PC"
        cfg["w_on"] = bool(self.sw_w.isChecked())
        cfg["h_on"] = bool(self.sw_h.isChecked())
        cfg["width"] = self.ed_w.text().strip()
        cfg["height"] = self.ed_h.text().strip()
        _sw_args = getattr(self, "sw_args", None)
        if _sw_args is not None:
            cfg["args_on"] = bool(_sw_args.isChecked())
        cfg["mon_on"] = bool(self.sw_mon.isChecked())
        _cb_mon = getattr(self, "cb_mon", None)
        cfg["monitor"] = str(_cb_mon.currentData() or "1") if _cb_mon else "1"
        cfg["acct"] = self.cb_acct.currentData() or ""
        cfg["mihoyo_login"] = bool(self.sw_mihoyo.isChecked())
        cfg["bettergi"] = bool(self.sw_bettergi.isChecked())
        _sw_hdr = getattr(self, "sw_hdr", None)
        if _sw_hdr is not None:
            cfg["hdr_on"] = bool(_sw_hdr.isChecked())
        _sw_el = getattr(self, "sw_elevate", None)
        if _sw_el is not None:
            cfg["elevate"] = bool(_sw_el.isChecked())
        _sw_hide = getattr(self, "sw_hidewin", None)
        if _sw_hide is not None:
            cfg["hide_on_launch"] = bool(_sw_hide.isChecked())
        _sw_sw = getattr(self, "sw_starward", None)
        if _sw_sw is not None:
            cfg["starward_pt"] = bool(_sw_sw.isChecked())
        _ed_bg = getattr(self, "ed_bgpath", None)
        if _ed_bg is not None:
            cfg["bettergi_exe"] = str(_ed_bg.text() or "").strip()
        _cb_srv = getattr(self, "cb_server", None)
        cfg["server"] = str(_cb_srv.currentData() or "") if _cb_srv is not None else ""
        return cfg

    def _refresh_path(self):
        """路径只做展示，来源是主程序设置；未配置时提示去设置里改。"""
        exe = _game_exe()
        if exe:
            self.lab_path.setText("游戏路径：" + exe)
            self.lab_path.set_color_key("C_HINT")
        else:
            self.lab_path.setText("未配置游戏路径，请在设置里填写原神路径")
            self.lab_path.set_color_key("C_DEL")

    def _check_mihoyo(self, cfg):
        """米游社登录前置校验：返回要用的账号，没有可用账号返回 None。"""
        acct = self._selected_mihoyo()
        if acct is None:
            self._note("已开启米游社登录，但没有已登录的米游社账号，请先在工具里登录", True)
            self._refresh_bettergi_hint()
            return None
        return acct

    def _on_launch_clicked(self):
        # 以界面上显示的运行状态为准：写着「结束进程」就结束，写着「启动游戏」就启动。
        # 以前这里重新判一次 game_running()，会出现「按钮说启动、实际把刚重开的游戏结束掉」。
        if self._ui_running:
            self._kill_game()
        else:
            self._on_launch()

    def _kill_game(self):
        _one = ""
        try:
            _one = os.path.basename(_game_exe())
        except Exception:
            _one = ""
        # 初始快照：拿 PID，后面复核要按 PID 比对，不能只看「名字还在不在」
        procs = _game_processes([_one] if _one else [])
        if not procs:
            self._note("没有检测到游戏进程")
            self._watcher.refresh()
            self._refresh_state()
            return
        done, fails = [], []
        for pid, name in procs:
            ok_t, _err, msg_t = _terminate_pid(pid)
            # 胡桃同款：结束之后一定要等到真的退出（它给 5 秒），不能拿到成功就宣布完事
            exited = ok_t or _wait_exit(pid, 5.0)
            if not exited:
                # Win32 没杀掉，再用 taskkill /F /PID 试一次，并把它自己的原话留下
                tk_rc, tk_msg = _taskkill_pid(pid)
                exited = (tk_rc == 0) or _wait_exit(pid, 2.0)
                if not exited:
                    fails.append("%s(%d)：%s%s" % (
                        name, pid, msg_t,
                        ("；taskkill：{}".format(tk_msg)) if tk_msg else ""))
                    continue
            done.append("%s(%d)" % (name, pid))
        # 复核（胡桃 TryKillGameProcessAsync 同款）：重新枚举的结果，并上初始快照里
        # 还没退出的——句柄可能比一次枚举快照活得久，只信枚举会误报成功
        remaining = {pid for pid, _ in _game_processes([_one] if _one else [])}
        remaining |= {pid for pid, _ in procs if _proc_alive(pid)}
        # 我刚改过进程状态，让监视器立刻重扫，别等下一个发现周期
        self._watcher.refresh()
        if remaining:
            detail = "；".join(fails) if fails else "进程仍在运行"
            self._note(("结束进程失败：%s\r\n"
                        "若游戏是以管理员身份启动的（或带反作弊驱动），本工具权限不足，"
                        "请用管理员身份运行本工具后再试，或在任务管理器里结束它")
                       % (detail,), True)
        else:
            self._note(("已结束进程：" + "、".join(done)) if done else "已结束进程")
        self._refresh_state()

    def _on_launch(self):
        cfg = self._cfg_from_ui()
        self._cfg = cfg
        save_cfg(cfg)

        exe = _game_exe()
        if not exe or not os.path.isfile(exe):
            self._note("未找到游戏主程序，请先在设置里配置原神路径", True)
            return

        # 已经在跑就拒绝启动。
        # 胡桃 LaunchExecutionGameLifeCycleHandler（resume:false）同款：启动前发现
        # 游戏在跑直接报「游戏正在运行」并中止。不拦的代价很实在：后面切服要去改
        # config.ini，而游戏进程（HoYoKProtect.sys）会把它回写，改完立刻失效；票据
        # 登录也是对着一个已在跑的游戏白发一次，白折腾还多一次退登风险。
        _one = os.path.basename(exe)
        _running = _game_processes([_one] if _one else [])
        if _running:
            self._note("游戏已在运行（%s），本次不重复启动"
                       % "、".join("%s(%d)" % (n, p) for p, n in _running), True)
            self._watcher.refresh()
            self._refresh_state()
            return

        # 启动前统一校验：游戏目录、config.ini 可写、账号档案是否可用。全部通过才
        # 往下走，避免切服切到一半才发现路径或档案有问题（那时已经落盘了）。
        ok_pre, pre_notes = preflight_launch(cfg, exe)
        if not ok_pre:
            self._note("启动前校验未通过：" + "；".join(pre_notes), True)
            return
        for _msg in pre_notes:
            self._note(_msg)

        # 启动前留一份 config.ini：胡桃每次启动都备份，防不兼容启动器把它删了。
        _ini = game_config_ini_path(exe)
        _ini_bak = backup_game_config_ini(exe)
        if _ini and os.path.isfile(_ini) and not _ini_bak:
            self._note("备份 config.ini 失败，本次仍继续启动", True)

        # 0) 切服（可选）：放在 exe 校验之后、切号之前。
        #    必须在切号前，因为注册表 SDK 键取决于当前是国服还是国际服；
        #    失败就中止启动，不改动后续任何既有逻辑。
        srv_key = str(cfg.get("server") or "")
        if srv_key:
            ok_srv, msg_srv = apply_server(exe, srv_key)
            if not ok_srv:
                self._note("切换服务器失败：" + msg_srv, True)
                return
            if msg_srv:
                self._note(msg_srv)
            try:
                self._refresh_server()
            except Exception:
                pass

        # 0.5) 启动前无条件留一份登录态备份。
        #      米游社票据登录会让游戏先对现有账号做一次「退出登录」再走票据，
        #      票据一旦失效就停在账号列表界面，本地免密登录记录随之丢失。
        #      这里不判断走不走票据，一律先做持久保底：当前这份登录态在磁盘上
        #      必须有一份完整拷贝，否则被覆盖或作废后就再也找不回来。
        try:
            ensure_sdk_saved()
        except Exception:
            pass
        backup_sdk()

        # 1) 米游社票据：照旧的方式，用当前米游社账号换 login_auth_ticket，
        #    游戏带着票据起来直接登录这个人。开启这个开关就一定走票据，
        #    不再因为「注册表里已经有免密记录」而跳过。
        #
        #    游戏收到票据后，会先对当前账号做一次「退出登录」再走票据，这一步
        #    会作废注册表里那份密文。今天修的就是它不再丢：票据启动前把原密文
        #    另存一份（_restore_sdk_blob），游戏退出后由 _finish_launch_guard()
        #    先把新登录态归档成该账号的档案、再把原密文写回去。所以照旧用米游社
        #    账号登录，退出之后游戏自身存的那份记录依然在。
        mihoyo = None
        if cfg.get("mihoyo_login"):
            mihoyo = self._check_mihoyo(cfg)
            if mihoyo is None:
                return

        # 2) 切号（可选，兜底）：只有没走米游社票据时，才把所选账号的注册表
        #    密文原样写回去——不退出登录、不经过账号列表，游戏起来就是这个人。
        #    走票据时绝不叠加这个动作，两者叠在一起等于刚写好就被票据作废。
        acct_key = cfg.get("acct") or ""
        if acct_key.startswith("file:") and mihoyo is None:
            path = acct_key[5:]
            try:
                with open(path, "rb") as fp:
                    blob = fp.read()
            except Exception as exc:
                self._note("读取账号文件失败：{}".format(exc), True)
                return
            if not _sdk_shape_ok(blob):
                self._note("登录状态长度与当前注册表值不匹配，已中止切换", True)
                return
            # 写注册表会覆盖当前那份密文，先确保它已经落盘
            try:
                ensure_sdk_saved()
            except Exception:
                pass
            backup_sdk()
            if not write_sdk(blob):
                self._note("登录状态写入失败，已中止启动", True)
                return

        # 3) 启动。走米游社时换票据并加 login_auth_ticket=
        # 胡桃 WindowsHDR handler 同款：启动前把 HDR 标记写进注册表
        if bool(cfg.get("hdr_on")):
            _hdr_ok, _hdr_err = set_windows_hdr(exe)
            self._note("已写入 Windows HDR 开启标记" if _hdr_ok
                       else "写入 Windows HDR 标记失败：{}".format(_hdr_err),
                       not _hdr_ok)
        args = build_args(cfg)
        if mihoyo is not None and not bool(cfg.get("args_on", True)):
            # 胡桃里票据是拼在参数串里的，总开关关掉就不传（与它保持一致）
            self._note("命令行参数总开关已关闭，本次不传米游社登录票据")
            mihoyo = None
        if mihoyo is not None:
            self._note("正在用米游社账号换取登录票据…")
            try:
                from PySide6.QtWidgets import QApplication
                QApplication.processEvents()
            except Exception:
                pass
            ticket = auth_ticket(mihoyo.get("cookies") or {})
            if not ticket:
                self._note("米游社登录失败：未取到登录票据（stoken 可能已失效，请重新登录米游社）", True)
                return
            args = (args + " " if args else "") + "login_auth_ticket=" + ticket
        # 记下启动前的注册表值：票据登录成功后它会变，用这个变化判「真的登录进去了」
        self._pre_sdk = read_sdk()
        # 票据路径另留一份「启动前原样」：游戏退出后要写回去（胡桃 AfterAsync 同款）
        self._restore_sdk_blob = (self._pre_sdk or b"") if mihoyo is not None else None
        _el = bool(cfg.get("elevate"))
        if _el:
            self._note("将以管理员权限启动（会弹 UAC 确认），联动 BetterGI 时注意权限要一致")
        rc = launch_game(exe, args, _el)
        if rc <= 32:
            self._note("启动失败，系统返回错误码 {}（5=拒绝访问，需检查权限或安全软件拦截）".format(rc), True)
            return
        self._note("已发出启动请求，等待游戏进程出现…")
        # 胡桃 Starward 时长统计 handler 同款：进程起来后拉起 starward://playtime/<biz>
        if bool(cfg.get("starward_pt")):
            _sw_ok, _sw_x = launch_starward_playtime(exe)
            self._note("已拉起 Starward 时长统计：{}".format(_sw_x) if _sw_ok
                       else "Starward 时长统计未启动：{}（需先安装 Starward 并注册协议）"
                            .format(_sw_x),
                       not _sw_ok)
        # 同胡桃：每次启动都把当前宽高记进「宽高比」历史，下次下拉直接选
        _w = str(cfg.get("width") or "").strip()
        _h = str(cfg.get("height") or "").strip()
        if cfg.get("w_on") and cfg.get("h_on") and _w.isdigit() and _h.isdigit():
            _key = "%sx%s" % (_w, _h)
            _hist = [s for s in (cfg.get("aspect_ratios") or []) if isinstance(s, str)]
            if _key in _hist:
                _hist.remove(_key)
            cfg["aspect_ratios"] = (_hist or [])[:11]
            cfg["aspect_ratios"].insert(0, _key)
            self._cfg = cfg
            save_cfg(cfg)
            try:
                self._fill_res_combo()
            except Exception:
                pass
        self.btn_launch.setEnabled(False)
        self._wait_started_at = time.time()
        self._pending_bettergi = bool(cfg.get("bettergi"))
        # 走票据进来的，等游戏真正登录成功后再把登录态存成该账号的档案。
        # 走注册表进来的不用存，那份档案本来就是刚从它写回去的。
        if mihoyo is not None:
            self._pending_archive_acct = mihoyo
            self._archive_ticks = 0
            self._launch_pids = []
            # 上一轮如果还挂着守卫（比如刚关掉还没收尾就点了启动），先停掉再开新的，
            # 否则两条链会互相抢状态
            self._start_guard_timer()
        # 我刚发起启动，让监视器立刻重扫，不用等 2 秒发现周期
        self._watcher.refresh()

    def _wait_window_then_bettergi(self):
        """与胡桃一致：等游戏主窗口真的出现后，再用 bettergi://start 触发 BetterGI 启动。

        胡桃的实现是「进程起来后 SpinUntil 主窗口句柄非零，再 LaunchUriAsync」，不是抛
        BetterGI.exe；提前拉起会抢不到游戏窗口，这就是之前联动看起来没生效的原因。
        """
        if not self._bg_pending:
            return
        if not game_running():
            self._bg_pending = False
            return
        if game_window_ready():
            self._bg_pending = False
            ok, err = False, ""
            _bgp = str(self._cfg.get("bettergi_exe") or "").strip()
            if _bgp:
                ok, err = launch_bettergi_exe(_bgp)
                if ok:
                    self._note("已直接启动 BetterGI：{}".format(_bgp))
                    return
                self._note("按配置路径启动 BetterGI 失败：{}，改用协议触发".format(err), True)
            ok, err = launch_bettergi_by_uri()
            if ok:
                self._note("已通过 bettergi://start 触发 BetterGI 启动")
            else:
                self._note("BetterGI 联动失败：{}（需先启动一次 BetterGI 完成协议注册）".format(err), True)
            return
        if time.time() > self._bg_deadline:
            self._bg_pending = False
            self._note("等待游戏窗口超时，已跳过 BetterGI 联动", True)
            return
        QTimer.singleShot(400, self._wait_window_then_bettergi)

    def _start_guard_timer(self):
        """守卫轮询定时器：可停止、可复用，替代裸 QTimer.singleShot。

        裸 singleShot 没法取消，重新启动就会多挂一条链，两条链互相覆盖状态。
        """
        t = getattr(self, "_guard_timer", None)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(self._poll_archive_acct)
            self._guard_timer = t
        t.setInterval(3000)
        t.start()

    def _stop_guard_timer(self):
        t = getattr(self, "_guard_timer", None)
        if t is not None:
            try:
                t.stop()
            except Exception:
                pass

    def _session_alive(self):
        """本轮启动的进程还有没有活着。

        有 PID 就只认那几个（胡桃 AfterAsync 同款：票据登录不留痕，等这一局退出），
        拿不到 PID 时才退回监视器的整体状态。
        """
        pids = list(getattr(self, "_launch_pids", None) or [])
        if pids:
            return any(_proc_alive(p) for p in pids)
        return bool(self._watcher.running)

    def _poll_archive_acct(self):
        """票据路径专用：游戏还在跑就先归档，本轮进程一退出就收尾还原。

        只在票据路径挂这一条：走注册表换号进来的，档案本来就是刚从它写回去的，
        没必要再存一遍。判定条件是「注册表值相对启动前变了」——没变说明游戏还停在
        账号列表、还没真正登录，此时读到的多半是上一个账号的密文，存下去就是串号。

        还原那一步对齐胡桃 AfterAsync：票据登录不留痕，游戏退出后把启动前那份密文
        原样写回去。顺序不能反——必须先归档新密文，再还原旧的，否则新账号就丢了。
        """
        acct = getattr(self, "_pending_archive_acct", None)
        restore = getattr(self, "_restore_sdk_blob", None)
        if not acct and restore is None:
            return
        if not self._session_alive():
            self._finish_launch_guard()
            return
        if acct:
            ok = False
            try:
                ok, _msg = archive_sdk_as_account(
                    acct, prev_blob=getattr(self, "_pre_sdk", None))
            except Exception:
                ok = False
            if ok:
                self._pending_archive_acct = None
                name = _slug_name(acct.get("name") or "")
                try:
                    self._load_accounts()
                except Exception:
                    pass
                self._note("已把本次登录态存为账号档案「{}」，下次启动可直接选它切号，"
                           "不用再让游戏退出登录".format(name))
        self._archive_ticks = int(getattr(self, "_archive_ticks", 0)) + 1
        if self._archive_ticks >= 7200:
            # 6 小时兜底（3 秒一轮）：游戏一直不退，也不能永久挂着定时器
            self._finish_launch_guard()
            return
        self._start_guard_timer()

    def _finish_launch_guard(self):
        """游戏已退出：先把票据登录出来的新账号存成档案，再把启动前的登录态写回去。"""
        acct = getattr(self, "_pending_archive_acct", None)
        restore = getattr(self, "_restore_sdk_blob", None)
        self._pending_archive_acct = None
        self._restore_sdk_blob = None
        self._stop_guard_timer()
        self._launch_pids = []
        if acct:
            ok = False
            try:
                ok, _msg = archive_sdk_as_account(
                    acct, prev_blob=getattr(self, "_pre_sdk", None))
            except Exception:
                ok = False
            if ok:
                try:
                    self._load_accounts()
                except Exception:
                    pass
                self._note("已把本次登录态存为账号档案「{}」".format(
                    _slug_name(acct.get("name") or "")))
        if not restore:
            return
        try:
            cur = read_sdk()
        except Exception:
            cur = b""
        if cur == restore:
            return
        # 写回会盖掉当前值，先落一份持久保底（未认领档案永久保留）
        try:
            ensure_sdk_saved()
        except Exception:
            pass
        try:
            if write_sdk(restore):
                self._note("游戏已退出，注册表登录态已还原为启动前那份")
            else:
                self._note("还原启动前登录态失败，当前登录态已留存到备份目录", True)
        except Exception as exc:
            self._note("还原启动前登录态异常：{}".format(exc), True)

    def _note(self, msg: str, error=False):
        """页面上只留一行状态提示（胡桃用对话框提示，不设日志面板）。"""
        try:
            self.lab_msg.setText(msg)
            self.lab_msg.set_color_key("C_DEL" if error else "C_HINT")
        except Exception:
            pass
        try:
            with open(os.path.join(_data_dir(), "game_launch.log"),
                      "a", encoding="utf-8") as f:
                f.write("[{}] {}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except Exception:
            pass


def create_page(parent=None):
    """给 main.py 用的工厂（异常时返回占位页，避免拖垮主程序启动）。"""
    try:
        return GameLaunchPage(parent)
    except Exception as exc:  # pragma: no cover
        w = QWidget(parent)
        lay = QVBoxLayout(w)
        lay.addWidget(_Label("启动游戏页加载失败：{}".format(exc), size=11,
                             color_key="C_DEL", wrap=True))
        lay.addStretch(1)
        return w


if __name__ == "__main__":  # 本地自测：python game_launch_page.py
    from PySide6.QtWidgets import QApplication
    app = QApplication(sys.argv)
    win = QWidget()
    win.resize(880, 720)
    _lay = QVBoxLayout(win)
    _lay.setContentsMargins(0, 0, 0, 0)
    _lay.addWidget(GameLaunchPage())
    win.show()
    sys.exit(app.exec())
