# -*- coding: utf-8 -*-
"""gmt_backend.py — AutoPilotKit 桥接层（重构版）

基于原版 src 模块（mihoyo_login/mihoyo_checkin/mihoyo_notes）向 PySide6 新 UI
(main.py) 提供稳定后端契约：

    - 配置读写：load_config / save_config / load_scheduler_config /
      load_checkin_config / save_checkin_config（对齐原版 %APPDATA% 三 json）
    - CheckinWorker：HTTP 直连签到 QThread Worker（原版 mihoyo_checkin.checkin_all）
    - ScanWorker：扫码登录线程（create_qrcode + query_qr_status 轮询）
    - 登录桥接：send_sms_captcha / login_by_captcha / login_by_password /
      parse_cookie_str / save_login_cookies / list_accounts
    - LOG_COLORS：日志等级配色

被 main.py 以 `import gmt_backend as _gbs` 引用；本文件是重建版，
与旧版接口保持兼容。
"""
import os
import sys
import json
import time
_time = time  # 老版移植代码使用 _time 别名（kill_proc/cleanup_bettergi/monitor_*）
import glob
_glob = glob  # 老版移植代码使用 _glob 别名（discover_scheduler_groups/discover_onedragon_configs/monitor 日志匹配）
import re
_re = re  # 老版移植代码使用 _re 别名（切换配置/签到日志解析等 _re.search/_re.sub 调用）
import shlex
_shlex = shlex  # bettergi/args 字符串切分（启动参数解析）
import subprocess
_subprocess = subprocess  # 老版移植代码使用 _subprocess 别名（start_bettergi/kill_proc 等）
import threading
import ctypes
from datetime import datetime

# ---------------------------------------------------------------- 执行引擎依赖（迁移自老版）
try:
    import psutil
except ImportError:
    psutil = None
try:
    import pygetwindow as gw
    HAS_GW = True
except ImportError:
    HAS_GW = False
try:
    import pyautogui
    HAS_PA = True
except ImportError:
    HAS_PA = False
try:
    import uiautomation as auto
    HAS_UIA = True
except ImportError:
    HAS_UIA = False
# mss 全屏截图（UID 截图 OCR 用）：独占全屏下 pyautogui 只能截到黑屏，必须走 mss
try:
    from mss import mss as _MSS_FACTORY
    HAS_MSS = True
except ImportError:
    _MSS_FACTORY = None
    HAS_MSS = False

# 游戏世界 UI 多特征投票识别（固定 ROI 模板 + cv2 多尺度归一化匹配，
# 分层投票：核心静态特征 >=2 命中即判定已进入游戏世界；自带高分辨率归一化自适应）
try:
    _SRC_DIR = os.path.dirname(os.path.abspath(__file__))
    if _SRC_DIR not in sys.path:
        sys.path.insert(0, _SRC_DIR)
    from ui_world_judge import (
        judge_screenshot_adaptive, judge_world, decide_world,
        VOTE_MIN as UWJ_VOTE_MIN,
    )
    HAS_UWJ = True
except Exception:
    judge_screenshot_adaptive = None
    judge_world = None
    decide_world = None
    UWJ_VOTE_MIN = 3
    HAS_UWJ = False

GLOBAL_CLEANUP_TARGETS = [
    "BetterGI.exe",
    "GenshinImpact.exe",
    "YuanShen.exe",
    "Snap.Hutao.Remastered.FullTrust.exe",
]
TEYVAT_GUIDE_APP_ID_DEFAULT = "27581BTMuli.tauri-genshin_t86f1j5fs8b3t!TEYVATGUIDE"

# ---------------------------------------------------------------- 目录常量
APP_DIR_NAME = "AutoPilotKit"
# 旧名数据目录：首次启动做一次性复制迁移，旧目录保留作备份
_LEGACY_APP_DIR_NAMES = ("GenshinMultiAccountTool",)


def _migrate_legacy_data_dir(base, new_dir):
    """旧名数据目录 → 新名：整目录复制后原子改名；失败则保留旧目录继续可用。"""
    import shutil
    if not base or not os.path.isdir(base) or os.path.isdir(new_dir):
        return False
    for old_name in _LEGACY_APP_DIR_NAMES:
        old_dir = os.path.join(base, old_name)
        if not os.path.isdir(old_dir):
            continue
        tmp_dir = new_dir + ".migrating"
        try:
            if os.path.isdir(tmp_dir):
                shutil.rmtree(tmp_dir, ignore_errors=True)
            shutil.copytree(old_dir, tmp_dir)
            os.replace(tmp_dir, new_dir)
            return True
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    return False


_APP_DATA_BASE = os.environ.get("APPDATA", "")
if getattr(sys, "frozen", False):
    _BASE = os.path.dirname(sys.executable)
    # 便携优先：exe 同级 data 可写就用它（解压即用、换目录带走数据）。
    # 装到 Program Files 等受保护目录时普通用户不可写，必须回退 %APPDATA%，
    # 否则配置/日志/账号数据全部保存失败（安装器默认路径正是 Program Files）。
    _DATA_DIR = os.path.join(_BASE, "data")
    try:
        os.makedirs(_DATA_DIR, exist_ok=True)
        _probe = os.path.join(_DATA_DIR, ".write_probe")
        with open(_probe, "w", encoding="utf-8") as _pf:
            _pf.write("1")
        os.remove(_probe)
        _DATA_WRITABLE = True
    except OSError:
        _DATA_WRITABLE = False
    if not _DATA_WRITABLE:
        _DATA_DIR = os.path.join(_APP_DATA_BASE, APP_DIR_NAME)
        _migrate_legacy_data_dir(_APP_DATA_BASE, _DATA_DIR)
        if _APP_DATA_BASE:
            try:
                os.makedirs(_DATA_DIR, exist_ok=True)
            except OSError:
                pass
else:
    _DATA_DIR = os.path.join(_APP_DATA_BASE, APP_DIR_NAME)
    _migrate_legacy_data_dir(_APP_DATA_BASE, _DATA_DIR)
_DATA_DIR = os.environ.get("GMT_DATA_DIR", _DATA_DIR)
os.makedirs(_DATA_DIR, exist_ok=True)

CONFIG_PATH = os.path.join(_DATA_DIR, "config.json")
SCHEDULER_CONFIG_PATH = os.path.join(_DATA_DIR, "scheduler_config.json")
CHECKIN_SCHEDULE_PATH = os.path.join(_DATA_DIR, "checkin_config.json")
ACCOUNTS_DIR = os.path.join(_DATA_DIR, "accounts")
os.makedirs(ACCOUNTS_DIR, exist_ok=True)

# ------------------------------------------------- Windows 会话识别（本体/分身）
# 桌面分身是 RDP 子会话（ConnectToChildSession）：本体跑在物理控制台会话，
# 分身跑在新建的子会话。用会话 ID 比对即可区分两者，无需额外配置项。
def current_session_id():
    """当前进程所在的 Windows 会话 ID；取不到返回 -1。"""
    try:
        sid = ctypes.c_ulong(0)
        pid = ctypes.windll.kernel32.GetCurrentProcessId()
        if ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1


def console_session_id():
    """物理控制台（用户本人正坐着的那个桌面）会话 ID；无控制台返回 -1。"""
    try:
        sid = int(ctypes.windll.kernel32.WTSGetActiveConsoleSessionId())
        return sid if sid >= 0 else -1
    except Exception:
        return -1


def session_station_name(sid=-1):
    """会话的 WinStation 名称；失败返回空串。

    分身子会话的名字是随机串（如 7a78855482a04...），远程桌面连接进来的
    会话固定是 "RDP-Tcp#N"，物理控制台是 "console"——可据此区分三者。
    """
    if sid is None or sid < 0:
        sid = current_session_id()
    if sid < 0:
        return ""
    buf = ctypes.c_wchar_p()
    n = ctypes.c_ulong(0)
    try:
        # WTS_INFO_CLASS: 6 = WTSWinStationName；服务器句柄 None = 本机
        if not ctypes.windll.wtsapi32.WTSQuerySessionInformationW(
                None, int(sid), 6, ctypes.byref(buf), ctypes.byref(n)):
            return ""
        try:
            return ctypes.wstring_at(buf) if buf else ""
        finally:
            ctypes.windll.wtsapi32.WTSFreeMemory(buf)
    except Exception:
        return ""


def is_virtual_session():
    """当前进程是否跑在桌面分身的子会话里（非控制台会话）。

    判据拿不到（非 Windows / 调用失败）时一律返回 False，按本体处理，
    避免误判成"分身在场"而把执行权让出去、导致谁都不跑任务。

    排除 RDP-Tcp 会话：用户远程连本机时，本体也会跑在非控制台会话里，
    若按"非控制台即分身"处理就会与分身重复执行定时任务。分身子会话的
    WinStation 名是随机串，远程桌面连接的固定是 RDP-Tcp#N，据此区分。
    """
    cur = current_session_id()
    con = console_session_id()
    if cur < 0 or con < 0 or cur == con:
        return False
    if session_station_name(cur).strip().lower().startswith("rdp-tcp"):
        return False
    return True

# ---------------------------------------------------------------- 日志配色
LOG_COLORS = {
    "info": "#7F8C8D",
    "ok":   "#52C41A",
    "err":  "#E74C3C",
    "warn": "#F39C12",
    "debug": "#7F8C8D",
}

# ---------------------------------------------------------------- 配置读写
_config_cache = None
_config_cache_mtime = 0
_scheduler_cache = None
_scheduler_cache_mtime = 0
# 上一次「从磁盘读到」或「写盘后」的配置快照。保存时用它判断本窗口到底改过
# 哪些键 —— 没改过的键要保留磁盘最新值，否则两个窗口（本体 / 分身）互相覆盖。
_config_baseline = None
_scheduler_baseline = None


def _cfg_same(a, b) -> bool:
    """配置值是否相同（dict / list 按内容逐层比）。"""
    if isinstance(a, dict) and isinstance(b, dict):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_cfg_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        return all(_cfg_same(x, y) for x, y in zip(a, b))
    return a == b


_MISS = object()


def _merge_disk_cfg(disk, base, cur):
    """磁盘最新内容 + 本窗口改过的键 → 最终落盘内容。

    base 是上次读盘/写盘时的快照，用来区分"本窗口改的"和"别的窗口改的"：
      - 本窗口没改过的键：保留磁盘上的最新值（另一个窗口刚写进去的）
      - 本窗口改过的键：以本窗口为准（同一键双方都改，后保存者胜）
      - 本窗口删掉的键：磁盘上也删掉
    本体和桌面分身跑的是同一个 exe、同一份 data 目录，本体的 self._cfg 是启动
    那刻的快照；整份覆盖式保存会把分身刚写的内容悄悄冲掉，用户看到的就是
    "在分身里改的配置，本体这边根本没有"。
    """
    if not isinstance(disk, dict) or not isinstance(cur, dict):
        return cur
    try:
        out = json.loads(json.dumps(disk))
    except Exception:
        out = dict(disk)
    for k, v in cur.items():
        changed = True
        if isinstance(base, dict) and k in base:
            changed = not _cfg_same(base.get(k), v)
        # 磁盘上本来没有这个键（旧版配置 / 手工精简过的文件）时也要补进去，
        # 否则「本窗口没改过」会被理解成"磁盘缺就继续缺"，配置越存越瘦。
        if not changed and k in out:
            continue
        dv = out.get(k, _MISS)
        bv = base.get(k, _MISS) if isinstance(base, dict) else _MISS
        if (isinstance(v, dict) and isinstance(dv, dict)
                and isinstance(bv, dict)):
            out[k] = _merge_disk_cfg(dv, bv, v)
        else:
            try:
                out[k] = json.loads(json.dumps(v))
            except Exception:
                out[k] = v
    # 本窗口明确删掉的键
    if isinstance(base, dict):
        for k in list(base.keys()):
            if k not in cur:
                out.pop(k, None)
    return out


def _read_disk_json(path):
    """直接读磁盘 JSON（不走缓存），读失败返回 None。"""
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ── 配置文件安全读写（原子写 + 备份 + 损坏自愈）─────────────────────────────
# 直接 open(path, "w") 写 JSON，在断电 / 强杀 / 两个进程并发写时会留下半截文件；
# 下一次 load 解析失败就退化成"空配置"，用户看到的是账号、定时任务、便签配置
# 凭空消失且没有任何提示。这里统一改成：
#   写：先写 <path>.tmp，flush+fsync 后 os.replace 原子覆盖；
#   读：解析失败先把坏文件改名留证，再回退最近一份 .autobak，仍失败才用默认值。
# 所有异常都落 config_errors.log（与业务日志一起按天清理），不再静默。
_CFG_LOG_LOCK = threading.Lock()


def _cfg_log(msg: str) -> None:
    """配置异常记录：写 <数据目录>/config_errors.log，同时打印一行到控制台。"""
    try:
        _p = os.path.join(_DATA_DIR, "config_errors.log")
        with _CFG_LOG_LOCK:
            try:
                # 单文件限 1 MB：超了把旧的挤成 .old，避免再养出一个无上限的日志
                if os.path.getsize(_p) > 1024 * 1024:
                    os.replace(_p, _p + ".old")
            except OSError:
                pass
            with open(_p, "a", encoding="utf-8") as f:
                f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass
    try:
        print("[配置] %s" % msg)
    except Exception:
        pass


def _atomic_write_json(path: str, obj) -> None:
    """原子写入 JSON：.tmp → flush+fsync → os.replace。失败抛异常给调用方。"""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    except Exception:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        try:
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, path)


def _atomic_write_text(path: str, text: str, encoding: str = "utf-8") -> None:
    """原子写文本：.tmp → flush+fsync → os.replace。失败抛异常给调用方。

    用于改写外部程序（BetterGI）的配置文件：这些文件不是本程序的，写坏一个
    字节整份配置就废了，宁可失败也不能半截落盘。
    """
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    except Exception:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding=encoding) as f:
        f.write(text)
        try:
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, path)


def _config_backup(path: str, keep: int = 5) -> None:
    """保存前把现有文件备份为 <名字>.autobak_<时间戳>，只保留最近 keep 份。"""
    if not os.path.isfile(path):
        return
    try:
        _dir = os.path.dirname(path) or "."
        _base = os.path.basename(path)
        _stamp = time.strftime("%Y%m%d_%H%M%S")
        dst = os.path.join(_dir, "%s.autobak_%s" % (_base, _stamp))
        with open(path, "rb") as _src, open(dst, "wb") as _out:
            _out.write(_src.read())
        _baks = sorted(glob.glob(os.path.join(_dir, _base + ".autobak_*")))
        for _old in _baks[:-max(1, int(keep))]:
            if "_shrink_" in os.path.basename(_old):
                continue
            try:
                os.remove(_old)
            except OSError:
                pass
    except Exception as _e:
        _cfg_log("备份 %s 失败：%s" % (os.path.basename(path), _e))


def _save_json_safe(path: str, obj, label: str = "", keep: int = 5,
                    backup: bool = True) -> bool:
    """备份 + 原子写。返回是否成功；失败写日志并保留旧文件不动。"""
    if backup:
        _config_backup(path, keep=keep)
    try:
        _atomic_write_json(path, obj)
        return True
    except Exception as _e:
        _cfg_log("%s 保存失败（%s）：%s" % (label or os.path.basename(path), path, _e))
        return False


def _load_json_recover(path: str, default, label: str = ""):
    """读取 JSON；损坏时改名留证并回退最近备份。返回 (data, note)。

    note: "ok" / "missing" / "recovered:<备份名>" / "broken"。
    回退成功后会把恢复出来的内容原子写回，保证下次直读就是好的。
    """
    if not os.path.isfile(path):
        return default, "missing"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), "ok"
    except Exception as _e:
        _base = os.path.basename(path)
        _dir = os.path.dirname(path) or "."
        # 固定文件名（不用时间戳）：反复损坏时覆盖同一份留证，不会把目录堆满
        bad = "%s.bad" % path
        try:
            os.replace(path, bad)
            _cfg_log("%s 解析失败（%s），坏文件已改名留证：%s"
                     % (label or _base, _e, os.path.basename(bad)))
        except Exception:
            _cfg_log("%s 解析失败（%s），留证改名也失败" % (label or _base, _e))
        for _bak in reversed(sorted(glob.glob(os.path.join(_dir, _base + ".autobak_*")))):
            try:
                with open(_bak, "r", encoding="utf-8") as f:
                    _data = json.load(f)
            except Exception:
                continue
            _cfg_log("%s 已从备份恢复：%s" % (label or _base, os.path.basename(_bak)))
            try:
                _atomic_write_json(path, _data)
            except Exception:
                pass
            return _data, "recovered:%s" % os.path.basename(_bak)
        _cfg_log("%s 没有可用备份，本次按空配置继续" % (label or _base))
        return default, "broken"


def _default_config() -> dict:
    return {
        "accounts": [],
        # hotkey: BetterGI「启用/暂停」热键，用户在设置里填写；空字符串=自动读
        # BetterGI User/config.json 的 bgiEnabledHotkey（BetterGI 每月/每版可能改键，
        # 因此禁止硬编码，优先级：设置值 > BetterGI 配置自动探测）
        "bettergi": {"exe": "", "config": "", "args": "", "command": ""},
        "snap_hutao": {
            "exe": "",
            "app_id": "E8B6E2B3-D2A0-4435-A81D-2A16AAF405C8_k3erpsn8bwzzy!App",
        },
        "genshin": {"exe": "", "process_name": "YuanShen.exe"},
        "teyvatguide": {"app_id": "", "log_path": ""},
        "monitor": {"max_wait_seconds": 7200},
        "tesseract": {"path": ""},
        # 必须与 main._HOTKEY_ACTION_IDS 的 6 个动作一一对应（stop / pause /
        # start_auto / start_sched / start_ck / flog_close）。
        # 这里绝不能登记旧版单一热键 start：默认表一旦有它，_deep_merge 每次都会
        # 把它补回内存，main._migrate_hotkeys() 便判定「还有 start 要迁」→ 每次
        # _apply_hotkeys() 都 pop 后 save_config，等于每次启动白写一次 config.json
        # 并白产一份 config.json.autobak。老用户磁盘上残留的 start 由 _deep_merge
        # 的「用户独有键原样保留」分支带进来，迁移逻辑照样读得到。
        "hotkeys": {
            "stop": "ctrl+shift+q",
            "pause": "ctrl+shift+p",
            "start_auto": "",
            "start_sched": "",
            "start_ck": "",
            "flog_close": "ctrl+shift+l",
        },
        "uid": {
            "enabled": False,
            "method": "tesseract",
            "bettergi_group": "",
            "main_world_detect_group": "",
            "main_world_method": "",
        },
        "settings": {
            # 启动后自动最小化：设置页开关直接读写本键（旧键 auto_minimize 已彻底移除）
            "auto_minimize_on_start": False,
            "minimize_on_close": True,
            "auto_shutdown": False,
            "hotkey_enabled": False,
            "launch_apps_enabled": False,
            "launch_apps_after_all": [],
            "stop_closes_all_processes": True,
            # 清理托盘残留后是否重启资源管理器（重新建立托盘按钮记录）。
            # 必须登记在默认表里，否则 _deep_merge 回填时会丢键；
            # 默认关闭：重启会让全部托盘图标短暂消失后重建，只在用户手动需要时打开。
            "restart_explorer_after_clean": False,
            # 签到完成后关闭签到软件（按本次签到通道只关对应的那一个：胡桃签到 → 胡桃工具箱，
            # TG 签到 → TeyvatGuide）；必须登记在默认表里，否则 _deep_merge 回填时会丢键
            "checkin_close_app": False,
            "close_game_after_all": True,
            "close_bettergi_after_all": True,
            # True = 胡桃工具箱已开启「联动启动 BetterGI」，白屏阶段本项目不再重复启动
            # BetterGI，只等它被胡桃拉起（等不到再兜底启动一次）；False = 保持原逻辑
            "skip_bettergi_launch": False,
            "close_hutao_after_all": True,
            "close_teyvatguide_after_all": True,
            # 全部任务完成后显示主窗口 / 签到结果弹屏提示：设置页开关与消费端
            # 兜底值必须同为 True，统一登记在默认表里避免首启口径漂移。
            "restore_main_win_after_all": True,
            "checkin_toast": True,
            # 任务期间游戏窗口行为：保持前台（分级让位）/ 强制锁定 / 失焦自动暂停。
            # 三者默认值与设置页开关声明对齐，避免「界面关、实际开」。
            "keep_genshin_foreground": True,
            "keep_genshin_foreground_force": False,
            "pause_on_blur": False,
            # 自动关机：普通定时任务 / 定时调度器各一个开关，延迟秒数走 int（不 bool 化）
            "auto_shutdown_scheduler": False,
            "auto_shutdown_delay": 60,
            "checkin_captcha_url": "",
            "checkin_captcha_token": "",
            # 人机验证不设开关（原 checkin_webview_verify 已移除）：米哈游服务端机制，
            # 撞上恒弹网页窗口由用户手动点，只有配置了打码接口才优先走接口。
            # 浮屏日志（独立窄浮窗）。这三个键必须在本默认表里登记：
            # load_config 的 _deep_merge 只按默认键回填，未登记的键会被直接丢弃，
            # 导致每次启动读不到 floating_log_enabled，开关表现为「开了重启又变关」，
            # 且后续任意一次 save_config 会把它们从磁盘抹掉。
            "floating_log_enabled": False,
            "floating_log_anchor": "top-right",
            "floating_log_pos": None,
            # 浮窗尺寸（逻辑像素，int 非 bool，由设置页「浮窗大小」读写）
            "floating_log_width": 360,
            "floating_log_height": 230,
        },
        "tg_checkin_before_all": False,
        "checkin_method": "teyvatguide",
        # 胡桃工具箱「启动即自动签到」：True = 任务开始前只打开一次胡桃、由它自己
        # 签完所有账号，跳过逐个 UIA 签到；False = 保持原 UIA 逐个签到方式
        "hutao_auto_sign_launch": False,
        "checkin_hutao_accounts": [],
        # 自动签到（每天 00:00 全账号跑一遍）总开关：设置页「自动签到」写入，
        # main._auto_ck_tick / _auto_ck_next_trigger 消费。必须登记在默认表，
        # 否则首启读到 None、只能靠各消费点各自兜底，界面与配置表两处口径不一致。
        "auto_checkin_all": False,
        # 最近一次自动签到日期（仅记录用，不参与判定）：_cfg_path_set 落盘
        "auto_checkin_all_date": "",
        # 米游币每日任务开关（自动签到时额外做打卡/看帖/点赞/分享）。
        # 未登记过默认表时首启无值，日志与界面显示依赖各自兜底。
        "bbs_mission_enabled": False,
        "notes": {
            "enabled": False,
            "poll_minutes": 5,
            "resin_threshold": 20,
            "resin_action": "prompt",
        },
    }


def _deep_merge(defaults: dict, user: dict) -> dict:
    out = dict(defaults)
    if not isinstance(user, dict):
        return out
    for key, dv in defaults.items():
        if key not in user:
            out[key] = json.loads(json.dumps(dv)) if isinstance(dv, dict) else dv
        elif isinstance(dv, dict) and isinstance(user.get(key), dict):
            out[key] = _deep_merge(dv, user[key])
        else:
            out[key] = user[key]
    # 用户配置里存在、但默认表尚未登记的键必须原样保留，
    # 否则新增功能的配置项在下一次 load_config 时被静默丢弃（改配置后重启即还原）。
    for key, uv in user.items():
        if key not in defaults:
            out[key] = json.loads(json.dumps(uv)) if isinstance(uv, (dict, list)) else uv
    return out


def load_config() -> dict:
    global _config_cache, _config_cache_mtime, _config_baseline
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        mtime = 0
    if _config_cache is not None and mtime == _config_cache_mtime:
        return json.loads(json.dumps(_config_cache))
    if os.path.isfile(CONFIG_PATH):
        user_cfg, _note = _load_json_recover(CONFIG_PATH, {}, "配置 config.json")
        if not isinstance(user_cfg, dict):
            user_cfg = {}
        if str(_note).startswith("recovered"):
            # 刚用备份恢复过，文件内容与 mtime 都变了，重新取样，
            # 否则缓存会一直认为"没变化"，界面读到的还是旧的坏值
            try:
                mtime = os.path.getmtime(CONFIG_PATH)
            except OSError:
                mtime = 0
        cfg = _deep_merge(_default_config(), user_cfg)
    else:
        cfg = _default_config()
    # 残留死键清理：旧版字段项目内已无任何消费点，下次 save_config 时从磁盘抹掉。
    try:
        _st = cfg.get("settings", {})
        # 实际收尾只看 close_teyvatguide_after_all
        _st.pop("close_teyvatguide", None)
        # 新版只看 auto_minimize_on_start
        _st.pop("auto_minimize", None)
    except Exception:
        pass
    _config_cache = json.loads(json.dumps(cfg))
    _config_cache_mtime = mtime
    # 记下「这一份是磁盘上的版本」：save_config 靠它算出本窗口改过哪些键，
    # 没改过的键才能安心保留磁盘上别的窗口写入的新值
    _config_baseline = json.loads(json.dumps(cfg))
    return cfg


def _backup_config_before_save(cfg: dict) -> None:
    """写盘前备份上一版 config.json，防止账号等关键字段被误覆盖。

    - 常规备份 config.json.autobak_<时间戳>，只保留最近 5 份；
    - 账号数比磁盘现有版本少时，额外留 config.json.autobak_shrink_<时间戳>，
      不参与轮转（便于追溯账号被异常删除）。
    任何异常都不影响正常保存。
    """
    if not os.path.isfile(CONFIG_PATH):
        return
    try:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        prev_accounts = 0
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                prev = json.load(f)
            prev_accounts = len(prev.get("accounts") or []) if isinstance(prev, dict) else 0
        except Exception:
            pass
        try:
            new_accounts = len(cfg.get("accounts") or [])
        except Exception:
            new_accounts = 0
        shrink = new_accounts < prev_accounts
        dst = os.path.join(
            _DATA_DIR,
            "config.json.autobak_" + ("shrink_" if shrink else "") + stamp)
        with open(CONFIG_PATH, "rb") as src, open(dst, "wb") as out:
            out.write(src.read())
        if not shrink:
            baks = sorted(
                p for p in glob.glob(os.path.join(_DATA_DIR, "config.json.autobak_*"))
                if "_shrink_" not in os.path.basename(p))
            for old in baks[:-5]:
                try:
                    os.remove(old)
                except OSError:
                    pass
    except Exception:
        pass


def save_config(cfg: dict) -> None:
    """保存配置：先与磁盘最新内容合并，只写本窗口真正改过的键。

    原来这里是 "open(w) + dump(cfg)"，把内存里的整份快照盖到磁盘上。
    本体和桌面分身共用同一份 config.json 时，谁的快照旧，谁一保存就把对方
    刚写的账号 / 设置冲掉 —— 这就是"分身里改了、本体这边没变化"的根因之一。
    """
    global _config_cache, _config_cache_mtime, _config_baseline
    final = cfg
    disk = _read_disk_json(CONFIG_PATH)
    if isinstance(disk, dict) and isinstance(_config_baseline, dict):
        try:
            final = _merge_disk_cfg(disk, _config_baseline, cfg)
        except Exception:
            final = cfg
    _backup_config_before_save(final)
    # 原子写：半截文件会让下次启动退化成空配置，表现为账号与设置全部消失
    if not _save_json_safe(CONFIG_PATH, final, "配置 config.json", backup=False):
        return
    try:
        _config_cache = json.loads(json.dumps(final))
        _config_cache_mtime = os.path.getmtime(CONFIG_PATH)
        _config_baseline = json.loads(json.dumps(final))
    except OSError:
        _config_cache_mtime = 0


def load_scheduler_config() -> dict:
    global _scheduler_cache, _scheduler_cache_mtime, _scheduler_baseline
    try:
        mtime = os.path.getmtime(SCHEDULER_CONFIG_PATH)
    except OSError:
        mtime = 0
    if _scheduler_cache is not None and mtime == _scheduler_cache_mtime:
        return json.loads(json.dumps(_scheduler_cache))
    if os.path.isfile(SCHEDULER_CONFIG_PATH):
        user_cfg, _note = _load_json_recover(
            SCHEDULER_CONFIG_PATH, {}, "定时任务 scheduler_config.json")
        if not isinstance(user_cfg, dict):
            user_cfg = {}
        if str(_note).startswith("recovered"):
            try:
                mtime = os.path.getmtime(SCHEDULER_CONFIG_PATH)
            except OSError:
                mtime = 0
        user_cfg.setdefault("schedules", [])
        cfg = user_cfg
    else:
        cfg = {"schedules": []}
    _scheduler_cache = json.loads(json.dumps(cfg))
    _scheduler_cache_mtime = mtime
    _scheduler_baseline = json.loads(json.dumps(cfg))
    return cfg


def save_scheduler_config(cfg: dict) -> None:
    """保存定时配置：同样只写本窗口改过的键（本体 / 分身共用同一份）。"""
    global _scheduler_cache, _scheduler_cache_mtime, _scheduler_baseline
    final = cfg
    disk = _read_disk_json(SCHEDULER_CONFIG_PATH)
    if isinstance(disk, dict) and isinstance(_scheduler_baseline, dict):
        try:
            final = _merge_disk_cfg(disk, _scheduler_baseline, cfg)
        except Exception:
            final = cfg
    if not _save_json_safe(SCHEDULER_CONFIG_PATH, final,
                           "定时任务 scheduler_config.json"):
        return
    try:
        _scheduler_cache = json.loads(json.dumps(final))
        _scheduler_cache_mtime = os.path.getmtime(SCHEDULER_CONFIG_PATH)
        _scheduler_baseline = json.loads(json.dumps(final))
    except OSError:
        _scheduler_cache_mtime = 0


def load_checkin_config() -> dict:
    """加载定时签到配置。返回 {"checkins": [], "enabled": False}（对齐原版）。"""
    if not os.path.exists(CHECKIN_SCHEDULE_PATH):
        return {"checkins": [], "enabled": False}
    cfg, _note = _load_json_recover(
        CHECKIN_SCHEDULE_PATH, {}, "定时签到 checkin_config.json")
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.setdefault("checkins", [])
    cfg.setdefault("enabled", False)
    return cfg


def save_checkin_config(cfg: dict) -> None:
    """保存定时签到配置：原子写 + 备份（半截文件会让整份签到计划消失）。"""
    _save_json_safe(CHECKIN_SCHEDULE_PATH, cfg, "定时签到 checkin_config.json")


# ---------------------------------------------------------------- 智能便签零散配置
# 智能便签「预设默认配置」与账号级七项零散配置的本地持久化文件。
# 与 BetterGI 一条龙真实配置（OneDragon/<账号>.json）完全独立，项目自有。
# 结构：{"defaults": {分区: {字段: 值}}, "accounts": {账号: {"cfg": {分区: {字段: 值}}}}}
NOTE_CONFIG_PATH = os.path.join(_DATA_DIR, "note_config.json")


def load_note_config() -> dict:
    """加载智能便签零散配置（全局默认 + 账号级）。文件缺失/损坏返回空结构。"""
    if not os.path.exists(NOTE_CONFIG_PATH):
        return {}
    cfg, _note = _load_json_recover(
        NOTE_CONFIG_PATH, {}, "便签配置 note_config.json")
    if not isinstance(cfg, dict):
        return {}
    return cfg


def save_note_config(defaults: dict, accounts: dict, smart_note=None,
                     orphan_accounts=None, task_order=None,
                     od_defaults=None, part_presets=None) -> None:
    """写回智能便签零散配置到本地文件（仅项目自有配置，不碰 BetterGI）。

    smart_note 为智能便签调度面板状态（账号↔登录账号绑定 + 七开关）：
    {"accounts": {账号: {"bind": 登录账号名或空串, "flags": {活动名: bool}}}}。
    传 None 时保留文件里已有的 smart_note 段（其它调用点只关心 defaults/accounts，
    不能把调度面板状态冲掉）。
    orphan_accounts 为启动自愈归档区（指向已删除/已改名账号的历史键值），
    传 None 时同样保留文件里已有内容，不会被常规保存动作冲掉。
    task_order 为配置分区「调整顺序」的本地顺序/开关：
    {"global": {"order": [...], "enabled": {任务: bool}},
     "accounts": {账号: {...}}}。这四个分区入口只读 BetterGI 一条龙的任务清单，
    顺序与开关存本地，不写回 BetterGI 配置。传 None 时保留文件里已有内容。
    """
    data = {
        "defaults": defaults if isinstance(defaults, dict) else {},
        "accounts": accounts if isinstance(accounts, dict) else {},
    }
    if isinstance(orphan_accounts, dict) and orphan_accounts:
        data["orphan_accounts"] = orphan_accounts
    # 读-合并-写：文件里可能存在本函数不认识的顶层段（历史版本或其它模块写入），
    # 纯覆盖式写盘会把它们整段抹掉，表现为界面上的名称/顺序/自定义项凭空消失。
    # 这里先取旧内容，只覆盖 defaults/accounts/smart_note/task_order 等已知段，
    # 其余原样保留。
    old = load_note_config()
    if not isinstance(old, dict):
        old = {}
    if old:
        merged = dict(old)
        merged.update(data)
        data = merged
    if smart_note is None:
        if isinstance(old.get("smart_note"), dict):
            smart_note = old["smart_note"]
    if isinstance(smart_note, dict):
        data["smart_note"] = smart_note
    if task_order is None:
        if isinstance(old.get("task_order"), dict):
            task_order = old["task_order"]
    if isinstance(task_order, dict):
        data["task_order"] = task_order
    # 预设默认配置（BetterGI 一条龙全量字段模板）：账号未单独配置的字段
    # 以此为基线。传 None 时保留文件里已有内容，避免常规保存把它冲成空。
    if od_defaults is None:
        if isinstance(old.get("onedragon_defaults"), dict):
            od_defaults = old["onedragon_defaults"]
    if isinstance(od_defaults, dict):
        data["onedragon_defaults"] = od_defaults
    # 分区预设配置（智能便签四个分区各自的本地模板）：
    # {"账号": {"<分区>": {一条龙全量字段: 值}}}。与全局默认互不干扰，
    # 账号之间也互相独立。传 None 时保留文件里已有内容。
    if part_presets is None:
        if isinstance(old.get("part_presets"), dict):
            part_presets = old["part_presets"]
    if isinstance(part_presets, dict):
        data["part_presets"] = part_presets
    # 原子写 + 备份：note_config.json 是逐项配出来的，写坏一次全部清零
    _save_json_safe(NOTE_CONFIG_PATH, data, "便签配置 note_config.json")


def save_note_cfg_part(account_name, part, values) -> None:
    """只写回某账号「某一个分区」的智能便签配置，其它分区/账号原样保留。

    供分区「测试」按钮使用：点测试就用界面上的当前值，先把这个分区落盘，
    再走 apply_smart_note_config，保证「测的就是看到的」；写入范围仅限该
    账号该分区，不会顺带把别的分区/账号未保存的改动一起物化。
    """
    acc = str(account_name or "").strip()
    key = str(part or "").strip()
    if not acc or not key or not isinstance(values, dict):
        return
    data = load_note_config()
    if not isinstance(data, dict):
        data = {}
    accs = data.get("accounts")
    if not isinstance(accs, dict):
        accs = {}
        data["accounts"] = accs
    sec = accs.get(acc)
    if not isinstance(sec, dict):
        sec = {}
        accs[acc] = sec
    cfg = sec.get("cfg")
    if not isinstance(cfg, dict):
        cfg = {}
        sec["cfg"] = cfg
    cfg[key] = dict(values)
    try:
        _save_json_safe(NOTE_CONFIG_PATH, data)
    except Exception:
        pass


# ---------------------------------------------------------------- 秘境目录
# 真实原神秘境数据（不再使用早前自造的「祝圣秘境：岩牢Ⅰ」等虚构名称）。
# 数据来源：bilibili 原神 WIKI「秘境」条目（wiki.biligame.com/ys/秘境）
#   SMW 查询：[[分类:秘境]]|?秘境名称|?所属地区|?秘境类型，抓取时间 2026-11-11，共 52 条。
# 每条为 (秘境名, 类型, 所属地区)，类型与游戏内秘境分类一致：
#   "圣遗物秘境"=祝圣移涌可刷；"武器突破材料秘境"=炼武秘境；
#   "天赋技能材料秘境"=精通秘境；"BOSS秘境"=征讨领域；"一次性秘境"=任务/探索一次性
DOMAIN_TYPES = ["圣遗物秘境", "武器突破材料秘境", "天赋技能材料秘境",
                "BOSS秘境", "一次性秘境"]

# 类型简称：用于两级下拉第二级 "秘境名 · 简称" 的形式（BetterGI 二级项
# 显示 "秘境名 | 奖励"，宽度有限，这里用 2 字简称替代全称避免被省略号截断）
DOMAIN_TYPE_SHORT = {"圣遗物秘境": "圣遗物", "武器突破材料秘境": "武器",
                     "天赋技能材料秘境": "天赋", "BOSS秘境": "首领",
                     "一次性秘境": "一次性"}

# 一级分组顺序：沿海拔/版本推进的地区顺序（BetterGI「自动秘境」的秘境下拉
# 即"地区 → 秘境"两级级联，见 Helpers/DomainCascadingItems.cs）。
# 未在表中的地区按目录出现顺序追加到末尾，保证新地区不漏。
DOMAIN_AREAS = ["蒙德", "龙脊雪山", "璃月", "层岩巨渊", "稻妻", "须弥",
                "枫丹", "佩特莉可镇", "纳塔", "挪德卡莱", "至冬"]

DOMAIN_CATALOG = [
    ("铭记之谷", "圣遗物秘境", "蒙德"),
    ("仲夏庭园", "圣遗物秘境", "蒙德"),
    ("山风的荆冕", "圣遗物秘境", "蒙德"),
    ("芬德尼尔之顶", "圣遗物秘境", "龙脊雪山"),
    ("无妄引咎密宫", "圣遗物秘境", "璃月"),
    ("孤云凌霄之处", "圣遗物秘境", "璃月"),
    ("华池岩岫", "圣遗物秘境", "璃月"),
    ("山脊守望", "圣遗物秘境", "璃月"),
    ("岩中幽谷", "圣遗物秘境", "层岩巨渊"),
    ("椛染之庭", "圣遗物秘境", "稻妻"),
    ("沉眠之庭", "圣遗物秘境", "稻妻"),
    ("缘觉塔", "圣遗物秘境", "须弥"),
    ("赤金的城墟", "圣遗物秘境", "须弥"),
    ("熔铁的孤塞", "圣遗物秘境", "须弥"),
    ("罪祸的终末", "圣遗物秘境", "枫丹"),
    ("临瀑之城", "圣遗物秘境", "枫丹"),
    ("褪色的剧场", "圣遗物秘境", "佩特莉可镇"),
    ("虹灵的净土", "圣遗物秘境", "纳塔"),
    ("荒废砌造坞", "圣遗物秘境", "纳塔"),
    ("霜凝的机枢", "圣遗物秘境", "挪德卡莱"),
    ("月童的库藏", "圣遗物秘境", "挪德卡莱"),
    ("逆悬的冰河", "圣遗物秘境", "至冬"),

    ("塞西莉亚苗圃", "武器突破材料秘境", "蒙德"),
    ("震雷连山密宫", "武器突破材料秘境", "璃月"),
    ("砂流之庭", "武器突破材料秘境", "稻妻"),
    ("有顶塔", "武器突破材料秘境", "须弥"),
    ("深潮的余响", "武器突破材料秘境", "枫丹"),
    ("深古瞭望所", "武器突破材料秘境", "纳塔"),
    ("失落的月庭", "武器突破材料秘境", "挪德卡莱"),
    ("妄念的创痕", "武器突破材料秘境", "至冬"),

    ("忘却之峡", "天赋技能材料秘境", "蒙德"),
    ("太山府", "天赋技能材料秘境", "璃月"),
    ("菫色之庭", "天赋技能材料秘境", "稻妻"),
    ("昏识塔", "天赋技能材料秘境", "须弥"),
    ("苍白的遗荣", "天赋技能材料秘境", "枫丹"),
    ("蕴火的幽墟", "天赋技能材料秘境", "纳塔"),
    ("无光的深都", "天赋技能材料秘境", "挪德卡莱"),
    ("荒坠的圣迹", "天赋技能材料秘境", "至冬"),

    ("深入风龙废墟", "BOSS秘境", "蒙德"),
    ("待解「弈局」", "BOSS秘境", "蒙德"),
    ("进入「黄金屋」", "BOSS秘境", "璃月"),
    ("「伏龙树」之底", "BOSS秘境", "璃月"),
    ("鸣神岛·天守", "BOSS秘境", "稻妻"),
    ("梦想乐土之殁", "BOSS秘境", "稻妻"),
    ("净琉璃工坊", "BOSS秘境", "须弥"),
    ("肇始之乡", "BOSS秘境", "须弥"),
    ("万有涅槃缚境", "BOSS秘境", "须弥"),
    ("异界余影", "BOSS秘境", "枫丹"),
    ("零落丘墟", "BOSS秘境", "枫丹"),
    ("碑碣的记录", "BOSS秘境", "纳塔"),
    ("赝月的研究所", "BOSS秘境", "挪德卡莱"),

    ("晴雨的经纬", "一次性秘境", "须弥"),
]

# 本地覆盖文件（可选）：{"updated": "...", "domains": [[名, 类型, 地区], ...]}
# 存在时与内置表按秘境名合并（同名以本地为准），游戏更新后无需改代码即可补全新秘境。
DOMAIN_CATALOG_PATH = os.path.join(_DATA_DIR, "domain_catalog.json")


# BetterGI 传送点数据（tp.json）里的秘境点类型 -> 本工具类型
BGI_DOMAIN_TYPE_MAP = {
    "BlessDomain": "圣遗物秘境",
    "ForgeryDomain": "武器突破材料秘境",
    "MasteryDomain": "天赋技能材料秘境",
    "TrounceDomain": "BOSS秘境",
    "OneTimeDomain": "一次性秘境",
}
# BetterGI 的 country 粒度较粗，这三个细分地区改用 areas 命中判定
BGI_SUB_AREAS = {"蒙德": "龙脊雪山", "璃月": "层岩巨渊", "枫丹": "佩特莉可镇"}
_BGI_DOMAIN_CACHE = {}

# ---------------------------------------------------------- 材料秘境开放日标记
# 每日轮换的材料秘境（ForgeryDomain/MasteryDomain）在 BetterGI 的秘境下拉里带
# 开放日标记，形如「昏识塔 | 「诤言」(1/4) 「巧思」(2/5) 「笃行」(3/6)」。
# days 为周几（1=周一 … 6=周六）：同一地区三组材料分别周一/周四、周二/周五、
# 周三/周六开放，周日全开，故标记写作 (起始星期/结束星期)。
# 匹配方式：系列名（如「诤言」、凛风奔狼）做子串匹配奖励全名（如「「诤言」的哲学」）。
# 数据来源：米哈游百科秘境页（昏识塔、无光的深都、失落的月庭、妄念的创痕、
# 荒坠的圣迹）+ Fandom 天赋培养素材/武器突破素材页，2026-11-21 核对。
DOMAIN_WEEKDAY_MAP = {
    "mastery": {
        "蒙德": {"「自由」": [1, 4], "「抗争」": [2, 5], "「诗文」": [3, 6]},
        "璃月": {"「繁荣」": [1, 4], "「勤劳」": [2, 5], "「黄金」": [3, 6]},
        "稻妻": {"「浮世」": [1, 4], "「风雅」": [2, 5], "「天光」": [3, 6]},
        "须弥": {"「诤言」": [1, 4], "「巧思」": [2, 5], "「笃行」": [3, 6]},
        "枫丹": {"「公平」": [1, 4], "「正义」": [2, 5], "「秩序」": [3, 6]},
        "纳塔": {"「角逐」": [1, 4], "「焚燔」": [2, 5], "「纷争」": [3, 6]},
        "挪德卡莱": {"「月光」": [1, 4], "「乐园」": [2, 5], "「浪迹」": [3, 6]},
        "至冬": {"「慈爱」": [1, 4], "「坚忍」": [2, 5], "「荣光」": [3, 6]},
    },
    "forgery": {
        "蒙德": {"高塔孤王": [1, 4], "凛风奔狼": [2, 5], "狮牙斗士": [3, 6]},
        "璃月": {"孤云寒林": [1, 4], "雾海云间": [2, 5], "漆黑陨铁": [3, 6]},
        "稻妻": {"远海夷地": [1, 4], "鸣神御灵": [2, 5], "今昔剧画": [3, 6]},
        "须弥": {"谧林涓露": [1, 4], "绿洲花园": [2, 5], "烈日威权": [3, 6]},
        "枫丹": {"悠古弦音": [1, 4], "纯圣露滴": [2, 5], "无垢之海": [3, 6]},
        "纳塔": {"贡祭炽心": [1, 4], "谵妄圣主": [2, 5], "神合秘烟": [3, 6]},
        "挪德卡莱": {"奇巧秘器": [1, 4], "长夜燧火": [2, 5], "终北遗嗣": [3, 6]},
        "至冬": {"苍星军势": [1, 4], "藏窖灵浆": [2, 5], "凛雪帝皇": [3, 6]},
    },
}
# 本工具秘境类型 -> 开放日表的二级键（其余类型不加标记）
DOMAIN_WEEKDAY_KINDS = {"武器突破材料秘境": "forgery", "天赋技能材料秘境": "mastery"}
# 可选覆盖文件：{"mastery": {地区: {系列名: [1,4]}}, "forgery": {...}}，按地区合并
DOMAIN_WEEKDAY_MAP_PATH = os.path.join(_DATA_DIR, "domain_weekday_map.json")


def _copy_domain_row(d) -> dict:
    """秘境目录条目浅拷贝（rewards 列表一并复制，防止调用方改到缓存）。"""
    row = dict(d)
    row["rewards"] = list(d.get("rewards") or [])
    return row


def bgi_domain_rewards(pt) -> list:
    """取 BetterGI 传送点数据里某个秘境点的 rewards（奖励名列表）。

    tp.json 的秘境点形如 {"name": "熔铁的孤塞", "type": "BlessDomain",
    "rewards": ["水仙之梦", "花海甘露之光"]}。缺失（None）或类型异常时返回 []，
    元素统一转字符串并去掉空项、去重，保持 BetterGI 原始顺序。
    兼容 rewards 写成空格分隔字符串的情况（如 "水仙之梦 花海甘露之光"）。
    """
    if not isinstance(pt, dict):
        return []
    raw = pt.get("rewards")
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, (list, tuple)):
        return []
    out, seen = [], set()
    for it in raw:
        txt = str(it or "").strip()
        if txt and txt not in seen:
            seen.add(txt)
            out.append(txt)
    return out


def domain_weekday_map() -> dict:
    """材料秘境开放日映射（内置 DOMAIN_WEEKDAY_MAP + 数据目录覆盖文件）。

    覆盖文件按 kind/地区/系列名逐层合并，同名系列以覆盖文件的星期为准，
    方便游戏新增材料/调整轮换时无需改代码即可修正。
    """
    base = {kind: {area: dict(items or {}) for area, items in (groups or {}).items()}
            for kind, groups in DOMAIN_WEEKDAY_MAP.items()}
    try:
        if os.path.exists(DOMAIN_WEEKDAY_MAP_PATH):
            with open(DOMAIN_WEEKDAY_MAP_PATH, "r", encoding="utf-8") as f:
                local = json.load(f)
            for kind in ("mastery", "forgery"):
                groups = (local or {}).get(kind) or {}
                if not isinstance(groups, dict):
                    continue
                for area, items in groups.items():
                    if not isinstance(items, dict):
                        continue
                    bucket = base.setdefault(kind, {}).setdefault(str(area), {})
                    for series, days in items.items():
                        if isinstance(days, (list, tuple)) and days:
                            bucket[str(series)] = [int(d) for d in days]
    except Exception:
        pass
    return base


def domain_reward_days(reward, kind, area="", table=None) -> list:
    """单个奖励名命中的开放日列表（如 [1, 4]），未命中返回 []。

    kind 取 "forgery" / "mastery"（其余类型不查表）。先查该秘境所属地区，
    再回退到其他地区，避免地区名口径不一致导致漏匹配。
    """
    text = str(reward or "")
    if not text or not kind:
        return []
    groups = (table if table is not None else domain_weekday_map()).get(kind) or {}
    order = []
    if area and area in groups:
        order.append(groups[area])
    order += [items for a, items in groups.items() if a != area]
    for items in order:
        for series, days in (items or {}).items():
            if series and series in text:
                got = sorted({int(d) for d in days if 1 <= int(d) <= 7})
                if got:
                    return got
    return []


def domain_reward_labels(rewards, kind="", area="") -> list:
    """把奖励列表转成带开放日标记的显示文本（BetterGI 同款）。

    仅材料秘境（kind = "forgery" / "mastery"）加标记，其余类型原样返回：
    - 全部奖励都命中映射：按起始星期升序重排，如「诤言」(1/4) →「巧思」(2/5)
      →「笃行」(3/6)（与 BetterGI 秘境下拉一致）；
    - 部分命中：保持 BetterGI 原始顺序，命中项加标记，未命中项原样；
    - 全部未命中：不加标记，原样返回。
    """
    names = [str(r).strip() for r in (rewards or []) if str(r).strip()]
    if not names or not kind:
        return names
    table = domain_weekday_map()
    marks = [domain_reward_days(n, kind, area, table) for n in names]
    rows = list(zip(names, marks))
    if marks and all(marks):
        rows.sort(key=lambda r: (r[1][0], r[1][-1]))
    return [f"{n}({d[0]}/{d[-1]})" if d else n for n, d in rows]


def domain_label(name, rewards=None, dtype="", area="") -> str:
    """秘境下拉二级项显示文本，对齐 BetterGI「秘境名 | 奖励1 奖励2」。

    竖线两侧各一个空格，多个奖励以单个空格分隔；rewards 为空时只显示秘境名
    （BetterGI 对没有奖励数据的秘境同样只显示名字）。dtype 是材料秘境时，奖励
    追加开放日标记（如「「诤言」的哲学(1/4)」），见 domain_reward_labels。
    该文本仅用于显示，下拉回写的值始终是纯秘境名。
    """
    name = str(name or "").strip()
    items = domain_reward_labels(rewards, DOMAIN_WEEKDAY_KINDS.get(dtype, ""), area)
    if not items:
        return name
    return f"{name} | {' '.join(items)}"


def bettergi_domain_tp_path(cfg=None) -> str:
    """BetterGI 传送点数据文件路径，缺失返回 ""。"""
    base = bettergi_install_dir(cfg)
    if not base:
        return ""
    p = os.path.join(base, "GameTask", "AutoTrackPath", "Assets", "tp.json")
    return p if os.path.isfile(p) else ""


def bettergi_domain_catalog(cfg=None) -> list:
    """从 BetterGI 传送点数据读取秘境目录 [{"name","type","area"}]。

    数据源为 <BetterGI>/GameTask/AutoTrackPath/Assets/tp.json 的 points：
    取 type ∈ BlessDomain / ForgeryDomain / MasteryDomain / TrounceDomain /
    OneTimeDomain 的点，name 即一条龙配置 DomainName 的取值，country/areas
    给出所属地区。BetterGI 随游戏版本更新该文件，因此本工具无需再手工补录
    秘境，BetterGI 更新后自动跟随。文件缺失或解析失败时返回 []。
    """
    p = bettergi_domain_tp_path(cfg)
    if not p:
        return []
    try:
        st = os.stat(p)
    except Exception:
        return []
    key = (p, st.st_mtime, st.st_size)
    cached = _BGI_DOMAIN_CACHE.get(key)
    if cached is not None:
        return [_copy_domain_row(d) for d in cached]
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    scenes = data.get("data") if isinstance(data, dict) else data
    out, seen = [], set()
    for scene in scenes or []:
        if not isinstance(scene, dict):
            continue
        for pt in scene.get("points") or []:
            if not isinstance(pt, dict):
                continue
            typ = BGI_DOMAIN_TYPE_MAP.get(str(pt.get("type") or "").strip())
            if not typ:
                continue
            name = str(pt.get("name") or "").strip()
            if not name or name in seen:
                continue
            country = str(pt.get("country") or "").strip()
            areas = [str(a).strip() for a in (pt.get("areas") or [])]
            area = country or "其他"
            sub = BGI_SUB_AREAS.get(country)
            if sub and sub in areas:
                area = sub
            seen.add(name)
            # rewards 与 BetterGI 秘境下拉「秘境名 | 奖励」的奖励段同源
            out.append({"name": name, "type": typ, "area": area,
                        "rewards": bgi_domain_rewards(pt)})
    _BGI_DOMAIN_CACHE.clear()
    _BGI_DOMAIN_CACHE[key] = [_copy_domain_row(d) for d in out]
    return out


def load_domain_catalog() -> list:
    """返回秘境目录 [{"name","type","area","rewards"}]。

    数据源优先级：
    1. BetterGI 传送点数据（bettergi_domain_catalog）：随 BetterGI 更新自动
       跟随游戏版本，是本工具的主数据源；
    2. 内置 DOMAIN_CATALOG：BetterGI 不可用或未收录时兜底；
    3. 本地 domain_catalog.json 覆盖文件：手工修正/补录，优先级最高。
    rewards 是 BetterGI tp.json 里该秘境点的奖励列表，供下拉显示
    「秘境名 | 奖励1 奖励2」使用；内置表与覆盖文件没有奖励数据时沿用
    BetterGI 的值（覆盖文件也可以显式给出 rewards 覆盖）。
    输出顺序：地区顺序（DOMAIN_AREAS）+ 地区内原始书写顺序，不再按类型聚集，
    类型只用于下拉收录范围过滤（见 NOTE_DOMAIN_TYPES），不再作为显示后缀。
    """
    merged, order = {}, []
    rows = bettergi_domain_catalog()
    rows += [{"name": n, "type": t, "area": a} for n, t, a in DOMAIN_CATALOG]
    for d in rows:
        name = str(d.get("name") or "").strip()
        if not name or name in merged:
            continue
        order.append(name)
        merged[name] = {"name": name,
                        "type": str(d.get("type") or ""),
                        "area": str(d.get("area") or ""),
                        "rewards": list(d.get("rewards") or [])}
    try:
        if os.path.exists(DOMAIN_CATALOG_PATH):
            with open(DOMAIN_CATALOG_PATH, "r", encoding="utf-8") as f:
                local = json.load(f)
            rows = local.get("domains") if isinstance(local, dict) else local
            for row in rows or []:
                if isinstance(row, dict):
                    name = str(row.get("name") or "").strip()
                    typ = str(row.get("type") or "").strip()
                    area = str(row.get("area") or "").strip()
                    rewards = bgi_domain_rewards(row)
                elif isinstance(row, (list, tuple)) and row:
                    name = str(row[0] or "").strip()
                    typ = str(row[1] or "").strip() if len(row) > 1 else ""
                    area = str(row[2] or "").strip() if len(row) > 2 else ""
                    rewards = []
                else:
                    continue
                if not name:
                    continue
                if name not in merged:
                    order.append(name)
                old = merged.get(name, {})
                merged[name] = {"name": name,
                                "type": typ or old.get("type", ""),
                                "area": area or old.get("area", ""),
                                "rewards": rewards or list(old.get("rewards") or [])}
    except Exception:
        pass
    # 排序：地区顺序优先，地区内保持原始书写顺序（类型不再参与排序）
    rank = {a: i for i, a in enumerate(DOMAIN_AREAS)}
    first = {n: i for i, n in enumerate(order)}
    items = [merged[n] for n in order]
    return sorted(items, key=lambda d: (rank.get(d.get("area") or "", len(DOMAIN_AREAS)),
                                        first[d["name"]]))


def domain_names(*types) -> list:
    """按类型取真实秘境名（不传类型 = 全部），供下拉候选使用。"""
    want = {t for t in types if t}
    return [d["name"] for d in load_domain_catalog()
            if not want or d.get("type") in want]


def domain_groups(*types) -> list:
    """按地区分组的秘境下拉数据（两级选择第一级=地区，第二级=秘境）。

    返回 [{"area": 地区, "items": [{"name","type","label","rewards"}, ...]}, ...]：
    地区顺序取 DOMAIN_AREAS（未列出的地区按目录出现顺序排在其后），
    地区内顺序取目录书写顺序（与游戏内秘境列表顺序一致）。
    label 对齐 BetterGI 秘境下拉的「秘境名 | 奖励1 奖励2」（奖励来自 BetterGI
    tp.json 的 rewards，多个以空格分隔）；rewards 缺失时 label 就是秘境名本身。
    name 始终是纯秘境名，下拉回写配置（DomainName 等字段）只用 name。
    """
    want = {t for t in types if t}
    rows = [d for d in load_domain_catalog() if not want or d.get("type") in want]
    buckets, order = {}, []
    for d in rows:
        area = (d.get("area") or "").strip() or "其他"
        if area not in buckets:
            buckets[area] = []
            order.append(area)
        typ = d.get("type") or ""
        rewards = list(d.get("rewards") or [])
        buckets[area].append({"name": d["name"], "type": typ,
                              "rewards": rewards,
                              "label": domain_label(d["name"], rewards, typ, area)})
    rank = {a: i for i, a in enumerate(DOMAIN_AREAS)}
    first = {a: i for i, a in enumerate(order)}
    order.sort(key=lambda a: (rank.get(a, len(DOMAIN_AREAS)), first[a]))
    return [{"area": a, "items": buckets[a]} for a in order]


def save_domain_catalog(domains) -> bool:
    """写入本地覆盖文件（供在线刷新/手工补录新秘境使用）。"""
    rows = []
    for d in domains or []:
        if isinstance(d, dict):
            rows.append([d.get("name", ""), d.get("type", ""), d.get("area", "")])
        elif isinstance(d, (list, tuple)) and d:
            rows.append(list(d)[:3])
    data = {"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "domains": rows}
    try:
        _save_json_safe(DOMAIN_CATALOG_PATH, data)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 账号存储
def _poller():
    """构造便签/签到共用 Poller（内部共享同一 accounts 目录）。"""
    from mihoyo_notes import NotesPoller
    return NotesPoller(_DATA_DIR)


def list_accounts() -> list:
    """返回 [{ltuid, name, file, cookies}]，按 ltuid 排序。"""
    try:
        return _poller().list_accounts()
    except Exception:
        return []


def list_os_accounts() -> list:
    """返回国际服（HoYoLAB）账号 [{ltuid, name, file, cookies, region}]。

    国际服账号单独存在 accounts/hoyolab/ 下，list_accounts() 看不到它们，
    凡是需要「本软件已登录账号」全集的地方（签到绑定、国际服签到）都用
    list_all_accounts()，不要只调 list_accounts()。
    """
    try:
        return _poller().list_os_accounts()
    except Exception:
        return []


def list_all_accounts(region: str = "") -> list:
    """国服 + 国际服账号合并。region: ""=全部 / "cn"=仅国服 / "os"=仅国际服。

    国际服账号的 cookies 带 _region="hoyolab"，签到链路据此分流到国际服通道；
    国服账号的 cookies 没有该键，行为与改动前完全一致。
    """
    out = []
    if region in ("", "cn"):
        try:
            out.extend(list_accounts() or [])
        except Exception:
            pass
    if region in ("", "os"):
        try:
            out.extend(list_os_accounts() or [])
        except Exception:
            pass
    return out


def _match_app_sign_account(account_name="", mihoyo_name="", bind_ltuid=""):
    """按绑定 ltuid / 米游社名称匹配本软件已登录的米游社账号。

    bind_ltuid：编辑弹窗「绑定账号」下拉选中的 ltuid，优先级最高。
    未绑定（空）时只认账号编辑弹窗里的「米游社名称」输入框（mihoyo_name），
    与已登录账号的米游社昵称（mihoyo_checkin.display_name_of）比对；
    账号行名（account_name，用户自定义的「大号/小号」）与 ltuid 一律不参与
    名称匹配，避免名字撞车时签到到别的账号。米游社名称没填即视为无法匹配，
    由调用方跳过不执行。
    返回 list_accounts() 中的账号 dict（含 cookies），匹配不到返回 None。
    """
    lt = str(bind_ltuid or "").strip()
    mi = str(mihoyo_name or "").strip()
    try:
        # 国服 + 国际服一起取：国际服账号在 accounts/hoyolab/ 下，
        # 只取 list_accounts() 会漏掉，导致绑了国际服账号也匹配不到。
        accs = list_all_accounts() or []
    except Exception:
        accs = []
    # 1) 绑定 ltuid 精确匹配（最高优先级；账号退出/删除后不再用行名兜底）
    if lt:
        for a in accs:
            if not isinstance(a, dict) or not a.get("cookies"):
                continue
            if str(a.get("ltuid") or "").strip() == lt:
                return a
    # 2) 米游社名称 ↔ 已登录账号的米游社昵称（精确相等，不做包含/模糊匹配）
    if not mi:
        return None
    try:
        from mihoyo_checkin import display_name_of
    except Exception:
        return None
    for a in accs:
        if not isinstance(a, dict) or not a.get("cookies"):
            continue
        try:
            nick = str(display_name_of(dict(a.get("cookies") or {})) or "").strip()
        except Exception:
            nick = ""
        if nick and nick == mi:
            return a
    return None


def _run_app_checkin_signin(account_name, mihoyo_name="", log_func=None,
                            stop_event=None, bind_ltuid=""):
    """账号级「执行前本软件签到」：HTTP 直连 mihoyo_checkin.checkin_account。

    与账号签到页的网页签到走同一条 HTTP 通道，不依赖胡桃 / TeyvatGuide 窗口。
    bind_ltuid：编辑弹窗「绑定账号」选中的 ltuid，给了就精确匹配该已登录账号；
    未绑定时按账号编辑弹窗里的「米游社名称」匹配已登录账号的米游社昵称，
    米游社名称没填则直接跳过不执行（宁可不签，也不签错号）。
    返回 (ok, detail)；任何异常都在本函数内消化，调用方只记 warn 日志，
    绝不允许阻断后续一条龙任务。
    """
    log = log_func if callable(log_func) else (lambda *a, **k: None)
    _lt = str(bind_ltuid or "").strip()
    _mi = str(mihoyo_name or "").strip()
    if not _mi and not _lt:
        return False, "未填写「米游社名称」，已跳过（不执行）"
    acc = _match_app_sign_account(account_name, _mi, bind_ltuid=_lt)
    if not acc:
        if _lt:
            return False, "绑定的已登录账号不可用（可能已退出/删除），已跳过（不执行）"
        return False, f"本软件未登录米游社名称「{_mi}」的账号，已跳过（不执行）"
    try:
        from mihoyo_checkin import checkin_account
    except Exception as e:
        return False, f"签到模块不可用：{e}"
    if stop_event is None:
        import threading
        stop_event = threading.Event()
    risk_solver = None
    try:
        _settings = (load_config() or {}).get("settings") or {}
        _cap_url = str(_settings.get("checkin_captcha_url") or "").strip()
        if _cap_url:
            from mihoyo_checkin import make_http_risk_solver
            risk_solver = make_http_risk_solver(
                _cap_url,
                token=str(_settings.get("checkin_captcha_token") or ""),
                log_func=lambda txt: log(txt))
    except Exception:
        risk_solver = None
    try:
        r = checkin_account(dict(acc.get("cookies") or {}), _DATA_DIR,
                            log_func=lambda txt: log(txt),
                            stop_event=stop_event,
                            risk_solver=risk_solver) or {}
    except Exception as e:
        return False, f"签到异常：{e}"
    # 只认 checkin_account 的严格 ok（原神签到 + 米游币打卡都完成）；
    # 旧写法还看 is_signed，会把「原神签上、打卡失败」误当完成
    ok = bool(r.get("ok"))
    if r.get("need_verify") and not r.get("is_signed"):
        # 撞上极验风控：与账号签到页一致，弹内嵌极验滑块让用户拖过验证，
        # 拿到 challenge 后带 challenge 重发签到并复核真实状态（对齐 TG 的
        # createVerification → 极验 → verifyVerification → 重放 流程，不开网页）。
        # 此前的「直接跳过」会让风控已经触发却没有任何窗口出现，用户无从处理。
        _vok, _vdetail = _auto_web_verify_signin(
            acc, cookies=dict(acc.get("cookies") or {}),
            log_func=log, stop_event=stop_event, timeout_s=300.0)
        return bool(_vok), _vdetail
    detail = str(r.get("detail") or
                 ("已完成" if r.get("is_signed") else "完成" if ok else "未完成"))
    # 今日已签到（重复执行）也算完成，避免误报「未完成」；
    # 新结构已带 bbs_ok/genshin_ok 与未完成项，不再用文本兜底抬成完成
    if not ok and "bbs_ok" not in r and ("已签到" in detail or "已完成" in detail):
        ok = True
    return ok, detail


def fetch_events_all() -> list:
    """逐账号拉取原神活动日历，单账号失败不影响其他账号。

    返回 [{ltuid, name, ok, events/error}]；events 含活动列表/卡池/常驻挑战。
    """
    try:
        return _poller().fetch_events_all()
    except Exception:
        return []


# ---------------------------------------------------------------- 登录桥接
def send_sms_captcha(phone: str, aigis: str = "") -> dict:
    from mihoyo_login import send_sms_captcha
    return send_sms_captcha(phone, aigis)


def login_by_captcha(phone: str, code: str, action_type: str = "",
                     aigis: str = "") -> dict:
    from mihoyo_login import login_by_captcha
    return login_by_captcha(phone, code, action_type, aigis)


def build_aigis(session_id: str, validate) -> str:
    """极验结果拼 aigis（session_id;base64(validate)），对齐 TG。"""
    from mihoyo_login import build_aigis as _b
    return _b(session_id, validate)


def open_geetest(session_id: str = "", params=None, parent=None) -> dict:
    """弹出极验滑块（aigis 通道），返回 {"ok", "validate", "reason"}。"""
    import webview_login
    return webview_login.open_geetest(session_id, params, parent=parent)


def login_by_password(account: str, password: str) -> dict:
    from mihoyo_login import login_by_password
    return login_by_password(account, password)


def risk_send_code(risk: dict, aigis: str = "") -> dict:
    """密码登录命中风控（-3235）时下发短信验证码，供 UI 弹框前调用。

    aigis 为空即首次发码；被要求人机验证时由 UI 弹极验后回填重发。
    """
    from mihoyo_login import risk_send_code
    return risk_send_code(risk, aigis)


def risk_finish(risk: dict, code: str, phone: str = "",
                password: str = "", aigis: str = "") -> dict:
    """提交风控验证码并重新登录取完整 Cookie，返回结构与 login_by_password 一致。"""
    from mihoyo_login import risk_finish
    return risk_finish(risk, code, phone, password, aigis)


def parse_cookie_str(cookie_str: str) -> dict:
    try:
        from mihoyo_notes import parse_cookie_str
        return parse_cookie_str(cookie_str)
    except Exception:
        return {}


def save_login_cookies(cookies: dict, display_name: str,
                       accounts_dir: str = "") -> dict:
    """登录成功后写入账号存储，返回 {ltuid, name, file, uid, has_stoken}。"""
    from mihoyo_login import save_login_cookies
    return save_login_cookies(cookies, display_name,
                              accounts_dir or ACCOUNTS_DIR)


def cookie_str(cookies: dict) -> str:
    """把 dict 形式的 cookie 拼成可复制/可入库的 cookie 字符串。"""
    from mihoyo_notes import _cookie_str
    return _cookie_str(cookies)


def remove_account(ltuid: str) -> None:
    """删除本地账号存储（账号 json + 设备指纹文件），供 UI 删除账号使用。"""
    ltuid = str(ltuid or "")
    if not ltuid:
        return
    try:
        # 走 _poller() 统一入口：它内联导入 NotesPoller 并传数据根目录 (_DATA_DIR)。
        # 此前直接写 NotesPoller(ACCOUNTS_DIR) 且模块级未导入，会两项都出错：
        # ① NameError 被下方 except 吞掉；② __init__ 内部再拼一层 "accounts"，
        # 变成 accounts/accounts 删不到文件 —— 表现为「删除账号后列表消失但磁盘 json/指纹仍在」。
        _poller().remove_account(ltuid)
    except Exception:
        # 文件被占用等场景不阻断 UI 删除流程
        pass


def fetch_user_profile(cookies: dict) -> dict:
    """获取米游社账号公开资料（昵称/头像 URL，真实接口）。"""
    from mihoyo_login import fetch_user_profile
    return fetch_user_profile(cookies)


def refresh_cookies(cookies: dict) -> dict:
    """用 stoken 真实刷新 Cookie 并写回账号存储（对齐胡桃工具箱）。"""
    from mihoyo_login import refresh_cookies
    return refresh_cookies(cookies, ACCOUNTS_DIR)


def fetch_game_avatar(cookies: dict) -> str:
    """拉取当前账号的原神游戏头像 URL（真实 game_record 接口，非米游社头像）。"""
    from mihoyo_notes import fetch_game_avatar as _fetch
    return _fetch(cookies)


def fetch_game_profile(cookies: dict) -> dict:
    """拉取当前账号的「游戏内资料」：昵称 + 头像（role.nickname / game_head_icon）。

    与米游社账号资料严格区分，供「角色」卡片展示。设备指纹沿用账号自身
    .fp_<ltuid>.json（缺失则该请求不带 x-rpc-device_fp，可能出现风控 5003）。
    """
    from mihoyo_notes import fetch_game_profile as _fetch
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    fp_file = os.path.join(ACCOUNTS_DIR, f".fp_{ltuid}.json") if ltuid else ""
    if fp_file and not os.path.exists(fp_file):
        fp_file = ""
    return _fetch(cookies, fp_file)


# ---------------------------------------------------------------- HoYoLAB 桥接
def hl_save_cookie(cookie_str_in: str, display_name: str = "") -> dict:
    """HoYoLAB 手动 Cookie 真实入库（子目录 accounts/hoyolab/）。

    返回 {ltuid, name, file, uid, has_stoken, profile}；失败抛异常。
    """
    from mihoyo_login import hl_save_cookie
    return hl_save_cookie(cookie_str_in, display_name, ACCOUNTS_DIR)


def hl_login_by_account(account: str, password: str) -> dict:
    """HoYoLAB 账号密码登录（国际服 loginByPassword 真实请求）。"""
    from mihoyo_login import hl_login_by_account
    return hl_login_by_account(account, password)


def hl_fetch_profile(cookies: dict) -> dict:
    """HoYoLAB 账号资料（真实 getUserFullInfo）。"""
    from mihoyo_login import hl_fetch_profile
    return hl_fetch_profile(cookies)


def hl_get_game_uid(cookies: dict) -> str:
    """HoYoLAB 绑定列表取第一个 hk4e_global UID。"""
    from mihoyo_login import hl_get_game_uid
    return hl_get_game_uid(cookies)


# ---------------------------------------------------------------- 网页登录（WebView 通道）
def save_web_cookies(cookies: dict, region: str = "",
                     display_name: str = "") -> dict:
    """网页登录（内嵌 WebView 抓到的真实 Cookie）入库，国服/国际服自动分流。"""
    from mihoyo_login import save_web_cookies
    return save_web_cookies(cookies, region=region, display_name=display_name,
                            accounts_dir=ACCOUNTS_DIR)


def webengine_status() -> tuple:
    """内嵌登录窗口可用性（缺 PySide6-WebEngine 时如实返回原因）。"""
    try:
        import webview_login
        return webview_login.webengine_available()
    except Exception as e:
        return False, f"网页登录模块加载失败：{e}"


def open_web_login(key: str = "hoyolab", parent=None, start_url: str = "",
                   title: str = "", timeout_s: int = 0) -> dict:
    """打开内嵌网页登录窗口并返回抓到的 Cookie（真实浏览器会话）。"""
    import webview_login
    return webview_login.open_web_login(key, parent=parent,
                                        start_url=start_url, title=title,
                                        timeout_s=timeout_s)


def sms_web_login_url() -> str:
    """米游社通行证「短信验证码登录」页直达地址（内嵌 WebView 用）。

    短信发码被风控要求人机验证（极验）时，纯 HTTP 无法通过，
    直接在内嵌页面里完成验证 + 收码 + 登录，再抓 Cookie 入库。
    """
    import mihoyo_login
    return mihoyo_login.sms_login_page_url()


def open_aigis(aigis_url: str, parent=None) -> dict:
    """人机验证（aigis）窗口：打开真实挑战页让用户完成验证。"""
    import webview_login
    return webview_login.open_aigis(aigis_url, parent=parent)


def write_profile_cache(ltuid: str, avatar_url: str = "",
                        nickname: str = "") -> None:
    """把拉取到的头像/昵称缓存写回账号文件（下次启动优先显示缓存）。
    文件不存在或写入失败时静默忽略。"""
    path = os.path.join(ACCOUNTS_DIR, f"{ltuid}.json")
    try:
        import mihoyo_notes
        acc = mihoyo_notes.load_account_json(path)
    except Exception:
        return
    if avatar_url:
        acc["_avatar_url"] = avatar_url
    if nickname:
        acc["_profile_name"] = nickname
    try:
        import mihoyo_notes
        mihoyo_notes.save_account_json(path, acc)
    except Exception:
        pass


def write_game_cache(ltuid: str, nickname: str = "", head_icon: str = "",
                     level="") -> None:
    """把游戏内昵称/头像/等级预存进账号文件。

    下次启动或切换账号时先用这份旧值渲染角色卡，等后台刷新成功后再覆盖，
    避免每次都先露出空头像或首字占位。文件缺失/写入失败时静默忽略。
    """
    lt = str(ltuid or "").strip()
    if not lt:
        return
    path = os.path.join(ACCOUNTS_DIR, f"{lt}.json")
    try:
        import mihoyo_notes
        acc = mihoyo_notes.load_account_json(path)
    except Exception:
        return
    if nickname:
        acc["_game_name"] = nickname
    if head_icon:
        acc["_game_avatar"] = head_icon
    if level:
        acc["_game_level"] = level
    try:
        import mihoyo_notes
        mihoyo_notes.save_account_json(path, acc)
    except Exception:
        pass


# ---------------------------------------------------------------- Worker 基类
try:
    from PySide6.QtCore import QThread, Signal
    _HAS_QT = True
except Exception:
    _HAS_QT = False

# ------------------------------------------------ 主线程 UI 桥：网页通道人工验证
# 对齐胡桃工具箱做法：HTTP 签到撞上极验(gt/challenge)时不本地逆算，而是弹内嵌
# WebView 让用户在官方页面手动过验证。弹窗必须在主线程，故用 QObject 信号跨线程
# 排队（队列连接自动调度到本对象所属线程）。
if _HAS_QT:
    from PySide6.QtCore import QObject as _QObject

    class _WebVerifyBridge(_QObject):
        request = Signal(object)

    _WEB_VERIFY_BRIDGE = _WebVerifyBridge()  # 随 gmt_backend 在主线程 import，归属主线程

    def _handle_web_verify(payload):
        """主线程：弹出内嵌极验滑块窗口并取回验证结果，不做任何网络请求。

        createVerification / verifyVerification 都是 HTTP，一律交给调用方 worker
        线程完成（见 _make_geetest_solver）；主线程只负责把窗口摆出来，
        避免关窗瞬间界面僵住。窗口结果是极验 getValidate() 的原始对象。
        """
        log = payload.get("log") or (lambda lv, t: None)
        name = payload.get("name") or payload.get("uid") or ""
        try:
            import webview_checkin as _wv
            ok_eng, reason = _wv.webengine_available()
            if not ok_eng:
                payload["result"] = {"ok": False, "detail": reason,
                                     "gt_result": None}
                log("warn", f"[极验验证] {name} 无法开窗：{reason}")
                return
            log("info", f"[极验验证] 为 {name} 弹出极验滑块窗口，请拖动滑块完成验证")
            win = _wv.open_geetest(payload.get("gt_data") or {},
                                   parent=payload.get("parent"),
                                   name=str(name or ""),
                                   timeout_ms=int(payload.get("timeout_ms") or 0))
            payload["result"] = {"ok": bool(win.get("ok")),
                                 "detail": win.get("detail") or "",
                                 "gt_result": win.get("result")}
            log("info" if win.get("ok") else "warn",
                f"[极验验证] {name} {win.get('detail') or ''}")
        except Exception as e:
            payload["result"] = {"ok": False, "detail": f"极验窗口异常：{e}",
                                 "gt_result": None}
            log("err", f"[极验验证] {name} 异常：{e}")
        finally:
            payload["done"].set()

    _WEB_VERIFY_BRIDGE.request.connect(_handle_web_verify)
else:
    _WEB_VERIFY_BRIDGE = None


def _make_geetest_solver(name, log_func=None, stop_event=None, timeout_s=180.0):
    """构造极验滑块求解器：worker 线程里把 gt 参数丢给主线程弹窗并等结果。

    mihoyo_checkin.get_geetest_challenge() 会在本线程（worker）调用它：
    入参是 create_verification() 的结果，出参是极验 getValidate() 的原始对象。
    无 Qt / 用户取消 / 超时一律返回 None —— 绝不伪造通过。
    """
    def _log(lv, txt):
        if callable(log_func):
            try:
                log_func(lv, txt)
            except Exception:
                pass

    def _solver(create_data):
        if _WEB_VERIFY_BRIDGE is None:
            _log("warn", "[极验验证] 当前环境无法弹出滑块窗口（无 Qt）")
            return None
        gt_keys = ("gt", "challenge", "risk_type", "use_v4", "new_captcha")
        payload = {
            "gt_data": {k: v for k, v in dict(create_data or {}).items()
                        if k in gt_keys},
            "name": name,
            "parent": None,
            "timeout_ms": int(max(30.0, float(timeout_s)) * 1000),
            "log": _log,
            "result": None,
            "done": threading.Event(),
        }
        try:
            _WEB_VERIFY_BRIDGE.request.emit(payload)
        except Exception as e:
            _log("err", f"[极验验证] 弹出滑块窗口失败：{e}")
            return None
        waited = 0.0
        next_tip = 30.0
        while not payload["done"].wait(0.2):
            waited += 0.2
            if stop_event is not None and stop_event.is_set():
                _log("warn", f"[极验验证] 已停止，滑块验证未完成（已等 {waited:.0f} 秒）")
                return None
            if waited >= next_tip:
                next_tip += 30.0
                _log("info", f"[极验验证] 仍在等待滑块验证（已等 {waited:.0f} 秒，"
                             f"最多 {timeout_s:.0f} 秒）")
            if waited >= timeout_s:
                _log("warn", f"[极验验证] 等待滑块超时（已等 {waited:.0f} 秒）")
                return None
        res = payload.get("result") or {}
        return res.get("gt_result") if res.get("ok") else None

    return _solver


def _replay_signin_with_challenge(cookies, uid, challenge, data_dir="",
                                  log_func=None):
    """带 x-rpc-challenge 重发签到并复核真实状态。

    对齐 TG：米游币打卡 apiHubReq.signIn(ck, gid=2, challenge)、原神 luna 签到在
    服务端要求时追加 x-rpc-challenge。返回 {"ok","detail","bbs_ok","gs_ok"}：
    有游戏 UID 时以 luna/info 复核为准，没有 UID 的纯米游币账号才看打卡 retcode。
    """
    def _log(lv, txt):
        if callable(log_func):
            try:
                log_func(lv, txt)
            except Exception:
                pass

    out = {"ok": False, "detail": "", "bbs_ok": False, "gs_ok": False}
    challenge = str(challenge or "")
    if not challenge:
        out["detail"] = "没有可用的 challenge，无法重发签到"
        return out
    try:
        import mihoyo_checkin as _mc
    except Exception as e:
        out["detail"] = f"导入签到模块失败：{e}"
        return out
    use_cookies = dict(cookies or {})

    # 1) 米游币打卡（gids=2）带 challenge 重放
    #    米游币任务开关（config 顶层 bbs_mission_enabled）关闭时不做打卡重发，
    #    只复核原神签到——自动签到默认只做原神签到，不能借验证重放把米游币补上。
    bbs_ok = True                     # 开关未开启 = 不参与判定，视为无缺口
    bbs_txt = ""
    if not _mc.bbs_mission_enabled(data_dir):
        bbs_txt = "米游币打卡：跳过（米游币任务开关未开启）"
        # 开关关闭是默认正常状态，不打日志
    else:
        try:
            bbs = _mc.bbs_sign(use_cookies, challenge=challenge) or {}
            rc = bbs.get("retcode")
            _already = bool(bbs.get("already_signed")) or rc == -5003
            bbs_ok = bool(_already or rc == 0)
            if bbs_ok:
                _pts = bbs.get("points")
                bbs_txt = ("米游币打卡：成功（今日已打过卡）" if _already
                           else "米游币打卡：成功"
                           + (f"（+{_pts} 米游币）" if _pts else ""))
            else:
                _why = bbs.get("message") or ("服务端返回 retcode=" + str(rc))
                bbs_txt = "米游币打卡：失败（" + str(_why) + "）"
        except Exception as e:
            bbs_ok = False
            bbs_txt = f"米游币打卡：失败（请求异常：{e}）"
        _log("info" if bbs_ok else "warn", f"[极验验证] {bbs_txt}")

    # 2) 原神 luna 签到带 challenge 重放
    gs_ok = False
    gs_txt = ""
    if uid:
        try:
            gs = _mc.genshin_sign(use_cookies, str(uid),
                                  data_dir=data_dir or "",
                                  risk={"challenge": challenge,
                                        "validate": ""}) or {}
            rc = gs.get("retcode")
            gs_ok = bool(gs.get("already_signed") or rc == 0)
            if gs_ok:
                gs_txt = ("原神签到：成功（今日已签到）" if gs.get("already_signed")
                          else "原神签到：成功")
            else:
                _why = gs.get("message") or ("服务端返回 retcode=" + str(rc))
                gs_txt = "原神签到：失败（" + str(_why) + "）"
        except Exception as e:
            gs_ok = False
            gs_txt = f"原神签到：失败（请求异常：{e}）"
        _log("info" if gs_ok else "warn", f"[极验验证] {gs_txt}")

    # 3) 复核原神签到真实状态（luna/info）。说明：复核只用于确认原神签到，
    #    米游币打卡结论直接取上面的打卡结果，不再用「复核未确认」这种中间态措辞。
    if uid:
        try:
            import webview_checkin as _wv
            chk = _wv.verify_signed(use_cookies, str(uid), data_dir) or {}
            if bool(chk.get("is_sign")):
                gs_ok = True
                gs_txt = "原神签到：成功"
            else:
                gs_ok = False
                gs_txt = "原神签到：失败（服务端仍显示今日未签到）"
                _log("warn", f"[极验验证] {gs_txt}")
        except Exception as e:
            _log("warn", f"[极验验证] 原神签到状态查询失败：{e}")

    # 4) 汇总：按「米游币打卡」「原神签到」两条腿各自给直白结论
    if uid:
        out["ok"] = bool(bbs_ok and gs_ok)
    else:
        out["ok"] = bool(bbs_ok)
    out["bbs_ok"] = bool(bbs_ok)
    out["gs_ok"] = bool(gs_ok)
    _parts = [t for t in (bbs_txt, gs_txt) if t]
    out["detail"] = ("；".join(_parts) if _parts
                     else ("打卡成功" if out["ok"] else "打卡未成功"))
    return out


def _auto_web_verify_signin(acc, cookies=None, log_func=None, stop_event=None,
                            timeout_s=120.0):
    """自动签到撞上风控时：弹内嵌极验滑块 → 取 challenge → 带 challenge 重发签到。

    对齐 TG（createVerification → 内嵌极验 → verifyVerification → 重放原请求），
    全程不打开任何网页活动页。返回 (ok, detail)：只有复核确认已签到才算成功；
    无 Qt / 用户取消 / 超时 / 未取得 challenge 一律返回失败且不抛异常，
    调用方（一条龙、调度组）照常执行后续任务。
    """
    log = log_func if callable(log_func) else (lambda *a, **k: None)
    if not _HAS_QT or _WEB_VERIFY_BRIDGE is None:
        return False, "米游币打卡触发人机验证，但当前环境无法弹出滑块窗口（无 Qt），已跳过"
    acc = acc if isinstance(acc, dict) else {}
    use_cookies = dict(cookies or acc.get("cookies") or {})
    # UID 兜底：账号 dict 顶层不一定带 _game_uid，签到链路常把它存在 cookies 里
    uid = str(acc.get("_game_uid") or acc.get("uid")
              or use_cookies.get("_game_uid") or "")
    name = acc.get("name") or acc.get("ltuid") or ""

    def _bridge_log(_lv, txt):
        try:
            log(txt)
        except Exception:
            pass

    try:
        log(f"[极验验证] {name} 触发风控，正在弹出极验滑块，请在 {timeout_s:.0f} 秒内完成验证")
    except Exception:
        pass
    try:
        import mihoyo_checkin as _mc
    except Exception as e:
        return False, f"导入签到模块失败：{e}"
    solver = _make_geetest_solver(name, _bridge_log, stop_event, timeout_s)
    try:
        challenge = _mc.get_geetest_challenge(
            use_cookies, solver,
            log_func=lambda t: _bridge_log("info", t)) or ""
    except Exception as e:
        return False, f"极验验证异常：{e}"
    if not challenge:
        return False, "极验验证未通过（未取得 challenge）"
    try:
        log(f"[极验验证] {name} 已取得 challenge，带 challenge 重发签到请求")
    except Exception:
        pass
    res = _replay_signin_with_challenge(
        use_cookies, uid, challenge, _DATA_DIR,
        log_func=lambda lv, t: _bridge_log(lv, t))
    return bool(res.get("ok")), str(res.get("detail") or "")


# ── 全局运行锁（排队式）──────────────────────────────────────────────────
# 自动化任务、调度器任务、定时引擎、签到等多条链路都会操作同一套 胡桃/原神/BetterGI。
# 并发执行时两边会同时切号，导致签到落到错误账号（串号）。这里用一把进程级
# 排队锁把「会碰游戏/胡桃的主流程」串行化：已有任务在执行时不放弃，而是排队；
# 前一个任务结束后按 FIFO 顺序自动接续（定时触发同样排队）。排队期间可按停止取消。
_RUN_COND = threading.Condition()
_RUN_LOCK_HOLDER = {"name": ""}
_RUN_WAITERS = []          # 排队中的 (token, owner)，FIFO


def run_lock_state():
    """返回 (当前持有者名称, 排队数量)，供 UI 判断是否仍处于串联执行期。"""
    with _RUN_COND:
        return str(_RUN_LOCK_HOLDER.get("name") or ""), len(_RUN_WAITERS)


def _acquire_run_lock(owner, log_func=None, done_func=None, stop_event=None):
    """排队式获取全局运行锁。

    空闲时立即获得并返回 True；被占用时进入 FIFO 队列等待，前序任务释放后
    自动接续。等待期间若 stop_event 被置位，则退出排队并返回 False。
    """
    _lg = log_func or (lambda *_: None)
    owner = str(owner or "")
    token = object()
    with _RUN_COND:
        holder = str(_RUN_LOCK_HOLDER.get("name") or "")
        if not holder:
            _RUN_LOCK_HOLDER["name"] = owner
            return True
        _RUN_WAITERS.append((token, owner))
        pos = len(_RUN_WAITERS)
        try:
            _lg("warn", f"[排队] 「{holder}」正在执行，「{owner}」已加入排队（第 {pos} 位），"
                        f"待前序任务结束后自动开始")
        except Exception:
            pass
        while True:
            if stop_event is not None and stop_event.is_set():
                for i, (tk, _n) in enumerate(_RUN_WAITERS):
                    if tk is token:
                        _RUN_WAITERS.pop(i)
                        break
                _RUN_COND.notify_all()
                try:
                    _lg("warn", f"[排队] 已取消排队：「{owner}」未执行")
                except Exception:
                    pass
                if done_func:
                    try:
                        done_func(False, f"排队中被停止，「{owner}」未执行")
                    except Exception:
                        pass
                return False
            if (_RUN_WAITERS and _RUN_WAITERS[0][0] is token
                    and not _RUN_LOCK_HOLDER.get("name")):
                _RUN_WAITERS.pop(0)
                _RUN_LOCK_HOLDER["name"] = owner
                _RUN_COND.notify_all()
                try:
                    _lg("info", f"[排队] 前序任务已结束，「{owner}」开始执行")
                except Exception:
                    pass
                return True
            _RUN_COND.wait(0.3)


def _release_run_lock():
    """释放全局运行锁并唤醒队列中的下一个任务（未持有时静默跳过）。"""
    with _RUN_COND:
        _RUN_LOCK_HOLDER["name"] = ""
        _RUN_COND.notify_all()


class BaseWorker(QThread if _HAS_QT else object):
    """签到/轮询 Worker 基类：带日志、进度信号。

    信号：
        log(lv: str, txt: str)          — 日志（lv ∈ info/ok/err/warn）
        progress(cur: int, tot: int, txt: str)
        finished(ok: bool, msg: str)    —— 自定义带参信号，遮蔽 QThread.finished
    """
    if _HAS_QT:
        log = Signal(str, str)
        progress = Signal(int, int, str)
        finished = Signal(bool, str)

    def emit_log(self, lv, txt):
        if _HAS_QT:
            self.log.emit(lv, txt)

    if _HAS_QT:
        # 浮窗日志标题栏右侧「当前任务」文本：空串 = 空闲（浮窗隐藏该标签）
        # 格式：[类型] · [账号] · [调度组名]，如「一条龙 · 夜雨l星辰」
        task_changed = Signal(str)

    if _HAS_QT:
        # 暂停态：True = 暂停中（浮窗标题栏把当前任务切成灰字「⏸ 已暂停」）
        task_paused = Signal(bool)

    def emit_task_changed(self, text):
        """上报当前正在运行的任务，供浮窗日志标题栏展示；空串表示空闲。"""
        if _HAS_QT:
            self.task_changed.emit(str(text or ""))

    def emit_task_paused(self, on):
        """上报暂停/恢复，供浮窗标题栏切换「⏸ 已暂停」灰态。"""
        if _HAS_QT:
            self.task_paused.emit(bool(on))

    def emit_progress(self, cur, tot, txt=""):
        if _HAS_QT:
            self.progress.emit(cur, tot, txt)

    def emit_done(self, ok, msg):
        # 任务结束即视为空闲，浮窗标题栏的「当前任务」随之隐藏
        self.emit_task_changed("")
        if _HAS_QT:
            self.finished.emit(ok, msg)

    # ---- 胡桃「启动即自动签到」公共入口（开关：config 顶层 hutao_auto_sign_launch）----
    def _hutao_autosign_enabled(self, cfg=None):
        """项目设置是否开启「胡桃启动即自动签到」。"""
        _cfg = cfg if isinstance(cfg, dict) else getattr(self, "cfg", None)
        if not isinstance(_cfg, dict):
            try:
                _cfg = load_config()
            except Exception:
                _cfg = {}
        return bool(_cfg.get("hutao_auto_sign_launch", False))

    def _hutao_autosign_cover(self, log_func=None, cfg=None):
        """确保本 Worker 链路已执行过一次「打开胡桃 → 自动签到」。

        返回 True 表示本次签到已由胡桃自动签到覆盖，调用方应跳过 UIA 逐个签到；
        返回 False 表示开关未开启或启动失败，调用方按原 UIA 方式处理。

        同一 Worker 内只真正执行一次（_hutao_autosign_state 缓存）：胡桃启动时
        会把所有账号一次签完，后续账号无需再打开、也无需再等。
        """
        if not self._hutao_autosign_enabled(cfg):
            return False
        state = getattr(self, "_hutao_autosign_state", None)
        if state is None:
            ok = hutao_auto_sign_start(log_func,
                                       getattr(self, "_stop_event", None),
                                       cfg if isinstance(cfg, dict) else None,
                                       getattr(self, "_pause_event", None))
            self._hutao_autosign_state = bool(ok)
            if not ok and log_func:
                log_func("[胡桃自动签到] 本次未能完成自动签到，回落原 UIA 逐个签到")
            return bool(ok)
        if state:
            if log_func:
                log_func("胡桃自动签到本次链路已执行过（启动时已一次性签完），跳过 UIA 签到")
        elif log_func:
            log_func("[胡桃自动签到] 此前启动失败，本账号回落原 UIA 签到")
        return bool(state)


class CheckinWorker(BaseWorker):
    """签到 Worker：支持按账号签到方式执行（本软件HTTP / 胡桃工具箱 / TeyvatGuide）。

    names:    可选，仅签到指定显示名对应的账号（None/空 = 全部账号）。
    sign_map: 可选，{账号名或ltuid: 签到方式}；账号无条目时回退全局配置。
    全局配置 checkin_method：
      - teyvatguide → 对全部账号执行 TeyvatGuide CDP 签到；
      - hutao → 仅对 checkin_hutao_accounts 列表内账号执行胡桃工具箱签到；
      - 其它（本软件）→ HTTP 直连签到。
    """

    if _HAS_QT:
        # 本软件（HTTP 直连）单账号签到结果：{name, ok, signed, already, detail}
        # 前端据此弹 message 提示；胡桃 / TeyvatGuide 通道不发出（它们的成功在
        # 各自软件界面里已有反馈，无需再弹）。
        account_done = Signal(dict)

        # 网页通道撞上人机验证、需要用户在本机点一下时发出（携带账号名）。
        # 签到会最小化主窗口、定时签到还会缩到托盘，只靠日志用户容易错过验证窗口，
        # 前端收到后弹一条屏幕提示，把用户叫到窗口前。
        web_verify_needed = Signal(str)

    def emit_web_verify(self, name):
        if _HAS_QT:
            self.web_verify_needed.emit(str(name or ""))

    def emit_account_done(self, info):
        if _HAS_QT:
            self.account_done.emit(info)

    @staticmethod
    def _sign_state_of(name, r):
        """把单账号签到结果压成前端可直接用的状态：本次签上 / 本来就已签。

        signed：本次真的签到成功（米游币 retcode=0 或原神 luna 签到成功）
        already：没有新的签到动作，接口回的是「已经签到 / -5003」
        两者都为 False 时不弹提示，只留日志。
        """
        r = r or {}
        bbs = r.get("bbs") or {}
        _gs = r.get("genshin")
        gs_list = _gs if isinstance(_gs, list) else ([_gs] if isinstance(_gs, dict) else [])
        bbs_new = (bbs.get("retcode") == 0 and not bbs.get("already_signed")
                   and not bbs.get("skipped_by_mission"))
        bbs_already = bool(bbs.get("already_signed"))
        # 米游币任务已完成时接口跳过签到请求，语义等同「今日已打卡」
        bbs_skipped = bool(bbs.get("skipped_by_mission"))
        gs_new = any(bool(g.get("is_signed")) for g in gs_list if isinstance(g, dict))
        gs_already = any(bool(g.get("already_signed")) for g in gs_list if isinstance(g, dict))
        signed = bool(bbs_new or gs_new)
        # 分侧状态：米游币 / 原神各自是否算完成，供前端拼接「部分完成」提示
        bbs_ok = bool(r.get("bbs_ok")) or bbs_new or bbs_already or bbs_skipped
        gs_ok = bool(r.get("genshin_ok")) or gs_new or gs_already
        return {
            "name": name,
            "ok": bool(r.get("ok")),
            "signed": signed,
            "already": bool((bbs_already or gs_already) and not signed),
            "bbs_ok": bbs_ok,
            "bbs_signed": bool(bbs_new),
            "bbs_done": bool(bbs_already or bbs_skipped),
            # 米游币任务开关未开启（只做原神签到）：前端据此不提「米游币已打卡」
            "bbs_off": bool(bbs.get("skipped_by_switch")),
            "gs_ok": gs_ok,
            "gs_signed": bool(gs_new),
            "gs_done": bool(gs_already),
            "detail": r.get("detail") or "",
            "mission": r.get("mission"),
            # 国际服账号（region=hoyolab）没有米游币打卡：前端据此把「米游币」
            # 一栏显示成不适用，避免把 bbs_ok=True 误显示成「已打卡」。
            "region": str(r.get("region") or ""),
        }

    def __init__(self, names=None, sign_map=None, parent=None, tg_only=False):
        if _HAS_QT:
            super().__init__(parent)
        else:
            super().__init__()
        # tg_only=True：一键TG签到独立通道，完全不看本软件账号，签 TG 客户端自身登录的账号
        self.tg_only = bool(tg_only)
        self.names = set(n.strip() for n in (names or []) if n and n.strip())
        self.sign_map = dict(sign_map or {})
        self._pending_web = []  # HTTP 签到触发人机验证、待网页通道人工处理的账号
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

    def stop(self):
        self._stop_event.set()

    def _run_web_verify(self, acc: dict, timeout_s: float = 300.0,
                        cookies: dict = None) -> dict:
        """撞上风控后：弹极验滑块拿 challenge → 带 challenge 重发签到 → 复核。

        对齐 TG（createVerification → 内嵌极验 → verifyVerification →
        重放原请求）的完整链路，全程不开任何网页活动页；跨线程靠
        _WEB_VERIFY_BRIDGE 把窗口排队到主线程，等待期间响应停止请求。
        返回 {"ok": 是否已确认签到成功, "detail": 说明}。
        cookies 传入签到阶段刷新后的 Cookie（含 CookieToken）；不传则退回账号原值。
        """
        if _WEB_VERIFY_BRIDGE is None:
            self.emit_log("err", "[极验验证] 当前环境没有 Qt，弹不出极验滑块窗口")
            return {"ok": False, "detail": "当前环境无 Qt，无法弹出极验滑块窗口"}
        # UID 不一定在账号 dict 顶层：list_accounts() 只返回
        # {ltuid, name, file, cookies}，游戏 UID 存在 cookies['_game_uid'] 里。
        use_cookies = dict(cookies or acc.get("cookies") or {})
        uid = str(acc.get("_game_uid") or acc.get("uid")
                  or use_cookies.get("_game_uid") or use_cookies.get("uid") or "")
        name = acc.get("name") or acc.get("ltuid") or ""
        try:
            import mihoyo_checkin as _mc
        except Exception as e:
            self.emit_log("err", f"[极验验证] 导入签到模块失败：{e}")
            return {"ok": False, "detail": f"导入签到模块失败：{e}"}

        self.emit_web_verify(name)
        self.emit_log("info", f"[极验验证] {name} 米游币打卡触发风控，正在创建验证并弹出滑块"
                              f"（请 {timeout_s:.0f} 秒内完成）")
        solver = _make_geetest_solver(name, lambda lv, t: self.emit_log(lv, t),
                                      self._stop_event, timeout_s)
        try:
            challenge = _mc.get_geetest_challenge(
                use_cookies, solver,
                log_func=lambda t: self.emit_log("info", t)) or ""
        except Exception as e:
            self.emit_log("err", f"[极验验证] 获取 challenge 异常：{e}")
            return {"ok": False, "detail": f"极验验证异常：{e}"}
        if not challenge:
            return {"ok": False, "detail": "极验验证未通过（未取得 challenge）"}

        self.emit_log("info", f"[极验验证] {name} 已取得 challenge，带 challenge 重发签到")
        res = _replay_signin_with_challenge(
            use_cookies, uid, challenge, _DATA_DIR,
            log_func=lambda lv, t: self.emit_log(lv, t))
        # 结果日志由调用方统一输出，此处不重复打，避免同一账号出现两条结论
        return {"ok": bool(res.get("ok")), "detail": str(res.get("detail") or ""),
                "challenge": challenge,
                "bbs_ok": res.get("bbs_ok"), "gs_ok": res.get("gs_ok")}

    def _verify_one_now(self, acc: dict, r: dict, name: str = "") -> dict:
        """就地处理一个风控账号：弹窗 → 带 challenge 重放 → 回写结果后返回。

        设计成同步阻塞：签到主循环拿到返回才继续下一个账号，确保撞风控时
        任务真的停在这里等验证，而不是把后面的账号一口气跑完再回头补。
        """
        name = name or acc.get("name") or acc.get("ltuid") or ""
        if not isinstance(r, dict):
            r = {"name": name}
        try:
            res = self._run_web_verify(acc, cookies=r.get("_cookies"))
        except Exception as e:
            self.emit_log("err", f"[极验验证] {name} 验证异常：{e}")
            r["web_verify_ok"] = False
            r["web_verify"] = True
            return r
        _ok = bool(res.get("ok"))
        r["web_verify_ok"] = _ok
        # 验证通过后以重发结果为准：必须用重发得到的 bbs_ok / gs_ok 覆盖验证前的旧值，
        # 否则触发风控时留下的 bbs_ok=False 会把「验证通过 + 打卡成功」硬压成未完成，
        # 日志就会出现「验证成功了却报未成功」的自相矛盾。
        if res.get("bbs_ok") is not None:
            r["bbs_ok"] = bool(res.get("bbs_ok"))
        if res.get("gs_ok") is not None:
            r["genshin_ok"] = bool(res.get("gs_ok"))
        r["ok"] = bool(_ok and r.get("bbs_ok", True))
        r["detail"] = res.get("detail") or r.get("detail")
        r["need_verify"] = not _ok
        r["web_verify"] = True
        self.emit_log("ok" if _ok else "warn", f"[极验验证] {name} {r['detail']}")
        return r

    def _filter_accounts(self, accounts: list) -> list:
        if not self.names:
            return accounts
        return [a for a in accounts
                if a.get("name") in self.names
                or str(a.get("ltuid")) in self.names]

    @staticmethod
    def _normalize_sign(val, default="本软件签到"):
        if val in ("胡桃工具箱签到", "TeyvatGuide签到", "本软件签到"):
            return val
        if val in ("胡桃", "是", "胡桃签到"):
            return "胡桃工具箱签到"
        if val in ("TG", "TG签到", "teyvatguide"):
            return "TeyvatGuide签到"
        return default

    def _sign_of(self, name, ltuid):
        s = self.sign_map.get(name) or self.sign_map.get(str(ltuid))
        if not s:
            return ""
        return self._normalize_sign(s, "")

    def run(self):
        # 排队：签到链路可能操作胡桃窗口/TeyvatGuide，与其他任务串行执行
        self.emit_task_changed("排队中 · 账号签到")
        if not _acquire_run_lock("账号签到",
                                 lambda *a: self.emit_log(*a),
                                 lambda ok, msg: self.emit_done(ok, msg),
                                 stop_event=self._stop_event):
            return
        try:
            self._run_signin()
        finally:
            _release_run_lock()

    def _run_tg_only(self):
        """一键TG签到：独立通道，只签 TeyvatGuide 客户端当前登录的账号。

        与 list_accounts()、勾选账号、sign_map 全部无关：TG 里登录哪个账号就签哪个账号，
        这些账号未必出现在本软件里。TG 侧账号由 TG 自己决定，这里只负责触发一次签到。
        """
        self.emit_log("info",
                      "[TG] 独立签到：以 TeyvatGuide 当前登录的账号为准，不使用本软件账号")
        self.emit_progress(0, 1, "TeyvatGuide 签到中")
        # 任务前收起所有窗口，防遮挡 TG 窗口操作
        _minimize_all_windows()
        try:
            ok = _run_checkin(lambda msg: self.emit_log("info", msg),
                              self._stop_event)
        except Exception as e:
            self.emit_log("err", f"[TG] TeyvatGuide 签到异常：{e}")
            self.emit_done(False, str(e))
            return
        if self._stop_event.is_set():
            self.emit_log("warn", "[TG] 已手动停止")
            self.emit_progress(1, 1, "TG 签到已停止")
            self.emit_done(False, "TeyvatGuide 签到已手动停止")
            return
        self.emit_progress(1, 1, "TG 签到完成")
        self.emit_log("ok" if ok else "err",
                      "[TG] TeyvatGuide 签到完成" if ok else "[TG] TeyvatGuide 签到失败")
        self.emit_done(bool(ok),
                       "TeyvatGuide 签到完成" if ok else "TeyvatGuide 签到失败")

    def _run_signin(self):
        try:
            cfg = load_config()
            if self.tg_only:
                # 一键TG签到：跳过本软件账号收集，直接走 TG 客户端自身账号
                self._run_tg_only()
                return
            accs = self._filter_accounts(list_all_accounts())
            if not accs and self.names:
                # 签到页勾选的是米游社昵称/ltuid，而 list_accounts() 只含本软件已登录
                # 的米游社账号（名字可能是「米游社8910」这类自动名），两者对不上时
                # 之前会直接判「没有可用账号」并把胡桃签到整条链路吞掉。
                # 胡桃/TG 签到并不依赖本软件登录记录，这里按勾选名称继续执行。
                accs = [{"name": n, "ltuid": ""} for n in sorted(self.names) if n]
                self.emit_log(
                    "info",
                    "[签到] 勾选账号未匹配到本软件登录账号，按名称继续（胡桃/TeyvatGuide 签到可用）")
            if not accs:
                self.emit_log("warn", "[签到] 没有可用的账号，请先登录或检查账号配置")
                self.emit_done(False, "没有可用账号")
                return
            # 全局签到方式（账号级 sign_map 未命中时回退）
            method = str(cfg.get("checkin_method") or "teyvatguide")
            global_sign = "本软件签到"
            global_ht_accounts = []
            if method == "hutao":
                global_sign = "胡桃工具箱签到"
                global_ht_accounts = [str(x).strip()
                                      for x in (cfg.get("checkin_hutao_accounts") or [])
                                      if str(x).strip()]
            elif method == "teyvatguide":
                global_sign = "TeyvatGuide签到"
            # 胡桃工具箱按「米游社昵称」认账号，签到页勾选键却可能是 ltuid 或
            # 本软件账号显示名（如「米游社8910」），必须统一换成胡桃窗口里能匹配的名字，
            # 否则切号必然失败。两套映射：绑定表反查 ltuid→昵称、账号表 name→hutao_account。
            try:
                _ckcfg = load_ckacct_config() or {}
            except Exception:
                _ckcfg = {}
            _bind_lt2name = {}
            for _bn, _blt in (_ckcfg.get("binds") or {}).items():
                _bn, _blt = str(_bn).strip(), str(_blt).strip()
                if _bn and _blt:
                    _bind_lt2name[_blt] = _bn
            _name2ht = {}
            for _c in (cfg.get("accounts") or []):
                _cn = str(_c.get("name") or "").strip()
                _hn = str(_c.get("hutao_account") or "").strip()
                if _cn and _hn:
                    _name2ht[_cn] = _hn
            http_accs, hutao_names, tg_names = [], [], []
            for a in accs:
                name = a.get("name") or str(a.get("ltuid") or "")
                _hname = (_name2ht.get(name)
                          or _bind_lt2name.get(str(a.get("ltuid") or ""))
                          or _bind_lt2name.get(name)
                          or name)
                sign = self._sign_of(name, a.get("ltuid") or "")
                # 国际服（HoYoLAB）账号只能走本软件 HTTP 通道（sol 活动签到）：
                # 胡桃工具箱/TeyvatGuide 的外部窗口只认国服账号，送过去必然签失败，
                # 因此不看行级/全局签到方式，一律强制「本软件签到」。
                _ck = a.get("cookies") if isinstance(a.get("cookies"), dict) else {}
                if str(a.get("region") or (_ck or {}).get("_region")
                       or "").strip().lower() == "hoyolab":
                    sign = "本软件签到"
                if not sign:
                    sign = global_sign
                    if sign == "胡桃工具箱签到" and global_ht_accounts \
                            and name not in global_ht_accounts \
                            and _hname not in global_ht_accounts:
                        # 全局胡桃签到仅覆盖 checkin_hutao_accounts 列表
                        self.emit_log(
                            "warn",
                            f"[胡桃签到] 账号「{name}」不在胡桃签到账号列表内，已跳过")
                        continue
                if sign == "胡桃工具箱签到":
                    if _hname not in hutao_names:
                        hutao_names.append(_hname)
                elif sign == "TeyvatGuide签到":
                    tg_names.append(name)
                else:
                    http_accs.append(a)
            # 任务前收起所有窗口，防遮挡签到窗口操作。
            # 仅胡桃 / TG 签到要切外部软件窗口才需要；纯「本软件签到」走 HTTP
            # 直连、不碰任何外部窗口，收起窗口只会让用户看不到签到过程，故跳过。
            if hutao_names or tg_names:
                _minimize_all_windows()
            total = len(accs)
            self.emit_progress(0, total, "开始签到")
            self.emit_task_changed(f"签到 · {total}账号")
            results = []
            # 1) 本软件 HTTP 签到
            if http_accs:
                from mihoyo_checkin import checkin_account, make_http_risk_solver, display_name_of
                _settings = cfg.get("settings") or {}
                _cap_url = str(_settings.get("checkin_captcha_url") or "").strip()
                _risk_solver = None
                if _cap_url:
                    _risk_solver = make_http_risk_solver(
                        _cap_url,
                        token=str(_settings.get("checkin_captcha_token") or ""),
                        log_func=lambda txt: self.emit_log("info", txt))
                    self.emit_log("info", "[极验验证] 已启用打码接口处理人机验证")
                else:
                    self.emit_log("info",
                                  "[极验验证] 未配置打码接口：撞上风控时不会自动解，"
                                  "本软件会立刻弹出验证窗口（拖滑块或按图片点选），"
                                  "验证完该账号才继续下一个")
                self.emit_log("info",
                              f"[网页签到] 开始签到 {len(http_accs)} 个账号（HTTP 直连）")
                for acc in http_accs:
                    self._wait_allow()
                    if self._stop_event.is_set():
                        self.emit_log("warn", "[网页签到] 已手动停止")
                        break
                    name = (display_name_of(dict(acc.get("cookies") or {}))
                        or acc.get("name") or acc.get("ltuid") or "")
                    try:
                        r = checkin_account(dict(acc.get("cookies") or {}), _DATA_DIR,
                                            log_func=lambda txt: self.emit_log("info", txt),
                                            stop_event=self._stop_event,
                                            risk_solver=_risk_solver)
                    except Exception as e:
                        r = {"name": name, "ok": False, "detail": str(e)}
                        self.emit_log("err", f"[网页签到] {name} 签到异常：{e}")
                    results.append(r)
                    if r and r.get("need_verify") and not r.get("is_signed"):
                        # 撞风控立刻弹窗并把任务卡住：不攒到全部跑完再统一弹，
                        # 否则用户不知道是哪个号要验证，后面的账号也会白白撞一遍风控。
                        self.emit_log("warn",
                                      f"[极验验证] {name} 触发风控，立即弹出验证窗口；"
                                      f"该账号验证完成（或取消）后才继续后面的账号")
                        r = self._verify_one_now(acc, r, name)
                        results[-1] = r
                    ok = bool(r and r.get("ok"))
                    self.emit_log("ok" if ok else "warn",
                                  f"[网页签到] {name} 签到完成：{(r or {}).get('detail') or '完成'}")
                    # 先落日志再推结果：前端弹 message 的时机与日志行一致。
                    # 任一子项（米游币 / 原神）完成就推：此前用整账号 ok 过滤，
                    # 会出现「米游币已打卡但原神 Cookie 失效」整条判失败而毫无提示。
                    # 两侧都失败才不推，避免多账号时刷屏。
                    _state = self._sign_state_of(name, r)
                    if _state.get("ok") or _state.get("bbs_ok") or _state.get("gs_ok"):
                        self.emit_account_done(_state)
                    self.emit_progress(len(results), total, f"{name} 完成 ({len(results)}/{total})")
                # 1.5) 风控已在上面循环内就地处理（撞上即弹窗并卡住后续账号）。
                # 不再攒批到最后统一弹：攒批时用户先看到一串「未完成」，也不知道
                # 到底哪个号要验证，后面的账号还会白白重复撞一遍风控。
                if self._pending_web:
                    self.emit_log("warn",
                                  f"[极验验证] 仍有 {len(self._pending_web)} 个账号待人工验证")
            # 2) 胡桃工具箱签到
            if hutao_names:
                # 设置页开启「胡桃启动即自动签到」时：只打开一次胡桃让它自己签完，
                # 不再逐账号走 UIA 点击签到；开关关闭时完全走原 UIA 方式
                if self._hutao_autosign_cover(lambda m: self.emit_log("info", m), cfg):
                    self.emit_log("info",
                                  f"[胡桃签到] 已交由胡桃工具箱启动时自动签到"
                                  f"（覆盖 {len(hutao_names)} 个账号），跳过 UIA 逐个签到")
                    ht_ok = True
                else:
                    self.emit_log("info",
                                  f"[胡桃签到] 开始签到 {len(hutao_names)} 个账号（胡桃工具箱）")
                    ht_ok = _run_hutao_checkin(
                        lambda msg: self.emit_log("info", msg),
                        self._stop_event,
                        list(hutao_names),
                        threading.Event(),
                    )
                    # 签到完成后最小化胡桃窗口
                    ht_hwnd = minimize_hutao_windows(lambda msg: self.emit_log("info", msg))
                    self.emit_log("info", "[胡桃签到] 已完成并最小化胡桃窗口"
                                  if ht_hwnd else "[胡桃签到] 完成（未找到胡桃窗口，跳过最小化）")
                results.extend([{"ok": ht_ok}] * len(hutao_names))
                self.emit_progress(len(results), total,
                                   f"胡桃签到完成（{len(hutao_names)} 账号）")
            # 3) TeyvatGuide CDP 签到
            if tg_names:
                self.emit_log("info",
                              f"[网页签到] 开始签到 {len(tg_names)} 个账号（TeyvatGuide）")
                tg_ok = _run_checkin(lambda msg: self.emit_log("info", msg), self._stop_event)
                results.extend([{"ok": tg_ok}] * len(tg_names))
                self.emit_progress(len(results), total,
                                   f"TG 签到完成（{len(tg_names)} 账号）")
            ok_cnt = sum(1 for r in results if r and r.get("ok"))
            # 未完成项清单：打卡/改签名这类任务级缺口必须进汇总，
            # 否则一个账号都没签满也会输出「全部完成 / 成功 1/1」
            _pending = []
            for _r in results:
                if _r and not _r.get("ok"):
                    _txt = str(_r.get("detail") or "").strip()
                    if _txt:
                        _pending.append(_txt.split("（")[0].strip())
            _tail = f"（未完成：{'；'.join(_pending[:3])}）" if _pending else ""
            self.emit_progress(total, total, f"完成 {ok_cnt}/{len(accs)}")
            # ok 仍传 True：任务流程本身跑完了（「完成后行为」如自动关机依赖该语义），
            # 每个账号是否签满改由文案如实汇报
            self.emit_done(True, f"签到完成：成功 {ok_cnt}/{len(accs)}{_tail}")
        except Exception as e:
            self.emit_log("err", f"[签到] 签到任务异常：{e}")
            self.emit_done(False, str(e))



    def pause(self):
        """暂停：阻塞 run 循环中每次账号签到前（对齐 5.6 pause_event.clear 语义）。"""
        self._pause_event.clear()
        self.emit_task_paused(True)

    def resume(self):
        """恢复：解除暂停阻塞。"""
        self._pause_event.set()
        self.emit_task_paused(False)

    def _wait_allow(self):
        """暂停点：暂停时在此等待，直到 resume 或 stop。"""
        while not self._pause_event.is_set():
            if self._stop_event.is_set():
                return
            self._pause_event.wait(0.2)

class NotesWorker(BaseWorker):
    """便签轮询 Worker（后台常驻，按 config.notes.poll_minutes 间隔轮询）。

    每轮 fetch_all 拉取全部账号便签 → classify_note 判定四状态，
    树脂低于阈值时按 resin_action 触发：prompt 仅提示；
    start_bettergi 自动启动 BetterGI 执行该账号一条龙（_start_bettergi_for）。
    信号：log / progress / finished / resin_updated。
    """

    if _HAS_QT:
        resin_updated = Signal(dict)
        note_updated = Signal(list)
        # 需要人工过极验时抛出（[{ltuid, name}]），由界面弹验证窗口
        verify_needed = Signal(list)

    def __init__(self, parent=None):
        if _HAS_QT:
            super().__init__(parent)
        else:
            super().__init__()
        self._stop_event = threading.Event()
        self._resin_fired = set()
        self.last_snapshot = []
        self._verify_prompt_at = {}

    def stop(self):
        self._stop_event.set()

    def set_challenge(self, ltuid, challenge):
        """人机验证通过后写回凭证，下一轮 dailyNote 就会带上。"""
        try:
            from mihoyo_notes import save_daily_note_challenge
            save_daily_note_challenge(_DATA_DIR, ltuid, challenge)
            self._verify_prompt_at.pop(ltuid, None)
            return True
        except Exception as e:                              # noqa: BLE001
            self.emit_log("err", f"[便签] 保存验证凭证失败：{e}")
            return False

    def run(self):
        try:
            from mihoyo_notes import NotesPoller, classify_note
            cfg = load_config()
            notes = cfg.get("notes") or {}
            poll_minutes = int(notes.get("poll_minutes") or 5)
            poll_sec = max(60, poll_minutes * 60)
            self.emit_log("info",
                          f"[便签] 便签轮询已启动，每 {poll_minutes} 分钟检测一次")
            fail_streak = 0
            while not self._stop_event.is_set():
                # 单轮异常（网络抖动、接口字段变化、解析报错）只跳过本轮，
                # 不再让整个轮询线程退出——否则界面看着还在跑，便签却永远不刷新了。
                try:
                    self._poll_once(classify_note, NotesPoller, cfg)
                    if fail_streak:
                        self.emit_log("info", "[便签] 便签检测已恢复正常")
                    fail_streak = 0
                except Exception as e:
                    fail_streak += 1
                    backoff = min(fail_streak, 5) * 60
                    self.emit_log("warn",
                                  f"[便签] 本轮检测出错（连续 {fail_streak} 次）：{e}；"
                                  f"{backoff // 60} 分钟后重试，轮询继续")
                    if self._stop_event.wait(backoff):
                        break
                if self._stop_event.wait(poll_sec):
                    break
            self.emit_log("info", "[便签] 便签轮询已停止")
        except Exception as e:
            self.emit_log("err", f"[便签] 便签轮询异常：{e}")
        finally:
            self.emit_done(True, "便签轮询退出")

    def _poll_once(self, classify_note, NotesPoller, cfg):
        notes = cfg.get("notes") or {}
        threshold = int(notes.get("resin_threshold") or 20)
        action = notes.get("resin_action") or "prompt"
        poller = NotesPoller(_DATA_DIR)
        results = poller.fetch_all()
        # 1034：dailyNote 被拦住，需要人工过极验才能拿到派遣/质变仪时间。
        # 同一账号 30 分钟内只提示一次，避免每轮都弹。
        pend = getattr(poller, "pending_verify", None) or {}
        if pend:
            now = time.time()
            todo = []
            for r in results:
                lt = r.get("ltuid")
                if lt in pend and now - self._verify_prompt_at.get(lt, 0) > 1800:
                    self._verify_prompt_at[lt] = now
                    todo.append({"ltuid": lt, "name": r.get("name") or str(lt)})
            if todo and getattr(self, "verify_needed", None) is not None:
                self.emit_log("warn",
                              "[便签] 米游社要求人机验证，验证后即可显示派遣与质变仪时间")
                self.verify_needed.emit(todo)
        resin_map = {}
        self.emit_progress(0, len(results), "便签检测")
        done = 0
        for r in results:
            if self._stop_event.is_set():
                break
            name = r.get("name") or r.get("ltuid") or "?"
            if not r.get("ok") or not r.get("note"):
                self.emit_log("warn", f"[便签] {name} 拉取失败：{r.get('error') or '空数据'}")
                done += 1
                continue
            cls = classify_note(r["note"])
            segs = [cls['daily_desc'], cls['expedition_desc'], cls['home_coin_desc'],
                    cls['transformer_desc'], cls['resin_desc']]
            for _k in ("week_active_desc", "resin_discount_desc"):
                if cls.get(_k):
                    segs.append(cls[_k])
            self.emit_log("info", f"[便签] {name}：" + "；".join(segs))
            if cls.get("resin") is not None:
                resin_map[name] = int(cls["resin"])
            if cls.get("daily_done"):
                self.emit_log("ok", f"[便签] {name} 每日委托全部完成（已领奖励）")
            if cls.get("expedition_done"):
                self.emit_log("ok", f"[便签] {name} 派遣已全部完成")
            if cls.get("home_coin_full"):
                self.emit_log("warn", f"[便签] {name} 洞天宝钱已满，请及时收取")
            if cls.get("transformer_ready"):
                self.emit_log("warn", f"[便签] {name} 参质变仪已可用")
            if cls.get("week_active_done"):
                self.emit_log("ok", f"[便签] {name} 励行修远本周任务已全部完成")
            if cls.get("resin") is not None and cls.get("max_resin"):
                resin = int(cls["resin"])
                mx = int(cls["max_resin"])
                if resin >= mx:
                    self.emit_log("warn", f"[便签] {name} 体力已满")
                    self._resin_fired.discard(r.get("ltuid"))
                elif threshold and resin < threshold:
                    if r.get("ltuid") not in self._resin_fired:
                        self._resin_fired.add(r.get("ltuid"))
                        if action == "start_bettergi":
                            self.emit_log(
                                "ok",
                                f"[便签] {name} 体力 {resin}/{mx} < 阈值 {threshold}，"
                                f"自动启动 BetterGI 执行该账号一条龙")
                            self._start_bettergi_for(cfg, name, r.get("ltuid"))
                        else:
                            self.emit_log(
                                "warn",
                                f"[便签] {name} 体力 {resin}/{mx} < 阈值 {threshold}，"
                                f"请及时补充体力")
            done += 1
        if resin_map and _HAS_QT and getattr(self, "resin_updated", None) is not None:
            self.resin_updated.emit(resin_map)
        self._publish_snapshot(results, classify_note)
        self.emit_progress(done, len(results), "本轮结束")

    def _publish_snapshot(self, results, classify_note):
        """把本轮全部账号的便签结果打包成快照发给界面（便签页使用）。

        只在内存里传递，不落盘；失败账号也带上，页面才能显示错误态。
        倒计时由页面按 ts 自行推算，不额外请求接口。
        """
        snap = []
        ts = time.time()
        for r in results:
            item = {"ltuid": r.get("ltuid"),
                    "name": r.get("name") or r.get("ltuid") or "?",
                    "ok": bool(r.get("ok") and r.get("note")),
                    "ts": ts}
            if item["ok"]:
                try:
                    item["note"] = r["note"]
                    item["cls"] = classify_note(r["note"])
                except Exception as e:
                    item["ok"] = False
                    item["error"] = "数据解析失败：{}".format(e)
            else:
                item["error"] = r.get("error") or "空数据"
            snap.append(item)
        self.last_snapshot = snap
        if _HAS_QT and getattr(self, "note_updated", None) is not None:
            self.note_updated.emit(snap)

    def _start_bettergi_for(self, cfg, name, ltuid):
        """树脂达阈值时按该账号一条龙配置自动启动 BetterGI。"""
        gi_exe = (cfg.get("bettergi") or {}).get("exe") or ""
        if not gi_exe or not os.path.isfile(gi_exe):
            self.emit_log("err", "[便签] 没有配置可用的 BetterGI 程序，无法自动启动")
            return
        cfg_name = ""
        for acc in (cfg.get("accounts") or []):
            if acc.get("name") == name or str(acc.get("ltuid")) == str(ltuid):
                # 一条龙配置名字段是 bettergi_group（界面「一条龙」列同源）；
                # 旧写法读 "bettergi" 键在 accounts 里根本不存在，导致树脂达阈值
                # 自动启动永远拿不到配置名，只会普通启动、不跑一条龙。
                cfg_name = (str(acc.get("bettergi_group") or "").strip()
                            or str(acc.get("config_name") or "").strip())
                break
        if cfg_name in ("", "（未配置）", "None"):
            cfg_name = ""
        ok = start_bettergi_onedragon(gi_exe, cfg_name)
        self.emit_log("ok" if ok else "err",
                      f"[便签] BetterGI 启动{'成功' if ok else '失败'}"
                      + (f"（一条龙配置：{cfg_name}）" if cfg_name else "（普通启动）"))


class ScanWorker(BaseWorker):
    """扫码登录线程：生成二维码 → 轮询扫码状态。

    信号：
        qr_ready(png_bytes: bytes)      —— 二维码 PNG 数据（UI setPixmap 用）
        qr_state(txt: str)              —— 状态文案（已扫码/已确认/已过期等）
        login_ok(info: dict)            —— 登录成功（含 cookies 等信息）
        error(txt: str)                 —— 失败
    """
    if _HAS_QT:
        qr_ready = Signal(bytes)
        qr_state = Signal(str)
        login_ok = Signal(dict)
        error = Signal(str)

    def __init__(self, parent=None):
        if _HAS_QT:
            super().__init__(parent)
        else:
            super().__init__()
        self._stop_event = threading.Event()
        self._device_id = ""

    def stop(self):
        self._stop_event.set()

    def refresh(self):
        """请求刷新二维码（由 UI 在 expired/cancel 时调用）。"""
        self._need_refresh = True
        self._stop_event.set()

    def run(self):
        try:
            import qrcode
            from io import BytesIO
            from mihoyo_login import create_qrcode, query_qr_status
            import uuid, time
            while not self._stop_event.is_set():
                self._stop_event.clear()
                self._need_refresh = False
                self.emit_qr_state("正在生成二维码...")
                try:
                    # 【设备身份固化】早期这里每次 str(uuid.uuid4()).upper()，
                    # 等于每点一次扫码就换一台"新设备"，服务端必然弹出新设备验证。
                    # 现统一使用 <data_dir>/device.json 里持久化的同一台设备。
                    import mihoyo_device as mdev
                    device = mdev.device_id()
                    self._device_id = device
                    url, ticket = create_qrcode(device, mdev.device_fp())
                    img = qrcode.make(url, box_size=4).convert("RGB")
                    buf = BytesIO()
                    img.save(buf, format="PNG")
                    data = buf.getvalue()
                except Exception as e:
                    self.emit_error(f"生成二维码失败：{e}")
                    return
                self.emit_qr_ready(data)
                self.emit_qr_state("请用米游社 App 扫码")
                last_state = ""
                while not self._stop_event.is_set():
                    time.sleep(2)
                    if self._stop_event.is_set() or self._need_refresh:
                        break
                    try:
                        retcode, status, cookies = query_qr_status(device, ticket)
                    except Exception:
                        continue
                    if retcode == 0 and status == "confirmed":
                        err = cookies.get("__error__") if isinstance(cookies, dict) else ""
                        if err:
                            self.emit_error(err)
                            self._stop_event.set()
                            return
                        if not cookies:
                            self.emit_qr_state("扫码确认但未提取到 Cookie，请刷新重试")
                            continue
                        self.emit_qr_state("登录成功，正在保存账号...")
                        time.sleep(0.3)
                        self.emit_login_ok({"cookies": cookies})
                        self._stop_event.set()
                        return
                    elif retcode == 0 and status == "scanned":
                        if last_state != "scanned":
                            self.emit_qr_state("已扫码，请在手机上点击确认")
                            last_state = "scanned"
                    elif retcode == -3501:
                        if last_state != "expired":
                            self.emit_qr_state("二维码已过期，自动刷新...")
                            last_state = "expired"
                        time.sleep(0.5)
                        self._need_refresh = True
                        break
                    elif retcode == -3505:
                        if last_state != "cancel":
                            self.emit_qr_state("已取消，请刷新二维码")
                            last_state = "cancel"
                    elif isinstance(cookies, dict) and cookies.get("__error__"):
                        # 服务端对扫码通道下发人机验证/安全验证要求时，直接告诉用户切短信登录，
                        # 不要继续轮询到二维码过期让人误以为只是网络问题。
                        self.emit_error(cookies["__error__"])
                        self._stop_event.set()
                        return
        except Exception as e:
            self.emit_error(f"扫码登录异常：{e}")

    def emit_qr_ready(self, data):
        if _HAS_QT:
            self.qr_ready.emit(data)

    def emit_qr_state(self, txt):
        if _HAS_QT:
            self.qr_state.emit(txt)

    def emit_login_ok(self, info):
        if _HAS_QT:
            self.login_ok.emit(info)

    def emit_error(self, txt):
        if _HAS_QT:
            self.error.emit(txt)

# ================================================================
# 调度器任务 / 定时调用 真实执行层
# 语义：只执行 BetterGI 配置组（--startGroups），不跑一条龙
# （移植自老版 v1.1.1 的 discover_scheduler_groups / modify_bettergi_config /
#   start_bettergi_with_args / monitor_config_group 执行链路）
# ================================================================

import time
import glob

CALL_CONFIG_PATH = os.path.join(_DATA_DIR, "call_config.json")
SCHEDTASK_CONFIG_PATH = os.path.join(_DATA_DIR, "schedtask_config.json")

# 执行清理目标：与老版 GLOBAL_CLEANUP_TARGETS 一致
GLOBAL_CLEANUP_TARGETS = [
    "BetterGI.exe",
    "GenshinImpact.exe",
    "YuanShen.exe",
    "Snap.Hutao.Remastered.FullTrust.exe",
]

try:
    import psutil
    _HAS_PSUTIL = True
except Exception:
    _HAS_PSUTIL = False


def load_call_config() -> dict:
    """读取定时调用配置（不存在时返回空壳）。"""
    try:
        if os.path.isfile(CALL_CONFIG_PATH):
            with open(CALL_CONFIG_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("calls"), list):
                return d
    except Exception:
        pass
    return {"calls": []}


def save_call_config(cfg: dict) -> None:
    """保存定时调用配置到 call_config.json。

    写入前与磁盘现有内容合并：调用方只传部分键（如仅 {"calls": [...]}）时，
    不会抹掉 acct_order / acct_tick / acct_manual / draft 等其它扩展键。
    """
    try:
        data = {}
        if os.path.isfile(CALL_CONFIG_PATH):
            try:
                with open(CALL_CONFIG_PATH, "r", encoding="utf-8") as f:
                    old = json.load(f)
                if isinstance(old, dict):
                    data.update(old)
            except Exception:
                pass
        data.update(dict(cfg or {}))
        data["calls"] = [c for c in (data.get("calls") or []) if isinstance(c, dict)]
        _save_json_safe(CALL_CONFIG_PATH, data)
    except Exception:
        pass


def _get_bettergi_user_dir() -> str:
    """[兼容保留] 旧名入口，转发到统一解析 _bettergi_user_dir()。

    原实现只对 bettergi.config 做一次 dirname：填「<User>\\config.json」文件时
    碰巧得到 <User>，但按「<User> 目录」口径/旧版「<安装目录>\\config」填写时
    会推成安装目录，返回空串，调用方静默失效。统一解析兼容三种口径。
    """
    try:
        return _bettergi_user_dir()
    except Exception:
        return ""


def _get_bettergi_log_dir() -> str:
    """从 config.json 的 bettergi.exe 推导 BetterGI 日志目录（exe 同目录/log）。"""
    try:
        cfg = load_config()
        gi_exe = (cfg.get("bettergi") or {}).get("exe", "")
        if not gi_exe or not os.path.isfile(gi_exe):
            return ""
        log_dir = os.path.join(os.path.dirname(gi_exe), "log")
        return log_dir if os.path.isdir(log_dir) else ""
    except Exception:
        return ""


def _send_esc_to_genshin():
    """发送 ESC 到原神窗口（可选：无 pyautogui 时跳过）。"""
    try:
        import pyautogui
        pyautogui.press("esc")
    except Exception:
        pass


def load_schedtask_config():
    """读取调度器任务页本地化配置（账号级调度组映射）。"""
    try:
        with open(SCHEDTASK_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_schedtask_config(cfg):
    """落盘调度器任务页本地化配置。"""
    try:
        os.makedirs(os.path.dirname(SCHEDTASK_CONFIG_PATH), exist_ok=True)
        _save_json_safe(SCHEDTASK_CONFIG_PATH, cfg)
    except Exception:
        pass


# ==================== 账号签到页本地化配置文件 ====================
CKACCT_CONFIG_PATH = os.path.join(_DATA_DIR, "ckacct_config.json")


def load_ckacct_config():
    """读取账号签到页本地化配置（账号级签到方式映射）。"""
    try:
        with open(CKACCT_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_ckacct_config(cfg):
    """落盘账号签到页本地化配置。"""
    try:
        os.makedirs(os.path.dirname(CKACCT_CONFIG_PATH), exist_ok=True)
        _save_json_safe(CKACCT_CONFIG_PATH, cfg)
    except Exception:
        pass


# ==================== 一条龙执行链（移植自老版 v1.1.1） ====================


class OnedragonTaskWorker(BaseWorker):
    """自动化任务页 真实执行 Worker：BetterGI 一条龙 + 账号调度器组。

    输入 tasks: [{name: 显示名, config_name: 账号对应的一条龙配置名,
                  groups: [调度器切换组名...], uid: 账号UID,
                  close_game: 是否关游戏, close_bettergi: 是否关 BetterGI}]
    执行体：cleanup_all -> 每账号按老版 _run_direct_smart 全分支执行 ->
            无 UID 配置直接 -startOneDragon 一条龙；
            有 UID 先 BetterGI start 自动登录 -> 等待进入游戏 -> 轮询核验 UID：
              UID 匹配             -> 重启 -startOneDragon 一条龙
              UID 不匹配 + 有调度组 -> --startGroups 切换账号 -> -startOneDragon 一条龙
              UID 不匹配 + 无调度组 -> 读 OneDragon 配置检测「切换」任务，
                                      有则切换后重启主任务一条龙，无则跳过该账号
            -> 收尾（按账号 close 项）-> 下一账号。
    """
    GLOBAL_CLEANUP = ("BetterGI.exe", "YuanShen.exe")

    def __init__(self, tasks, timeout_sec=None, parent=None, cfg=None):
        if _HAS_QT:
            super().__init__(parent)
        else:
            super().__init__()
        self.tasks = [dict(t) for t in (tasks or [])]
        # 监控超时（秒，语义 = 单个账号执行一条龙任务的最长等待时间）：
        # 显式传入优先 -> 设置页 monitor.max_wait_seconds -> 7200。
        # 必须读配置：否则本 Worker 死用 7200，设置页「等待超时秒数」对它不生效
        # （与 SchedGroupWorker 已读配置的口径对齐）。
        if timeout_sec:
            self.timeout_sec = int(timeout_sec)
        else:
            _timeout_cfg = cfg if cfg is not None else load_config()
            self.timeout_sec = int(
                (_timeout_cfg.get("monitor") or {}).get("max_wait_seconds") or 7200)
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

    def stop(self):
        self._stop_event.set()

    def pause(self):
        self._pause_event.clear()
        self.emit_task_paused(True)

    def resume(self):
        self._pause_event.set()
        self.emit_task_paused(False)

    def _wait_pausable(self, secs):
        end = time.time() + secs
        while time.time() < end:
            if self._stop_event.is_set():
                return False
            if not self._pause_event.wait(0.2):
                while not self._pause_event.wait(0.2):
                    if self._stop_event.is_set():
                        return False
            time.sleep(0.1)
        return not self._stop_event.is_set()

    def run(self):
        _run_t0 = time.time()   # 本轮（多账号）总耗时起点
        # 防串号：与其他会操作胡桃/游戏的主流程串行——已有任务在执行则排队等待，
        # 前一个任务结束后自动接续；排队期间按停止可取消排队
        self.emit_task_changed("排队中 · 自动化任务")
        if not _acquire_run_lock("自动化任务",
                                 lambda *a: self.emit_log(*a),
                                 lambda ok, msg: self.emit_done(ok, msg),
                                 stop_event=self._stop_event):
            return
        try:
            cfg = load_config()
            gi_exe = (cfg.get("bettergi") or {}).get("exe", "")
            gi_config = (cfg.get("bettergi") or {}).get("config", "")
            genshin_proc = (cfg.get("genshin") or {}).get("process_name") or "YuanShen.exe"
            log_date_str = datetime.now().strftime("%Y%m%d")
            self.emit_log("info", f"[配置] BetterGI 程序路径：{gi_exe}")
            self.emit_log("info", f"[配置] BetterGI 配置文件：{gi_config}")
            self.emit_log("info", f"[配置] 原神进程名：{genshin_proc}，日志日期：{log_date_str}")

            if not os.path.isfile(gi_exe):
                self.emit_log("err", "[自动化] BetterGI 程序路径未配置或不存在，请在设置页选择")
                self.emit_done(False, "BetterGI 程序未配置")
                return
            if not (os.path.isfile(gi_config) or bettergi_config_path(cfg)):
                self.emit_log("err", "[自动化] BetterGI 配置文件未配置或不存在，请在设置页选择"
                                     "（填 User\\config.json 文件，或填 User 目录均可）")
                self.emit_done(False, "BetterGI 配置未配置")
                return

            tasks = [t for t in self.tasks if t.get("config_name")]
            if not tasks:
                self.emit_log("warn", "[自动化] 没有勾选任何配置了一条龙的账号，无任务可执行")
                self.emit_done(False, "无有效任务")
                return
            # 任务前收起所有窗口，防遮挡打开目标窗口后的自动化操作
            _minimize_all_windows()

            # —— 任务间衔接：扫描胡桃/TG 任务数量，决定是否保持工具进程运行 ——
            settings = cfg.get("settings") or {}
            hutao_count = sum(1 for t in tasks if str(t.get("mode") or "direct") == "hutao")
            tgcdp_count = sum(1 for t in tasks if str(t.get("mode") or "direct") == "tg_cdp")
            keep_hutao_alive = hutao_count >= 2
            keep_tg_alive = tgcdp_count >= 2
            if keep_hutao_alive:
                self.emit_log("info", f"[优化] 检测到 {hutao_count} 个胡桃任务，任务间不关闭胡桃工具箱")
            if keep_tg_alive:
                self.emit_log("info", f"[优化] 检测到 {tgcdp_count} 个 TeyvatGuide 浏览器调试任务，任务之间不关闭 TeyvatGuide")
            prev_type = None

            self.emit_log("info", f"[自动化] 开始执行 {len(tasks)} 个账号的一条龙（+ 调度器切换组）")
            if not cleanup_all(self.emit_log_fn("info"), self._stop_event):
                self.emit_done(False, "进程清理失败")
                return
            # 反多开防御：全局清理后等待互斥体释放，避免官方判定已有实例
            if not wait_for_mutex_release(5, self.emit_log_fn("info"), self._stop_event):
                self.emit_done(False, "用户停止")
                return

            # 全局胡桃自动签到（设置页「胡桃启动即自动签到」）：所有任务开始前只打开
            # 一次胡桃工具箱，由它自己把账号签完，后续账号不再逐个走 UIA 签到；
            # 开关关闭时本调用直接返回 False，完全不影响原有逐账号 UIA 签到方式
            self._hutao_autosign_cover(self.emit_log_fn("info"),
                                       cfg if isinstance(cfg, dict) else None)

            # 进度条口径 = 账号数：done_steps 只在每个账号真正结束时 +1，
            # 分母不能再按「1 + 调度组数」累加，否则勾选 3 个账号会显示成 5，
            # 且进度条永远走不满（组切换只做日志提示，不占进度）
            total_steps = len(tasks)
            done_steps = 0
            ok_cnt = 0
            fail_cnt = 0
            _done_ok = []     # 已完成账号名（确认成功）
            _done_fail = []   # 未能确认完成的账号名
            _t_run = time.time()
            stopped = False
            note_snap = None
            self.emit_progress(0, total_steps, "开始执行")
            self.flow_reports = {}   # 账号名 -> 该账号执行明细（通知用）

            for idx, t in enumerate(tasks, start=1):
                if self._stop_event.is_set():
                    stopped = True
                    # 停止出口统一成单行概览（不再分条重复告警）
                    self.emit_log("warn", _fmt_stop_summary(
                        "[自动化]", "账号", idx, len(tasks), _done_ok, _done_fail,
                        [str(_x.get("name") or _x.get("config_name") or f"账号{j}")
                         for j, _x in enumerate(tasks[idx - 1:], start=idx)],
                        f"已耗时 {_fmt_dur(time.time() - _t_run)}"))
                    break
                name = t.get("name") or t.get("config_name") or ""
                _acc_t0 = time.time()   # 该账号一条龙总耗时起点（含签到/切号/登录/一条龙）
                config_name = t["config_name"]
                groups = [g for g in (t.get("groups") or []) if g and g != "未配置"]
                self.emit_log("info", f"{'=' * 40}")
                self.emit_log("info", f"[{idx}/{len(tasks)}] {name} | 一条龙配置：{config_name}")
                self.emit_task_changed(f"一条龙 · {name}")
                self.emit_log("info", f"{'=' * 40}")

                # 通知明细：账号开始前取日志字节基线，结束时解析出一条龙逐项与调度组结果
                _rep = None
                try:
                    _rep = FlowLogReport(_bettergi_log_dir(cfg), log_date_str,
                                         od_cfg=config_name, cfg=cfg, groups=groups,
                                         account=name)
                    # 执行任务期间就盯 BetterGI 日志：跑任务时出异常同样即时推送，
                    # 不再只在桌面分身监视模式里才报 bg.fail
                    _rep.start_watch(self._stop_event)
                except Exception:
                    _rep = None

                # 0) 任务前胡桃签到（账号编辑面板勾选「执行前进行胡桃签到」）
                hutao_ready = False       # 签到衔接标记：胡桃已停在主页、目标账号已确认
                hutao_confirmed_info = {}  # 签到链路回传的已确认账号/窗口，供启动直接衔接
                # 0-pre) 任务前本软件签到（账号编辑面板勾选「执行前本软件签到」）
                # 账号级 app_sign → 任务字段 app_checkin；HTTP 直连签到，
                # 失败/未匹配只记 warn，绝不阻断后续一条龙任务
                if t.get("app_checkin"):
                    _app_ok, _app_detail = False, ""
                    try:
                        self.emit_log("info", f"=== 本软件签到：{name} ===")
                        _app_ok, _app_detail = _run_app_checkin_signin(
                            name, str(t.get("hutao_account") or "").strip(),
                            log_func=self.emit_log_fn("info"),
                            stop_event=self._stop_event,
                            bind_ltuid=str(t.get("app_sign_bind") or ""))
                    except Exception as _app_err:
                        _app_ok, _app_detail = False, f"签到异常：{_app_err}"
                    self.emit_log("info" if _app_ok else "warn",
                                  f"[本软件签到] {name} 签到{'完成' if _app_ok else '未完成'}：{_app_detail}")
                    if _rep is not None:
                        _rep.add_checkin("本软件签到", _app_ok, _app_detail)
                # 胡桃签到与本软件签到互斥：本软件签到已执行时不再重复走胡桃签到
                if t.get("hutao_checkin") and not t.get("app_checkin"):
                    hutao_name = str(t.get("hutao_account") or "").strip()
                    if hutao_name:
                        if self._hutao_autosign_cover(self.emit_log_fn("info"),
                                                     cfg if isinstance(cfg, dict) else None):
                            # 设置页开启「胡桃启动即自动签到」：本账号已在任务开始前的
                            # 那一次胡桃启动中被签完，这里不再走 UIA 切号/点击签到
                            self.emit_log("info",
                                          f"[胡桃签到] 账号「{hutao_name}」已由胡桃启动时的"
                                          "自动签到覆盖，跳过 UIA 签到")
                            if _rep is not None:
                                _rep.add_checkin("胡桃签到", True, "胡桃启动自动签到")
                        else:
                            if find_proc(genshin_proc):
                                self.emit_log("info", "最小化游戏窗口，避免遮挡胡桃签到...")
                                _gm_ok = minimize_genshin_window()
                                self.emit_log(
                                    "info", "游戏窗口已最小化" if _gm_ok
                                    else "[警告] 游戏窗口未能让位（未找到可操作窗口或无法最小化），胡桃签到可能被游戏遮挡")
                                time.sleep(1)
                            self.emit_log("info", f"=== 胡桃签到：{hutao_name} ===")
                            _ck_ok = _run_hutao_checkin(self.emit_log_fn("info"), self._stop_event,
                                                        [hutao_name], self._pause_event,
                                                        result_out=hutao_confirmed_info,
                                                        keep_genshin_minimized=True)
                            # 本账号随后就走胡桃启动链路时：签到结束时胡桃正停在主页、目标账号
                            # 已确认，此刻最小化窗口只会被启动链路立刻恢复激活（最小化→恢复，
                            # 来回折腾），因此保持窗口原样，交给启动链路直接点「启动游戏」。
                            # 其余情况（后面不是胡桃启动）维持原逻辑不变。
                            hutao_ready = bool(_ck_ok) and str(t.get("mode") or "direct") == "hutao"
                            if _rep is not None:
                                _rep.add_checkin("胡桃签到", _ck_ok, "")
                            if hutao_ready:
                                self.emit_log("info", "胡桃签到完成，保持胡桃窗口不最小化（紧接着启动游戏）")
                            else:
                                # 签到完成后最小化胡桃窗口，避免遮挡后续游戏恢复与流程
                                ht_hwnd = minimize_hutao_windows(self.emit_log_fn("info"))
                                self.emit_log("info", "胡桃签到完成，已最小化胡桃窗口"
                                              if ht_hwnd else "胡桃签到完成（未找到胡桃窗口，跳过最小化）")
                                if find_proc(genshin_proc):
                                    self.emit_log("info", "[自动化] 强制恢复原神窗口前台...")
                                    _restore_genshin_window()
                                    time.sleep(0.5)
                    else:
                        self.emit_log("warn", f"{name} 勾选了「执行前进行胡桃签到」但未填写米游社名称，跳过签到")
                    if _rep is not None:
                        _rep.add_checkin("胡桃签到", False, "未填米游社名称")

                # 智能便签：执行前将账号零散配置应用到一条龙真实配置（快照备份）
                note_snap = None
                _nflags = _note_flags_of(name)
                if config_name and any(_nflags.values()):
                    # 与调度执行链路统一：按「触发方式 + 活动日历/公告时间」判定，
                    # 活动日历只在活动类分区开启时才拉；拉不到传 None 回退只看公告。
                    _evs = None
                    if _note_any_activity_on(_nflags):
                        try:
                            _ge = gather_account_events(
                                _note_bind_of(name) or name,
                                log_func=lambda m: self.emit_log("info", m))
                            if _ge.get("ok"):
                                _evs = _ge.get("events") or []
                            else:
                                self.emit_log(
                                    "warn", f"[便签] 账号「{name}」活动日历获取失败"
                                            f"（{_ge.get('error') or '未知原因'}），本次按公告回退判定")
                        except Exception as _e:
                            self.emit_log(
                                "warn", f"[便签] 账号「{name}」拉取活动日历异常（{_e}），本次按公告回退判定")
                    note_snap = apply_smart_note_plan(
                        name, config_name, cfg, events=_evs,
                        log_func=lambda m: self.emit_log("info", m),
                        flags=_nflags, touch_tasks=True, touch_parts=("realm",))
                    if note_snap:
                        self.emit_log(
                            "info", f"[便签] 账号「{name}」的智能便签配置已按触发条件应用到「{config_name}」")
                elif config_name:
                    self.emit_log(
                        "info", f"[便签] 账号「{name}」智能便签开关均未开启，本次不改写一条龙配置")

                # 1) 校验一条龙配置真实存在（真实生效由 --startOneDragon 配置名驱动）
                od_configs = discover_onedragon_configs(cfg)
                if config_name not in od_configs:
                    self.emit_log("warn", f"[自动化] 一条龙配置「{config_name}」在一条龙配置文件夹里不存在，跳过该账号")
                    # 跳过也计为未完成，否则 ok_cnt+fail_cnt 会小于 done_steps，
                    # 汇总时把"配置缺失跳过"当成功统计，出现数字对不上的假完成
                    done_steps += 1
                    fail_cnt += 1
                    self.emit_progress(done_steps, total_steps, f"{name} 跳过（配置不存在）")
                    continue
                self.emit_log("info", f"一条龙配置校验通过 -> {config_name}")

                # 2) 执行账号流程（对齐老版 5ed4d06 _run_direct_smart 全分支）：
                mode = str(t.get("mode") or "direct")
                uid_cfg = (cfg.get("uid") or {})
                self.emit_log("info", f"[计划] 模式：{mode} | UID：{t.get('uid') or '无'} | "
                              f"识别方式：{uid_cfg.get('method') or 'tesseract'} | "
                              f"调度组：{groups if groups else '无'} | "
                              f"胡桃签到：{'是' if (t.get('hutao_checkin') and not t.get('app_checkin')) else '否'} | "
                              f"本软件签到：{'是' if t.get('app_checkin') else '否'} | "
                              f"结束时关闭游戏：{'是' if t.get('close_game', True) else '否'} "
                              f"结束时关闭 BetterGI：{'是' if t.get('close_bettergi', True) else '否'}")
                self.emit_log("info", f"[状态] 原神进程：{'在' if find_proc(genshin_proc) else '不在'} | "
                              f"BetterGI: {'在' if find_proc('BetterGI.exe') else '不在'} | "
                              f"胡桃: {'在' if find_proc('Snap.Hutao.Remastered.exe') else '不在'} | "
                              f"TeyvatGuide: {'在' if find_proc('TeyvatGuide.exe') else '不在'}")
                # —— 任务间衔接（对齐老版 5ed4d06，去掉 next_type 干预）——
                # 旧版 _run_impl：只按当前账号 type 分流（hutao→胡桃链路，其余→direct），
                # 没有"按下一个任务类型决定保留/关闭游戏"的逻辑；关不关游戏/关不关
                # BetterGI 只看账号自己的 close_game/close_bettergi 配置。
                # 这里只保留最后一个任务由全局 close_*_after_all 设置兜底。
                t2 = dict(t)
                if idx == len(tasks):
                    t2["close_game"] = settings.get("close_game_after_all", True)
                    t2["close_bettergi"] = settings.get("close_bettergi_after_all", True)
                    t2["close_teyvatguide"] = settings.get("close_teyvatguide_after_all", True)
                    self.emit_log("info",
                                  f"[最后一个任务] 全局设置：{'关闭' if t2['close_game'] else '保留'}游戏，"
                                  f"{'关闭' if t2['close_bettergi'] else '保留'}BetterGI，"
                                  f"{'关闭' if t2['close_teyvatguide'] else '保留'}TeyvatGuide")
                if keep_hutao_alive:
                    # 任务间有 ≥2 个胡桃任务时，所有任务（含夹在中间的 direct）收尾都
                    # 不得关闭胡桃工具箱；否则 direct 收尾关胡桃后，后续胡桃任务签到
                    # 又得重启胡桃，出现"关胡桃又打开胡桃"的多余操作
                    t2["close_hutao"] = False
                if keep_tg_alive:
                    t2["close_teyvatguide"] = False
                t = t2
                if mode in ("hutao", "tg_cdp", "app"):
                    # 2a) 胡桃/TG/本软件启动：复用 SchedGroupWorker 启动链路
                    #     （胡桃签到/切号 或 TG CDP 切号 或 米游社票据直登
                    #      → 启动游戏 → BetterGI 登录 → 重启一条龙）
                    self.emit_log("info", f"[自动化] 账号「{name}」启动方式：{mode}")
                    sh = SchedGroupWorker(tasks=[t], cfg=cfg,
                                          timeout_sec=self.timeout_sec)
                    sh._stop_event = self._stop_event
                    sh._pause_event = self._pause_event
                    if _HAS_QT:
                        sh.log.connect(self.emit_log)
                        sh.progress.connect(self.emit_progress)
                    hutao_cfg = cfg.get("snap_hutao") or {}
                    sh_exe = str(hutao_cfg.get("exe") or "")
                    sh_app_id = str(hutao_cfg.get("app_id") or "")
                    date_str = datetime.now().strftime("%Y-%m-%d")
                    if mode == "hutao":
                        ok_result = sh._run_task_hutao(
                            gi_exe, gi_config, genshin_proc, sh_exe, sh_app_id,
                            self.timeout_sec, date_str, name,
                            str(t.get("hutao_account") or "").strip(),
                            config_name,
                            groups,
                            close_game=bool(t.get("close_game", True)),
                            close_bettergi=bool(t.get("close_bettergi", True)),
                            close_hutao=bool(t.get("close_hutao", False)),
                            hutao_handoff=hutao_ready,
                            hutao_confirmed=hutao_confirmed_info if hutao_ready else None,
                            task=t)
                    elif mode == "app":
                        ok_result = sh._run_task_app(
                            gi_exe, gi_config, genshin_proc, self.timeout_sec,
                            date_str, name, t, config_name,
                            groups,
                            bool(t.get("close_game", True)),
                            bool(t.get("close_bettergi", True)))
                    else:
                        ok_result = sh._run_task_tgcdp(
                            gi_exe, gi_config, genshin_proc, self.timeout_sec,
                            date_str, name, t, config_name,
                            bool(t.get("close_game", True)),
                            bool(t.get("close_bettergi", True)),
                            bool(t.get("close_teyvatguide", False)))
                    done_steps += 1
                    if ok_result:
                        ok_cnt += 1
                        _done_ok.append(name)
                    else:
                        fail_cnt += 1
                        _done_fail.append(name)
                    self.emit_progress(done_steps, total_steps,
                                       f"{name} 完成" if ok_result else f"{name} 未确认完成")
                    # 手动停止时不再额外告警：monitor 已用一行概览说明完成/未完成
                    if not ok_result and not self._stop_event.is_set():
                        self.emit_log("warn", f"[自动化] {name} 未确认完成（可能被停止/超时）")
                    self.emit_log("ok" if ok_result else "warn",
                                  f"[自动化] 账号「{name}」一条龙总耗时 "
                                  f"{_fmt_dur(time.time() - _acc_t0)}"
                                  f"（含签到/切号/登录/一条龙，不含任务间收尾）")
                    if note_snap:
                        restore_smart_note_config(
                            note_snap, log_func=lambda m: self.emit_log("info", m))
                        self.emit_log(
                            "info", f"[便签] 账号「{name}」已按快照恢复一条龙配置")
                        note_snap = None
                    # 衔接收尾（关闭时机）：下一账号不能沿用本环节登录态时，本环节
                    # 一条龙一结束就关游戏，不把关闭拖到下一个账号开头再兜底 kill。
                    # 仅「direct → direct」可复用游戏中已登录的账号，其余组合必须由
                    # 本环节收尾关闭，交由下一环节按自己的方式重新启动登录。
                    _next_type = (str(tasks[idx].get("type") or "direct")
                                  if idx < len(tasks) else None)
                    if (_next_type is not None
                            and not (mode == "direct" and _next_type == "direct")
                            and find_proc(genshin_proc)):
                        self.emit_log("info",
                                      f"[衔接] 本环节（{mode}）已结束，下一环节为 "
                                      f"{_next_type}、需重新启动登录：立即关闭原神进程")
                        kill_proc(genshin_proc, graceful=True)
                        time.sleep(2)
                    prev_type = mode
                    continue
                #    无 UID 配置 -> 直接 -startOneDragon 一条龙；
                #    有 UID      -> BetterGI start 自动登录 -> 等待进入游戏 -> 轮询核验 UID：
                #      UID 匹配             -> 重启 -startOneDragon 一条龙
                #      UID 不匹配 + 有调度组 -> --startGroups 切换账号 -> -startOneDragon 一条龙
                #      UID 不匹配 + 无调度组 -> 读 OneDragon 配置检测「切换」任务，有则切换后一条龙，无则跳过
                ok_result, recognized_uid = self._run_smart_direct(
                    t, cfg, gi_exe, gi_config, genshin_proc,
                    log_date_str, total_steps, done_steps, prev_type=prev_type)
                done_steps += 1
                if ok_result:
                    ok_cnt += 1
                    _done_ok.append(name)
                else:
                    fail_cnt += 1
                    _done_fail.append(name)
                self.emit_progress(done_steps, total_steps,
                                   f"{name} 完成" if ok_result else f"{name} 未确认完成")
                # 手动停止时不再额外告警：monitor 已用一行概览说明完成/未完成
                if not ok_result and not self._stop_event.is_set():
                    self.emit_log("warn", f"[自动化] {name} 未确认完成（可能被停止/超时）")
                self.emit_log("ok" if ok_result else "warn",
                              f"[自动化] 账号「{name}」一条龙总耗时 "
                              f"{_fmt_dur(time.time() - _acc_t0)}"
                              f"（含签到/切号/登录/一条龙，不含任务间收尾）")
                # 通知明细：解析本账号日志增量，得到逐项结果交给 main 拼通知
                if _rep is not None:
                    try:
                        _rep.finish(ok_result)
                        self.flow_reports[name] = _rep.summary_lines()
                    except Exception:
                        pass
                if note_snap:
                    restore_smart_note_config(
                        note_snap, log_func=lambda m: self.emit_log("info", m))
                    self.emit_log("info", f"[便签] 账号「{name}」已按快照恢复一条龙配置")
                    note_snap = None
                prev_type = mode

            if stopped or self._stop_event.is_set():
                if (cfg.get("settings") or {}).get("stop_closes_all_processes", True):
                    self.emit_log("info", "[自动化] 手动停止：关闭所有进程...")
                    # 托盘程序（BetterGI/胡桃/TG）先 WM_CLOSE 请它自己退：它退出时会
                    # Shell_NotifyIcon(NIM_DELETE) 自摘托盘图标，不会再留僵尸图标。
                    # 原神没有托盘图标，且强杀能立即结束、不会被游戏的「退出确认」卡住，
                    # 手动停止求快，这里保持强杀。
                    kill_tray_proc("BetterGI.exe")
                    kill_proc(genshin_proc, graceful=False)
                    for pn in ["Snap.Hutao.Remastered.exe",
                               "Snap.Hutao.Remastered.FullTrust.exe"]:
                        if find_proc(pn):
                            kill_tray_proc(pn)
                        time.sleep(1)
                    if find_proc("TeyvatGuide.exe"):
                        kill_tray_proc("TeyvatGuide.exe")
                else:
                    self.emit_log("info", "[自动化] 手动停止：设置要求保留进程")
                try:
                    # 手动停止属于正常收尾路径，不重启资源管理器
                    # （重启会让全部托盘图标消失后重建，代价明显）
                    async_clean_tray_residue(self.emit_log, restart_explorer=False)
                except Exception:
                    pass
                self.emit_done(False, f"已由用户停止（已完成 {ok_cnt} 个，未完成 {fail_cnt} 个）")
                return
            # 汇总口径：成功与未完成分开统计，只要有一个账号没跑成，
            # 就不能再打"全部账号执行完成"，避免失败被静默掩盖
            if fail_cnt:
                self.emit_log("warn",
                              f"[自动化] 本轮结束：成功 {ok_cnt} 个，未完成 {fail_cnt} 个")
            else:
                self.emit_log("ok", "[自动化] 全部账号一条龙执行完成")
            self.emit_log("ok", f"[自动化] 本轮总耗时 {_fmt_dur(time.time() - _run_t0)}"
                                f"（{len(tasks)} 个账号，成功 {ok_cnt} 个）")
            self.emit_progress(total_steps, total_steps,
                               "全部完成" if not fail_cnt else f"结束·成功 {ok_cnt}/未完成 {fail_cnt}")
            settings = cfg.get("settings") or {}
            if settings.get("close_game_after_all", True) and find_proc(genshin_proc):
                self.emit_log("info", "[自动化] 关闭原神进程...")
                kill_proc(genshin_proc, graceful=False)
                time.sleep(2)
            if settings.get("close_bettergi_after_all", True) and find_proc("BetterGI.exe"):
                self.emit_log("info", "[自动化] 关闭 BetterGI...")
                kill_tray_proc("BetterGI.exe", close_grace=3)
                time.sleep(2)
            if settings.get("close_hutao_after_all", True):
                for pn in ["Snap.Hutao.Remastered.exe",
                           "Snap.Hutao.Remastered.FullTrust.exe"]:
                    # 未运行就不提示也不关闭：找不到进程属于正常情况，不是错误
                    if not find_proc(pn):
                        continue
                    self.emit_log("info", f"[自动化] 关闭胡桃工具箱 ({pn})...")
                    kill_tray_proc(pn, close_grace=3)
                    time.sleep(1)
            if settings.get("close_teyvatguide_after_all", True) and find_proc("TeyvatGuide.exe"):
                self.emit_log("info", "[自动化] 关闭 TeyvatGuide...")
                kill_tray_proc("TeyvatGuide.exe", close_grace=3)
            # 收尾进程都已关闭完毕，托盘残留（僵尸图标）交给后台清理，
            # 异步执行不占任务耗时，也不阻塞 emit_done。
            # 清理范围固定为 BetterGI / TeyvatGuide 两个托盘程序（胡桃工具箱已不在
            # 范围内，用户不再使用它，多一个名字就多一分误清风险），
            # 原神没有托盘图标、传进来只会扩大匹配面，故不再传 exe。
            try:
                # 正常跑完的收尾不重启资源管理器：静默层已能把僵尸按钮删掉，
                # 没必要为此把整个桌面托盘拆掉重建。
                async_clean_tray_residue(self.emit_log, restart_explorer=False)
            except Exception:
                pass
            if fail_cnt:
                self.emit_done(False, f"自动化结束：成功 {ok_cnt} 个，未完成 {fail_cnt} 个")
            else:
                self.emit_done(True, f"自动化完成：{len(tasks)} 个账号一条龙")
        except Exception as e:
            self.emit_log("err", f"[自动化] 任务异常：{e}")
            try:
                import traceback as _tb
                self.emit_log("err", "[自动化] 异常堆栈：" +
                              _tb.format_exc().replace("\n", " | ")[-2000:])
            except Exception:
                pass
            # 异常兜底：按与正常收尾同一套开关清理进程，避免异常退出后游戏/BetterGI 残留
            try:
                _cfg_ex = locals().get("cfg") or {}
                _st_ex = _cfg_ex.get("settings") or {}
                _gp_ex = (_cfg_ex.get("genshin") or {}).get("process_name") or "YuanShen.exe"
                if _st_ex.get("close_game_after_all", True) and find_proc(_gp_ex):
                    self.emit_log("info", "[自动化] 异常退出：关闭原神进程...")
                    kill_proc(_gp_ex, graceful=True)
                if _st_ex.get("close_bettergi_after_all", True) and find_proc("BetterGI.exe"):
                    self.emit_log("info", "[自动化] 异常退出：关闭 BetterGI...")
                    kill_proc("BetterGI.exe", graceful=True)
            except Exception as _cl_err:
                self.emit_log("warn", f"[自动化] 异常收尾清理失败：{_cl_err}")
            try:
                # 只有走到异常兜底（收尾没走通）才考虑重启资源管理器，
                # 且模块内还有 30 分钟间隔闸门，避免频繁重启。
                async_clean_tray_residue(
                    self.emit_log,
                    restart_explorer=bool(
                        (locals().get("cfg") or {}).get("settings", {}).get(
                            "restart_explorer_after_clean", False)))
            except Exception:
                pass
            self.emit_done(False, str(e))
        finally:
            _release_run_lock()

    def _emit_log2(self, lv, txt):
        """双参 log_func（lv, txt），适配 monitor_* / ocr_* 等 2 参日志契约。

        修正 TypeError 残留：emit_log_fn 返回的是 1 参 lambda（txt），
        而 monitor_bettergi_log / monitor_config_group / ocr_* 内部按
        log_func("info", txt) 双参调用，混用会报
        "emit_log_fn.<locals>.<lambda>() takes 1 positional argument but 2 were given"。
        """
        self.emit_log(lv, txt)

    def _run_smart_direct(self, t, cfg, gi_exe, gi_config, genshin_proc,
                          log_date_str, total_steps, done_steps, prev_type=None):
        """单个账号 BetterGI 一条龙执行，对齐老版 5ed4d06 _run_direct_smart 全分支。

        分支：
          无 UID 配置                 -> 直接 -startOneDragon 一条龙（快速路径）
          有 UID + bettergi 识别方式   -> BetterGI start 自动登录 -> 等待进入游戏 -> 轮询核验 UID：
            UID 匹配                  -> 重启 -startOneDragon 一条龙
            UID 不匹配 + 有调度组      -> --startGroups 切换账号 -> -startOneDragon 一条龙
            UID 不匹配 + 无调度组      -> 读 OneDragon 配置检测「切换」任务：
                有切换任务             -> 一条龙驱动切换 -> 轮询核验 -> 重启主任务一条龙
                无切换任务             -> 跳过该账号
          有 UID + tesseract 识别方式  -> 截图 OCR 右下角 UID 轮询核验（不走 BetterGI 识别组），
                                          不匹配时的切号逻辑同上（依赖调度组 / 一条龙切换任务）

        关键修复：调度器切换组（--startGroups）仅在 UID 核验不匹配时才执行，
        不再无条件先切号。返回 (ok: bool, recognized_uid: str)。
        """
        name = t.get("name") or t.get("config_name") or ""
        config_name = t["config_name"]
        expected_uid = str(t.get("uid") or "").strip()
        groups = [g for g in (t.get("groups") or []) if g and g != "未配置"]
        # 智能便签：一条龙「前」要跑的调度组（洞天宝钱自行配置 / 参量质变仪冷却
        # 完成）并入这里，复用下方「有调度组先切号、再一条龙」的既有链路，
        # 不在 UID 不匹配分支重复写一套启动代码。
        try:
            for _p, _g in note_groups_for_phase(name, config_name, "before", cfg):
                if (_g and _g not in ("未配置", "（未配置）", "(未配置)")
                        and _g not in groups):
                    groups.append(_g)
                    self.emit_log("info", f"[便签/{_p}] 一条龙前将执行调度组「{_g}」")
        except Exception as _e:
            self.emit_log("warn", f"[便签] 一条龙前调度组加入失败（{_e}），已忽略")
        log1 = self.emit_log_fn("info")          # 单参 log_func（cleanup/wait 等）
        log2 = self._emit_log2                   # 双参 log_func（monitor/ocr 等）
        uid_cfg = (cfg.get("uid") or {})
        method = str(uid_cfg.get("method") or "tesseract")
        uid_group = str(uid_cfg.get("bettergi_group") or "").strip()
        uid_enabled = bool(uid_cfg.get("enabled", False))
        # 识别手段分流：两种方式都能核验 —— bettergi 必须有识别调度组；tesseract 走截图 OCR，不需要调度组
        _can_verify = bool(uid_group) if method == "bettergi" else True
        do_verify = bool(uid_enabled and expected_uid and _can_verify)
        self.emit_log("info", f"[UID核验] 配置检查：识别开关：{'开' if uid_enabled else '关'}，核验方式：{method}，"
                              f"识别用调度组：{uid_group or '未配置'}，"
                              f"期望 UID：{expected_uid or '未配置'}，是否执行核验：{'是' if do_verify else '否'}")
        self._wait_pausable(0.5)

        # —— 分支 1：无 UID 配置（快速路径），或 bettergi 未配识别调度组导致无法核验 —— 直接一条龙
        if not expected_uid or not do_verify:
            if expected_uid and not do_verify:
                if not uid_enabled:
                    self.emit_log("info", "[自动化] UID 识别开关已关闭，跳过 UID 识别，进入游戏直接执行一条龙")
                else:
                    self.emit_log("info", f"[自动化] UID 核验方式为 {method} 但未配置 BetterGI 识别调度组，"
                                          "无法核验，跳过 UID 验证，等同无 UID 快速路径")
            self.emit_log("info", "无 UID 核验需求，启动 BetterGI 直接执行一条龙...")
            # 衔接：本路径没有 UID 核验能力，无法事后纠正错号，因此上一环节非直接启动
            # （胡桃/TG）或启动前残留的游戏进程必须先关掉，交由 BetterGI 按本账号重新登录
            _prev1 = str(prev_type or "").strip()
            if find_proc(genshin_proc) and _prev1 != "direct":
                self.emit_log("info",
                              f"[衔接] 上一环节为 {_prev1 or '启动前残留'}，先关闭残留原神进程，"
                              "避免沿用非目标账号的游戏登录态")
                kill_proc(genshin_proc, graceful=True)
                time.sleep(3)
            if find_proc("BetterGI.exe"):
                kill_proc("BetterGI.exe", graceful=True)
                time.sleep(2)
            # 启动前采集日志起点：等原神进程(最长180s)+sleep(5) 期间写出的
            # 「参数指定的一条龙配置」仍算增量，避免 stall 误判"参数未被接受"
            self._run_od_side_groups_auto(t, "前")
            def _auto_od_start():
                _p = start_bettergi_onedragon(gi_exe, config_name)
                if not _p:
                    self.emit_log("err", "[自动化] BetterGI 启动失败，跳过该账号")
                    return 0
                self.emit_log("info", f"BetterGI 进程号：{_p}")
                if not wait_proc_appear(genshin_proc, 180, log1, self._stop_event):
                    self.emit_log("err", "[自动化] 等待原神进程超时，跳过该账号")
                    kill_proc("BetterGI.exe", graceful=True)
                    return 0
                time.sleep(5)
                return _p

            def _auto_od_monitor(_base):
                return monitor_bettergi_log(log_date_str, self.timeout_sec, log2,
                                            self._stop_event,
                                            keywords=("一条龙和配置组任务结束", "任务结束"),
                                            baseline=_base, expect_od_config=config_name)

            ok, _af = _focus_retry_loop(
                log2, self._stop_event, getattr(self, "cfg", None),
                f"一条龙「{config_name}」", _auto_od_start, _auto_od_monitor, log_date_str)
            if _af.get("retries"):
                self.emit_log("info", f"[自动化] 焦点异常已自动重跑 {_af['retries']} 次")
            self._close_after_task(t, genshin_proc)
            return ok, ""

        # —— 分支 2：有 UID 且可核验 -> 先登录，后验证 ——
        # 衔接规则：任务开始时【不主动杀原神进程】只对 direct→direct 成立——
        # 此时游戏端保存的是上一账号登录态，身份由游戏自己带，靠 UID 核验发现不对再切号。
        # 上一环节是胡桃/TG 启动（或本轮第一个账号）时，账号身份由各自软件控制，
        # 游戏里残留的进程未必是目标账号，直接沿用会跳过登录、把错号当目标号跑一条龙，
        # 因此先关掉残留游戏，再交由 BetterGI 重新登录。
        _prev = str(prev_type or "").strip()
        if find_proc(genshin_proc) and _prev != "direct":
            self.emit_log("info",
                          f"[衔接] 上一环节为 {_prev or '启动前残留'}，先关闭残留原神进程，"
                          "避免沿用非目标账号的游戏登录态")
            kill_proc(genshin_proc, graceful=True)
            time.sleep(3)
        _reuse_game = False   # 是否为「沿用已在运行的游戏」衔接场景
        need_login = not find_proc(genshin_proc)
        if need_login:
            self.emit_log("info", "启动 BetterGI 自动登录（暂不执行一条龙）...")
            if find_proc("BetterGI.exe"):
                kill_proc("BetterGI.exe", graceful=True)
                time.sleep(2)
            pid = start_bettergi_with_args(gi_exe, ["start"])
            if not pid:
                self.emit_log("err", "[自动化] BetterGI 启动失败，跳过该账号")
                return False, ""
            self.emit_log("info", f"BetterGI 进程号：{pid}")
            time.sleep(5)

            if not wait_proc_appear(genshin_proc, 180, log1, self._stop_event):
                self.emit_log("err", "[自动化] 等待原神进程超时，跳过该账号")
                kill_proc("BetterGI.exe", graceful=True)
                return False, ""
            self.emit_log("info", "原神进程已出现")
            # 账号密码自动登录：用「账号编辑」里的游戏账号/密码（account/password，
            # 兼容 gi_account/gi_password）识别登录界面并自动填写；未配置账号密码时
            # 保持 BetterGI 自带登录，原有行为不变。
            if not self._wait_pausable(3):
                return False, ""
            run_account_auto_login(
                (t if (t.get("account") or t.get("gi_account"))
                 else find_account_by_task(t, cfg)),
                cfg, log1, self._stop_event,
                pause_event=self._pause_event, timeout=180)
            def _on_click_timeout_direct_auto():
                # 白屏转彩色后本应由 BetterGI 自动点击进入游戏；始终没点就重启它自救，
                # 否则画面停在点击提示页，后续 UID 核验必然识别失败，被误判成"账号不符"
                self.emit_log("warn", "[自动化] BetterGI 疑似未自动点击，强制关闭后重启...")
                kill_proc("BetterGI.exe")
                time.sleep(2)
                _pid_rs = start_bettergi_with_args(gi_exe, ["start"])
                if _pid_rs:
                    self.emit_log("info", f"[自动化] BetterGI 已重启 进程号：{_pid_rs}")
                else:
                    self.emit_log("err", "[自动化] BetterGI 重启失败")

            if not wait_genshin_ready(
                    log1, self._stop_event,
                    # direct 链路 BetterGI 已先启动，不能再挂 on_white_detected
                    # 重复拉起；但首彩点击自救必须补上（调度组/胡桃/App/TG 链路均有）
                    click_on_first_color=True,
                    on_click_timeout=_on_click_timeout_direct_auto,
                    on_stuck_restart=lambda: restart_bettergi_for_login(
                        gi_exe, log1, "[自动化] "),
                    game_proc_name=genshin_proc):
                self.emit_log("warn", "[自动化] 原神可能未完全进入游戏，继续尝试核验")
            if not self._wait_pausable(3):
                return False, ""
        else:
            # 游戏已在运行（direct→direct 衔接保留游戏）：跳过自动登录与等待进游戏，
            # 但保留 UID 核验——游戏里登录的是上一账号，只有核验到 UID 与本账号一致
            # 才算衔接成功；不一致走下方分支 4 切换账号，不能直接拿错号跑一条龙。
            _reuse_game = True
            self.emit_log("info", "[衔接] 原神进程已在运行，沿用当前游戏登录态，跳过自动登录，"
                                  "直接核验 UID 确认是否为目标账号")
            if not self._wait_pausable(3):
                return False, ""

        # 轮询核验 UID：识别到 UID 后一次性判定（完全匹配或模糊匹配率 >= 90% 通过；
        # 匹配率 < 90% 立即切换账号，不做多余轮询）；仅识别失败（未读到 UID）时重试
        matched = False
        recognized = ""
        ever_recognized = False
        for poll_idx in range(3):
            if self._stop_event.is_set():
                return False, ""
            if not self._wait_pausable(8):
                return False, ""
            _t0 = time.time()
            self.emit_log("info", f"[UID核验] 第 {poll_idx + 1}/3 次识别当前 UID ...")
            # 内层只跑 1 轮识别组：重试统一由外层 3 次轮询控制，避免内层×外层
            # 放大成 9 次重复拉起识别组（用户口径：识别一次就够，别反复识别）
            if method == "bettergi":
                recognized = ocr_genshin_uid_bettergi(uid_group, log2, self._stop_event,
                                                      max_retries=1, timeout_per=120, cfg=cfg)
            else:
                # Tesseract 方式：直接截图 OCR 右下角 UID，不拉起 BetterGI 识别组
                recognized = ocr_genshin_uid_raw(log2, self._stop_event, max_retries=1, cfg=cfg)
            self.emit_log("info", f"[UID核验] 第 {poll_idx + 1}/3 次识别返回："
                                  f"{recognized if recognized else '未识别到'}（耗时 {time.time() - _t0:.1f} 秒）")
            if not recognized:
                self.emit_log("info", "UID 暂未识别到，继续等待...")
                continue
            ever_recognized = True
            if recognized == expected_uid or recognized in expected_uid:
                matched = True
                self.emit_log("ok", f"[UID核验] UID {recognized} 与期望一致")
                break
            # 首次识别到但未完全匹配：走模糊匹配，匹配率 >= 90% 视为同一账号
            ratio = _uid_similarity(recognized, expected_uid)
            self.emit_log("warn", f"[UID核验] UID {recognized} 与期望 {expected_uid} 不完全一致，"
                                  f"模糊匹配率 {ratio * 100:.1f}%")
            if ratio >= 0.9:
                matched = True
                self.emit_log("ok", f"[UID核验] 模糊匹配率 {ratio * 100:.1f}% >= 90%，判定账号一致")
                break
            # 匹配率低于 90%：判定账号不符，直接切换，不再轮询浪费时间
            self.emit_log("warn", f"[UID核验] 模糊匹配率 {ratio * 100:.1f}% < 90%，判定账号不符，直接切换")
            break

        _od_base = None   # 一条龙日志起点快照（在带参启动前采集，供 monitor_bettergi_log 用）
        if matched:
            # —— 分支 3：UID 匹配 -> 重启 BetterGI 一条龙 ——
            # 该分支不走下方「先切号再一条龙」的调度组链路，但便签要求质变仪/洞天
            # 宝钱（自行配置）在一条龙「前」执行，此时游戏已在线正是最佳时机，
            # 这里补跑一次；数值不满足条件会自动跳过。
            try:
                run_note_groups(name, config_name, "before", gi_exe,
                                genshin_proc=genshin_proc, cfg=cfg,
                                log_func=log2, timeout_sec=self.timeout_sec,
                                stop_event=self._stop_event)
            except Exception as _e:
                self.emit_log("warn", f"[便签] 一条龙前调度组执行异常（{_e}），已忽略")
            self.emit_log("info", "UID 验证通过，启动 BetterGI 执行一条龙...")
            self._run_od_side_groups_auto(t, "前")
            # 单实例换班必需：识别实例识别完后驻留，不杀则带参启动被旧实例拦截、一条龙不执行
            kill_proc("BetterGI.exe", graceful=True)
            time.sleep(1)
            _od_base = _log_snapshot(_bettergi_log_dir(), log_date_str)
            pid_od = start_bettergi_onedragon(gi_exe, config_name, log_func=self.emit_log)
            if not pid_od:
                self.emit_log("err", "[自动化] BetterGI 一条龙启动失败，跳过该账号")
                kill_proc(genshin_proc, graceful=True)
                return False, recognized
            self.emit_log("info", f"BetterGI 进程号：{pid_od}")
            if not self._wait_pausable(5):
                return False, recognized
        else:
            if not ever_recognized:
                if _reuse_game:
                    # 沿用游戏的衔接场景：识别失败只说明读不到 UID，不等于账号不符，
                    # 因此不杀游戏、不跳过账号，回退为沿用当前游戏直接跑一条龙
                    self.emit_log("warn", "[衔接] 多次未识别到 UID，无法核验账号；"
                                          "沿用当前游戏登录态直接执行一条龙")
                    self._run_od_side_groups_auto(t, "前")
                    def _auto_od_start2():
                        _p = start_bettergi_onedragon(gi_exe, config_name)
                        if not _p:
                            self.emit_log("err", "[自动化] BetterGI 启动失败，跳过该账号")
                            return 0
                        self.emit_log("info", f"BetterGI 进程号：{_p}")
                        if not wait_proc_appear(genshin_proc, 180, log1, self._stop_event):
                            self.emit_log("err", "[自动化] 等待原神进程超时，跳过该账号")
                            kill_proc("BetterGI.exe", graceful=True)
                            return 0
                        time.sleep(5)
                        return _p

                    def _auto_od_monitor2(_base):
                        return monitor_bettergi_log(
                            log_date_str, self.timeout_sec, log2,
                            self._stop_event,
                            keywords=("一条龙和配置组任务结束", "任务结束"),
                            baseline=_base, expect_od_config=config_name)

                    ok, _af2 = _focus_retry_loop(
                        log2, self._stop_event, getattr(self, "cfg", None),
                        f"一条龙「{config_name}」", _auto_od_start2, _auto_od_monitor2,
                        log_date_str)
                    if _af2.get("retries"):
                        self.emit_log("info", f"[自动化] 焦点异常已自动重跑 {_af2['retries']} 次")
                    self._close_after_task(t, genshin_proc)
                    return ok, recognized
                # —— 分支 4'：从未识别到 UID（识别失败 ≠ 账号不符）—— 不切号，跳过该账号
                self.emit_log("err", "[自动化] 多次尝试均未识别到 UID，无法核验账号，跳过该账号（不执行切换）")
                kill_proc("BetterGI.exe", graceful=True)
                kill_proc(genshin_proc, graceful=True)
                return False, recognized
            # —— 分支 4：UID 不匹配 -> 切换账号 ——
            self.emit_log("warn", "[自动化] UID 不匹配，开始切换账号流程...")
            # 单实例换班必需：识别实例驻留，不杀则 --startGroups/一条龙带参启动被拦截
            kill_proc("BetterGI.exe", graceful=True)
            time.sleep(3)

            if groups:
                # 4a. 有调度组：先确保原神运行，再逐组 --startGroups 切换，最后一条龙
                self.emit_log("info", f"账号调度器切换组：{'、'.join(groups)}")
                if not find_proc(genshin_proc):
                    self.emit_log("warn", "[自动化] 原神进程已退出，重新拉起登录...")
                    kill_proc("BetterGI.exe", graceful=True)
                    time.sleep(2)
                    pid_gs = start_bettergi_with_args(gi_exe, ["start"])
                    if not pid_gs:
                        self.emit_log("err", "[自动化] BetterGI 启动失败，跳过该账号")
                        return False, recognized
                    if not wait_proc_appear(genshin_proc, 120, log1, self._stop_event):
                        self.emit_log("err", "[自动化] 原神重启超时，跳过该账号")
                        kill_proc("BetterGI.exe", graceful=True)
                        return False, recognized
                    time.sleep(3)
                    kill_proc("BetterGI.exe", graceful=True)
                    time.sleep(2)
                for gi in groups:
                    if self._stop_event.is_set():
                        return False, recognized
                    if not self._wait_pausable(0.3):
                        return False, recognized
                    self.emit_progress(done_steps, total_steps, f"{name} 切换组: {gi}")
                    self.emit_log("info", f"启动 BetterGI 执行调度组：{gi}...")
                    if find_proc("BetterGI.exe"):
                        kill_proc("BetterGI.exe", graceful=True)
                        time.sleep(2)
                    # BetterGI 新实例带参启动后会先等"游戏主界面"判定（WaitForGameReadyTask），
                    # 游戏窗口失焦/被遮挡时截图判定不过、切换组空等；先激活窗口再启动
                    _restore_genshin_window()
                    self.emit_log("info", "[自动化] 已执行强制回前台动作（避免切换组空等主界面判定）")
                    time.sleep(0.5)
                    _grp_base = _log_snapshot(_bettergi_log_dir(), log_date_str)
                    # 组执行期守住原神前台焦点（否则 BetterGI 抢走焦点后刷「不是原神，暂停」卡死）
                    _fg_evt = threading.Event()
                    p = start_bettergi_with_args(gi_exe, ["--startGroups", gi],
                                                 foreground_until=_fg_evt,
                                                 log_func=log2)
                    if not p:
                        self.emit_log("err", f"[自动化] 启动调度组失败：{gi}")
                        continue
                    self.emit_log("info", f"BetterGI 进程号：{p}")
                    group_ok = _group_run_ok(log_date_str, gi, self.timeout_sec,
                                             log2, self._stop_event,
                                             baseline=_grp_base)
                    if not group_ok and not self._stop_event.is_set():
                        self.emit_log("warn", f"[自动化] 调度组 {gi} 本次启动失败，"
                                              "关闭 BetterGI 后重启重试（第 1 次）")
                        try:
                            kill_proc("BetterGI.exe", graceful=True)
                        except Exception:
                            pass
                        time.sleep(3)
                        _refocus_before_retry(log2)
                        _grp_base = _log_snapshot(_bettergi_log_dir(), log_date_str)
                        _rp2 = start_bettergi_with_args(gi_exe, ["--startGroups", gi],
                                                        foreground_until=_fg_evt,
                                                        log_func=log2)
                        if not _rp2:
                            self.emit_log("err", f"[自动化] 调度组 {gi} 重启 BetterGI 失败")
                        else:
                            self.emit_log("info", f"[自动化] 已重启 BetterGI（进程号：{_rp2}），"
                                                  f"重新等待调度组 {gi}...")
                            group_ok = _group_run_ok(log_date_str, gi, self.timeout_sec,
                                                     log2, self._stop_event,
                                                     baseline=_grp_base)
                            if group_ok:
                                self.emit_log("ok", f"[自动化] 调度组 {gi} 重启重试成功")
                    _fg_evt.set()
                    kill_proc("BetterGI.exe", graceful=True)
                    time.sleep(2)
                    if not group_ok:
                        if self._stop_event.is_set():
                            self.emit_log("warn", f"[自动化] 已手动停止：切换组 {gi} 未执行完")
                        else:
                            self.emit_log("warn", f"[自动化] 切换组 {gi} 未确认完成（可能被停止/超时）")
                    else:
                        self.emit_log("ok", f"[自动化] 切换组 {gi} 已确认执行完成")
                if self._stop_event.is_set():
                    return False, recognized
                self.emit_log("info", "调度组切换完成，启动 BetterGI 执行一条龙...")
                self._run_od_side_groups_auto(t, "前")
                def _auto_od_start3():
                    _p = start_bettergi_onedragon(gi_exe, config_name)
                    if not _p:
                        self.emit_log("err", "[自动化] BetterGI 一条龙启动失败，跳过该账号")
                        kill_proc(genshin_proc, graceful=True)
                        return 0
                    self.emit_log("info", f"BetterGI 进程号：{_p}")
                    return _p

                def _auto_od_monitor3(_base):
                    return monitor_bettergi_log(log_date_str, self.timeout_sec, log2,
                                                self._stop_event,
                                                keywords=("一条龙和配置组任务结束", "任务结束"),
                                                baseline=_base, expect_od_config=config_name)

                ok, _af3 = _focus_retry_loop(
                    log2, self._stop_event, getattr(self, "cfg", None),
                    f"一条龙「{config_name}」", _auto_od_start3, _auto_od_monitor3,
                    log_date_str)
                if _af3.get("retries"):
                    self.emit_log("info", f"[自动化] 焦点异常已自动重跑 {_af3['retries']} 次")
                self._close_after_task(t, genshin_proc)
                return ok, recognized
            else:
                # 4b. 无调度组：读 OneDragon 配置检测「切换」任务
                user_dir = _bettergi_user_dir(cfg)
                od_conf_path = os.path.join(user_dir, "OneDragon", f"{config_name}.json")
                has_switch = False
                if os.path.isfile(od_conf_path):
                    try:
                        with open(od_conf_path, "r", encoding="utf-8") as f:
                            od = json.load(f)
                        enabled = od.get("TaskEnabledList", {}) if isinstance(od, dict) else {}
                        has_switch = any(k for k in enabled if str(k).startswith("切换") and enabled[k])
                    except Exception:
                        pass
                if not has_switch:
                    self.emit_log("warn", "[自动化] 未配置调度组且一条龙里没有「切换」任务，跳过该账号")
                    kill_proc(genshin_proc, graceful=True)
                    return False, recognized
                self.emit_log("info", "检测到一条龙里的「切换」任务，重启 BetterGI 执行切换...")
                pid2 = start_bettergi_onedragon(gi_exe, config_name)
                if not pid2:
                    self.emit_log("err", "[自动化] BetterGI 启动失败，跳过该账号")
                    kill_proc(genshin_proc, graceful=True)
                    return False, recognized
                self.emit_log("info", f"BetterGI 进程号：{pid2}")
                switched = False
                # 切号后确认统一 3 次：仅「未识别到 UID」（切号重登期截图失败）才继续等；
                # 识别到 UID 即一次性判定，不符立即判切换失败，不浪费识别组启动时间
                for poll_idx in range(3):
                    if self._stop_event.is_set():
                        break
                    if not self._wait_pausable(10):
                        break
                    _t1 = time.time()
                    self.emit_log("info", f"[UID核验] 等待切换完成 {poll_idx + 1}/3 ...")
                    if method == "bettergi":
                        rec2 = ocr_genshin_uid_bettergi(uid_group, log2, self._stop_event,
                                                        max_retries=1, timeout_per=120, cfg=cfg)
                    else:
                        rec2 = ocr_genshin_uid_raw(log2, self._stop_event, max_retries=1, cfg=cfg)
                    self.emit_log("info", f"[UID核验] 第 {poll_idx + 1}/3 次返回："
                                          f"{rec2 if rec2 else '未识别到'}（耗时 {time.time() - _t1:.1f} 秒）")
                    if rec2:
                        if rec2 == expected_uid or rec2 in expected_uid:
                            switched = True
                            self.emit_log("ok", f"[UID核验] 切换成功，UID {rec2} 与期望一致")
                            break
                        ratio2 = _uid_similarity(rec2, expected_uid)
                        self.emit_log("warn", f"[UID核验] 当前 UID {rec2} 与期望 {expected_uid} 不完全一致，"
                                              f"模糊匹配率 {ratio2 * 100:.1f}%")
                        if ratio2 >= 0.9:
                            switched = True
                            self.emit_log("ok", f"[UID核验] 模糊匹配率 {ratio2 * 100:.1f}% >= 90%，判定切换成功")
                            break
                        # 切换组已执行完且识别到 UID 仍不符：第一次不对就是不对，
                        # 不再重复识别，直接判定切换失败（仅"未识别到"才继续轮询等待）
                        self.emit_log("err", "[UID核验] 切换后 UID 仍不符（匹配率 < 90%），不再重复识别，判定切换失败")
                        break
                if not switched:
                    self.emit_log("err", "[自动化] 切换任务未完成或 UID 未确认，跳过该账号")
                    kill_proc("BetterGI.exe", graceful=True)
                    kill_proc(genshin_proc, graceful=True)
                    return False, recognized
                # 切换成功后启动主任务一条龙（识别实例驻留，先杀再带参启动）
                self.emit_log("info", "切换完成，启动 BetterGI 执行主任务一条龙...")
                self._run_od_side_groups_auto(t, "前")
                kill_proc("BetterGI.exe", graceful=True)
                time.sleep(3)
                _od_base = _log_snapshot(_bettergi_log_dir(), log_date_str)
                pid3 = start_bettergi_onedragon(gi_exe, config_name)
                if not pid3:
                    self.emit_log("err", "[自动化] BetterGI 主任务启动失败，跳过该账号")
                    kill_proc(genshin_proc, graceful=True)
                    return False, recognized
                self.emit_log("info", f"BetterGI 进程号：{pid3}")
                if not self._wait_pausable(3):
                    return False, recognized

        # —— 汇合：UID 匹配分支 / 切换成功分支 共用一条龙监控与收尾 ——
        # 焦点异常（任务被跳过）判本次无效：重跑前把游戏切回前台，重新下发同一条一条龙。
        _od_retry_max = max(0, int((getattr(self, "cfg", None) or {})
                                   .get("onedragon_hang_restart_max", 2) or 0))
        ok = False
        for _ri in range(0, _od_retry_max + 1):
            if self._stop_event.is_set():
                break
            if _ri:
                _od_base = _log_snapshot(_bettergi_log_dir(), log_date_str)
                _p2 = start_bettergi_onedragon(gi_exe, config_name)
                if not _p2:
                    self.emit_log("err", "[自动化] 一条龙重跑启动失败，放弃重跑")
                    break
                self.emit_log("info", f"BetterGI 进程号：{_p2}")
                if not self._wait_pausable(3):
                    break
            ok = monitor_bettergi_log(log_date_str, self.timeout_sec, log2,
                                      self._stop_event,
                                      keywords=("一条龙和配置组任务结束", "任务结束"),
                                      baseline=_od_base, expect_od_config=config_name)
            _fv = _scan_log_focus(_bettergi_log_dir(), log_date_str, _od_base)
            _hole = (_fv["focus_lines"] > 0 and not _fv["user_cancel"]
                     and not self._stop_event.is_set())
            if _hole:
                self.emit_log("warn", f"[焦点] 一条龙出现 {_fv['focus_lines']} 行焦点异常"
                                      f"（{_fv['why']}）：有任务是在拿不到焦点时被结束的，"
                                      "实际没执行")
            if not _hole:
                break
            if _ri >= _od_retry_max:
                self.emit_log("err", f"[焦点] 一条龙已重跑 {_od_retry_max} 次，仍有任务因"
                                     "焦点丢失被跳过，放弃自动重跑（不再循环）")
                ok = False
                break
            self.emit_log("warn", f"[焦点] 第 {_ri + 1}/{_od_retry_max} 次重跑一条龙："
                                  "先关闭 BetterGI、把游戏切回前台，再重新下发同一条一条龙")
            _focus_retry_prep(log2, self._stop_event)
        self._close_after_task(t, genshin_proc)
        return ok, recognized

    def _run_od_side_groups_auto(self, t, phase):
        """账号级「一条龙前/后执行调度组」：accounts[].onedragon_when + onedragon_sched。

        治本点（旧版踩坑）：自动化任务页手动开始 / 定时任务走本 Worker，一条龙
        前后直接进收尾，账号里配的「一条龙前后调度组」只有调度器 (SchedGroupWorker)
        链路读，本链路表现为「配了前不跑、配了后也不跑」。
        复用 SchedGroupWorker._run_od_side_groups，口径与胡桃/本软件/TG 一致。
        同一账号同一阶段只执行一次（切号分支会多次重启一条龙）。
        """
        t = t if isinstance(t, dict) else {}
        try:
            _seen = getattr(self, "_od_side_seen", None)
            if _seen is None:
                _seen = set()
                self._od_side_seen = _seen
            name = str(t.get("name") or "")
            _key = (name, phase)
            if _key in _seen:
                return False
            _seen.add(_key)
            cfg = getattr(self, "cfg", None) or load_config()
            pre_raw = t.get("pre_groups")
            before = str(t.get("before") or "无").strip() or "无"
            # 磁盘账号级配置优先：改完配置没重开程序时任务里的 before/pre_groups
            # 还是旧值，现象同样是「配了调度组却不执行」
            for _a in (cfg.get("accounts") or []):
                if str(_a.get("name") or "") == name:
                    _w = str(_a.get("onedragon_when") or "").strip()
                    if _w:
                        before = _w
                    if _a.get("onedragon_sched"):
                        pre_raw = _a.get("onedragon_sched")
                    break
            if isinstance(pre_raw, (list, tuple)):
                pre_groups = [str(g).strip() for g in pre_raw if str(g).strip()]
            elif pre_raw:
                pre_groups = [x.strip() for x in
                              re.split(r"[/、,，\s]+", str(pre_raw)) if x.strip()]
            else:
                pre_groups = []
            pre_groups = [g for g in pre_groups if g not in ("未配置", "（未配置）")]
            if before != phase or not pre_groups:
                return False
            _tag = "前置任务（前）" if phase == "前" else "前置任务（后）"
            _desc = "一条龙之前" if phase == "前" else "一条龙完成后"
            if self._stop_event.is_set():
                self.emit_log("warn", f"[直接] 已收到停止请求，不执行{_desc}调度组："
                                      f"{'、'.join(pre_groups)}")
                return False
            gi_exe = str((cfg.get("bettergi") or {}).get("exe") or "")
            if not gi_exe:
                self.emit_log("warn", f"[直接] 未配置 BetterGI 路径，跳过{_desc}调度组")
                return False
            date_str = datetime.now().strftime("%Y-%m-%d")
            self.emit_log("info", f"[{_tag}] 账号「{name}」{_desc}执行调度组："
                                  f"{'、'.join(pre_groups)}")
            # 回写磁盘权威值：SchedGroupWorker._od_side_config 只认
            # task["pre_groups"] / task["before"]，用旧 task 会被判「未配置」跳过
            t2 = dict(t)
            t2["pre_groups"] = list(pre_groups)
            t2["before"] = before
            sh = SchedGroupWorker(tasks=[t2], cfg=cfg,
                                  timeout_sec=getattr(self, "timeout_sec", None))
            sh._stop_event = self._stop_event
            sh._pause_event = self._pause_event
            if _HAS_QT:
                sh.log.connect(self.emit_log)
                sh.progress.connect(self.emit_progress)
            ok = sh._run_od_side_groups(gi_exe, date_str, name, t2,
                                        t2.get("groups") or [], phase,
                                        close_game=False, close_bettergi=False)
            return ok
        except Exception as _e:
            self.emit_log("warn", f"[直接] 一条龙{'前' if phase == '前' else '后'}"
                                  f"调度组执行异常（{_e}），已忽略")
            return False

    def _close_after_task(self, t, genshin_proc):
        """按账号配置收尾关闭 BetterGI / 原神 / 胡桃 / TeyvatGuide。"""
        # 一条龙后调度组必须在这里跑：先关 BetterGI / 游戏就没环境执行了
        self._run_od_side_groups_auto(t, "后")
        self.emit_log("info", f"[收尾] 收尾设置：结束时关闭 BetterGI：{'是' if t.get('close_bettergi', True) else '否'}，"
                              f"结束时关闭游戏：{'是' if t.get('close_game', True) else '否'}")
        if t.get("close_bettergi", True):
            self.emit_log("info", "关闭 BetterGI...")
            kill_proc("BetterGI.exe", graceful=True)
            time.sleep(2)
        if t.get("close_game", True):
            self.emit_log("info", "关闭原神...")
            kill_proc(genshin_proc, graceful=True)
            time.sleep(3)
        if t.get("close_hutao"):
            self.emit_log("info", "关闭胡桃...")
            close_window_by_title("胡桃", lambda txt: self.emit_log("info", txt))
            time.sleep(1)
        if t.get("close_teyvatguide"):
            self.emit_log("info", "关闭 TeyvatGuide...")
            kill_proc("TeyvatGuide.exe", graceful=True)
            time.sleep(1)

    def emit_log_fn(self, lv):
        return lambda txt: self.emit_log(lv, txt)


# ============================================================
# 胡桃工具箱签到（UIA）—— 对齐老版 v1.1.1「执行前进行胡桃签到」
# 依赖 uiautomation + pythoncom，未安装时签到自动跳过并提示
# ============================================================

def _walk_top_windows():
    """生成器：遍历所有顶层窗口，yield hwnd。"""
    import ctypes
    user32 = ctypes.windll.user32
    hwnds = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
    def _callback(hwnd, _lparam):
        hwnds.append(hwnd)
        return True
    user32.EnumWindows(WNDENUMPROC(_callback), 0)
    for hwnd in hwnds:
        yield hwnd


def _get_window_text(hwnd):
    import ctypes
    buf = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetWindowTextW(hwnd, buf, 255)
    return buf.value


def _get_class_name(hwnd):
    import ctypes
    buf = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetClassNameW(hwnd, buf, 255)
    return buf.value


def _send_win_plus_key(vk, hold=0.08):
    """模拟 Win+<vk> 组合键；keybd_event 传 scan code，比传 0 更接近真实按键。

    返回是否注入成功。keybd_event 不返回投递结果，是否真正生效只能由调用方
    校验窗口状态来判断。
    """
    import ctypes
    user32 = ctypes.windll.user32
    VK_LWIN = 0x5B
    KEYEVENTF_KEYUP = 0x0002
    try:
        scan = user32.MapVirtualKeyW(vk, 0)  # MAPVK_VK_TO_VSC
        user32.keybd_event(VK_LWIN, 0, 0, 0)
        time.sleep(hold)
        user32.keybd_event(vk, scan, 0, 0)
        time.sleep(0.06)
        user32.keybd_event(vk, scan, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)
        user32.keybd_event(VK_LWIN, 0, KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False
    finally:
        # 无论如何都松开 Win 键，避免残留按键状态卡住用户键盘
        try:
            user32.keybd_event(VK_LWIN, 0, KEYEVENTF_KEYUP, 0)
        except Exception:
            pass


# 不参与「收起所有顶层窗口」的窗口标题（浮屏日志窗口等常驻工具窗）
MINIMIZE_SKIP_TITLES = {"APK 运行日志"}


def _sweep_unminimized_windows(keep_genshin=True):
    """枚举仍可见且未最小化的顶层窗口逐个收起，返回没被收掉的 [(hwnd, 标题, 类名)]。

    每个窗口双保险：先 ShowWindow(SW_MINIMIZE)，仍未生效再发 WM_SYSCOMMAND/SC_MINIMIZE。
    Win+M 对部分程序（JetBrains 的 AWT 自绘窗口等）本来就无效，且它只是在请求 shell
    做事、失败也不报错，所以必须由这里逐个校验并补刀。
    """
    import ctypes
    user32 = ctypes.windll.user32
    WM_SYSCOMMAND = 0x0112
    SC_MINIMIZE = 0xF020
    SW_MINIMIZE = 6
    SKIP_CLASSES = ("Progman", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                    "WorkerW", "Windows.UI.Core.CoreWindow")
    GAME_KEYS = ("原神", "YuanShen", "Genshin Impact")
    leftover = []
    for hwnd in _walk_top_windows():
        try:
            if not user32.IsWindowVisible(hwnd):
                continue
            if user32.IsIconic(hwnd):
                continue
            cls = _get_class_name(hwnd)
            if cls in SKIP_CLASSES:
                continue
            title = _get_window_text(hwnd)
            if not title.strip():
                continue
            if title.strip() in MINIMIZE_SKIP_TITLES:
                # 浮屏日志窗口（置顶 Qt 工具窗）不参与最小化：被收走后只剩屏幕左下角
                # 一条占位条，日志看不见。前端 changeEvent 也会立刻弹回，这里直接跳过，
                # 免得每轮巡检都白白折腾它一次
                continue
            if keep_genshin and any(k in title for k in GAME_KEYS):
                continue  # 游戏窗口保持可见：BetterGI 的遮罩与截图依赖它
            user32.ShowWindow(hwnd, SW_MINIMIZE)
            time.sleep(0.02)
            if not user32.IsIconic(hwnd):
                user32.SendMessageW(hwnd, WM_SYSCOMMAND, SC_MINIMIZE, 0)
                time.sleep(0.02)
            if not user32.IsIconic(hwnd):
                leftover.append((hwnd, title, cls))
        except Exception:
            continue
    return leftover


def _minimize_all_windows(keep_genshin_hidden=False):
    """执行任务前收起所有顶层窗口（防遮挡）。

    Win+M 覆盖最全也最快，但它只是"请求 shell 去最小化"：对部分程序（JetBrains 的
    AWT 窗口等）本来就无效，注入失败时也不报错。所以流程改为
    「注入 Win+M -> 枚举校验所有可见顶层窗口 -> 仍有未最小化的逐窗补发
    （ShowWindow 优先，SC_MINIMIZE 兜底）-> 最多重试 2 轮」，
    既不依赖 Win+M 是否生效，也不会再出现"其他窗口都收了、唯独某个程序还挡着"。

    keep_genshin_hidden: True 时不再把原神拉回可见。
        胡桃签到场景专用：签到期间原神必须保持最小化，否则用户会看到
        「游戏被最小化 → 胡桃打开 → 游戏画面又自己冒出来」的抖动，
        并且游戏窗口可能在签到过程中遮挡/抢走胡桃的操作目标。
        签到结束后由调用方统一恢复游戏窗口。
    """
    ok = _send_win_plus_key(0x4D)  # Win+M
    time.sleep(0.15)               # 等 shell 处理热键后再校验，避免把正常最小化误判成失败
    try:
        for _ in range(2):
            if not _sweep_unminimized_windows(keep_genshin=True):
                break
            time.sleep(0.12)
    except Exception:
        ok = False
    # Win+M/枚举都会把原神一起收起，而 BetterGI 的遮罩窗口与截图依赖可见的游戏画面；
    # 一旦游戏被最小化，后续调度组会静默空转（日志停在"开始连续执行"之后）
    # 例外：胡桃签到场景由调用方明确要求「游戏保持最小化」，此处不能抢着还原，
    # 否则会在签到还没开始/进行中就把游戏窗口弹回来（用户可见的窗口抖动）
    if not keep_genshin_hidden:
        _unminimize_genshin_window()
    return ok


def _unminimize_genshin_window():
    """取消原神窗口最小化，但不抢焦点（返回是否找到窗口）。

    BetterGI 的遮罩窗口与截图依赖"可见的游戏画面"，游戏一旦被 Win+M 收起，
    调度组会停在"开始连续执行选中配置组"之后、一行日志都不输出。
    """
    import ctypes
    user32 = ctypes.windll.user32
    SW_SHOWNOACTIVATE = 4
    SW_RESTORE = 9
    found = False
    for hwnd in _genshin_restore_candidates():
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                time.sleep(0.1)
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, SW_RESTORE)
            found = True
        except Exception:
            continue
    return found


# 被临时挪出屏幕的原神窗口：hwnd -> 原始 (left, top)，恢复时还原
_GENSHIN_PARK_POS = {}

# 原神窗口「最小化前」快照：hwnd -> {"rect": (l, t, r, b), "style": int}
# 为什么要快照：原神是无边框窗口，样式里没有 WS_MINIMIZEBOX，系统会忽略
# ShowWindow(SW_MINIMIZE)。补上样式后窗口尺寸会被系统重算（实测 1920x1080
# 变 1904x1064），宽高比跌破 16:9，BetterGI 会判定「当前游戏分辨率不是16:9」
# 并让遮罩窗口/OCR/合成台等所有任务失效。所以最小化前记下完整矩形与样式，
# 恢复时逐项还原，保证尺寸零漂移。
_GENSHIN_SNAP = {}

# BetterGI 硬性要求的游戏画面宽高比
_GEN_ASPECT = 16.0 / 9.0

# 窗口相关诊断日志的兜底出口：窗口函数不持有 UI 实例，没有外部回调时静默，
# 有回调（如 _ensure_genshin_window_ready 传入的 log_func）时转发出去
_GAME_LOG_SINK = None


def _game_log(lv, txt):
    """窗口诊断日志：有 sink 则转发，否则静默（绝不抛异常打断窗口修复流程）。"""
    sink = _GAME_LOG_SINK
    if sink is None:
        return
    try:
        sink(lv, txt)
    except Exception:
        pass


def _guard_log(lv, txt):
    """窗口守护专用日志：直接落盘到 logs/auto_YYYY-MM-DD.log。

    与 _game_log 的区别：_game_log 依赖 _GAME_LOG_SINK，而该 sink 目前没有任何
    地方注册（恒为 None），导致守护线程的判定/动作全程静默，出问题时无从复现。
    这里直接追加写入当日日志文件（与 UI 日志同目录同格式），失败一律静默。
    """
    try:
        import datetime as _dt
        if getattr(sys, "frozen", False):
            base = os.path.dirname(os.path.abspath(sys.executable))
        else:
            base = os.path.dirname(os.path.abspath(__file__))
        log_dir = os.path.join(base, "logs")
        os.makedirs(log_dir, exist_ok=True)
        now = _dt.datetime.now()
        path = os.path.join(log_dir, f"auto_{now.strftime('%Y-%m-%d')}.log")
        with open(path, "a", encoding="utf-8", errors="ignore") as f:
            f.write(f"[{now.strftime('%H:%M:%S')}] {txt}\n")
    except Exception:
        pass


def _gen_snapshot(hwnd):
    """记录窗口当前的外框矩形与样式，返回 dict（失败返回 None）。"""
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    try:
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        snap = {
            "rect": (rect.left, rect.top, rect.right, rect.bottom),
            "style": user32.GetWindowLongW(hwnd, -16) & 0xFFFFFFFF,
            "ts": time.time(),
        }
        _GENSHIN_SNAP[hwnd] = snap
        return snap
    except Exception:
        return None


def _gen_restore(hwnd, log_func=None):
    """按快照还原窗口样式与矩形，返回还原后的 (w, h)（失败返回 None）。

    顺序很关键：先 SW_RESTORE 退出最小化，再还原样式（否则客户区按新样式重算），
    最后 SetWindowPos 精确写回矩形，并带 SWP_FRAMECHANGED 让系统重画边框。
    """
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    log = log_func or (lambda *_: None)
    SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x0001, 0x0004, 0x0010, 0x0020
    snap = _GENSHIN_SNAP.get(hwnd)
    if snap and time.time() - snap.get("ts", 0) > 600:
        # 快照超过 10 分钟已无意义（用户可能手动调过窗口），只退出最小化不改尺寸
        snap = None
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.35)
        if snap:
            l, t, r, b = snap["rect"]
            user32.SetWindowLongW(hwnd, -16, snap["style"])
            user32.SetWindowPos(hwnd, 0, l, t, r - l, b - t,
                               SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
            time.sleep(0.25)
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if snap:
            tw, th = snap["rect"][2] - snap["rect"][0], snap["rect"][3] - snap["rect"][1]
            if (w, h) != (tw, th):
                log("warn", f"[游戏窗口] 窗口尺寸没有完全还原：宽 {w} 高 {h}（期望 宽 {tw} 高 {th}）")
        return w, h
    except Exception:
        return None
    finally:
        _GENSHIN_SNAP.pop(hwnd, None)


def _gen_fix_aspect(hwnd, log_func=None):
    """把窗口校正回 16:9（BetterGI 的硬性前提），返回校正后的 (w, h)。

    仅在宽高比偏离超过 1% 或尺寸过小时动作；高度保持不变、按 16:9 反推宽度，
    超出屏幕则以屏幕宽度为上限反推高度，避免把窗口撑出屏幕。
    """
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    log = log_func or (lambda *_: None)
    SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x0004, 0x0010, 0x0020
    try:
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if h <= 0 or w <= 0:
            return w, h
        # 容差必须严：1904x1064 的比例偏差仅 0.66%，BetterGI 已判定"不是16:9"，
        # 用 1% 容差会把坏尺寸当合格放过，所以收紧到 0.2%
        if abs(w / float(h) - _GEN_ASPECT) <= _GEN_ASPECT * 0.002 and w >= 800 and h >= 600:
            return w, h
        sw = user32.GetSystemMetrics(0)
        new_w, new_h = 0, h
        # 优先对齐到标准 16:9 档位（被 8px 边框挤过的 1064 高度可回到 1080）。
        # 这里不拿 GetSystemMetrics 做上限：游戏全屏时窗口尺寸可能高于桌面逻辑
        # 分辨率（DPI 虚拟化），用屏幕宽去夹会把游戏画面缩小。
        for std_w, std_h in ((1920, 1080), (2560, 1440), (1600, 900), (1280, 720)):
            if abs(h - std_h) <= std_h * 0.04:
                new_w, new_h = std_w, std_h
                break
        if not new_w:
            new_w = int(round(h * _GEN_ASPECT))
            if new_w > sw:
                new_w = sw
                new_h = int(round(sw / _GEN_ASPECT))
        user32.SetWindowPos(hwnd, 0, rect.left, rect.top, new_w, new_h,
                            SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        time.sleep(0.35)
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w2, h2 = rect.right - rect.left, rect.bottom - rect.top
        log("warn", f"[游戏窗口] 游戏窗口不是 16:9（宽 {w} 高 {h}），已校正为 宽 {w2} 高 {h2}")
        return w2, h2
    except Exception:
        return None


def _genshin_hwnds():
    """返回原神**游戏本体**窗口 hwnd 列表（过滤启动器/缩略残窗/不可见窗口）。

    旧实现只取第一个标题命中的窗口：启动器（标题同样含 "Genshin Impact"）或隐藏
    残窗常排在前面，于是「最小化」作用在错误窗口上，日志照样写"最小化游戏窗口"，
    实际游戏仍挡在前面干扰胡桃签到。
    """
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    out = []
    for hwnd in _walk_top_windows():
        try:
            if not user32.IsWindowVisible(hwnd):
                continue
            title = _get_window_text(hwnd)
            if not any(k in title for k in ("原神", "YuanShen", "Genshin Impact")):
                continue
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w < 640 or h < 360:      # 启动器/缩略窗，非游戏本体
                continue
            out.append(hwnd)
        except Exception:
            continue
    if out:
        return out
    # 标题本地化/被改名的兜底：按游戏进程 PID 反查窗口（GetWindowThreadProcessId）
    pids = set()
    for exe in GAME_EXE_NAMES:
        try:
            pids.update(find_proc(exe))
        except Exception:
            pass
    if not pids:
        return out
    for hwnd in _walk_top_windows():
        try:
            if not user32.IsWindowVisible(hwnd):
                continue
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in pids:
                continue
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if rect.right - rect.left < 640 or rect.bottom - rect.top < 360:
                continue
            out.append(hwnd)
        except Exception:
            continue
    return out


def minimize_genshin_window(log_func=None):
    """最小化原神游戏窗口（避免遮挡胡桃签到），返回**真实**是否已最小化。

    原神是无边框/独占全屏窗口，样式里通常没有 WS_MINIMIZEBOX，单纯
    ShowWindow(SW_MINIMIZE) 会被系统忽略——这正是"调用了最小化、游戏却仍挡在
    胡桃前面"的根因。这里补样式 + 逐级降级 + IsIconic 校验，全部无效时把窗口
    挪出屏幕外（恢复时由 _restore_genshin_window 还原）。

    **尺寸零漂移约束**：补样式会让系统重算窗口尺寸（实测 1920x1080→1904x1064，
    宽高比跌出 16:9，BetterGI 直接报「当前游戏分辨率不是16:9」并让一条龙全链路
    失效）。因此：
      1. 只补 WS_MINIMIZEBOX，**不补 WS_THICKFRAME**（8px 可缩放边框正是挤压来源）；
      2. 最小化前快照矩形+样式，最小化后立刻把样式还原；
      3. 兜底挪出屏幕前再校正一次矩形，确保任何时候尺寸都不漂移。
    """
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    log = log_func or _game_log
    WM_SYSCOMMAND, SC_MINIMIZE = 0x0112, 0xF020
    SW_MINIMIZE, SW_FORCEMINIMIZE = 6, 11
    GWL_STYLE, WS_MINIMIZEBOX, WS_THICKFRAME = -16, 0x00020000, 0x00040000
    SWP_NOSIZE, SWP_NOACTIVATE, HWND_BOTTOM = 0x0001, 0x0010, 1
    ok = False
    hwnds = _genshin_hwnds()
    if not hwnds:
        # 切号/加载瞬间原神会销毁并重建窗口，恰好落在枚举空档会拿到空列表，
        # 整段最小化被静默跳过。这里稍等再取一次，抵消这类时序抖动。
        time.sleep(0.25)
        hwnds = _genshin_hwnds()
    for hwnd in hwnds:
        try:
            if user32.IsIconic(hwnd):
                ok = True
                continue
            snap = _gen_snapshot(hwnd)
            style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
            patched = not (style & WS_MINIMIZEBOX)
            if patched:
                user32.SetWindowLongW(hwnd, GWL_STYLE, style | WS_MINIMIZEBOX)
            user32.ShowWindow(hwnd, SW_MINIMIZE)
            time.sleep(0.3)
            touched = patched
            if not user32.IsIconic(hwnd):
                # 顽固窗口：此时才临时补 WS_THICKFRAME（它会挤客户区，但无论
                # 成败下面都会立刻还原样式+尺寸，不留后遗症）
                if not (style & WS_THICKFRAME):
                    user32.SetWindowLongW(hwnd, GWL_STYLE,
                                          style | WS_MINIMIZEBOX | WS_THICKFRAME)
                    touched = True
                user32.SendMessageW(hwnd, WM_SYSCOMMAND, SC_MINIMIZE, 0)
                time.sleep(0.3)
            if not user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_FORCEMINIMIZE)
                time.sleep(0.3)
            iconic = bool(user32.IsIconic(hwnd))
            if touched:
                # 最小化已出结果，样式立刻还原，再按快照写回矩形，确保零漂移
                user32.SetWindowLongW(hwnd, GWL_STYLE, style)
                if snap:
                    l, t, r, b = snap["rect"]
                    user32.SetWindowPos(hwnd, 0, l, t, r - l, b - t,
                                        0x0004 | SWP_NOACTIVATE | 0x0020)
            if iconic:
                ok = True
                continue
            # 独占全屏顽固窗口兜底：挪出屏幕外（不激活、不改尺寸）
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if snap and (w, h) != (snap["rect"][2] - snap["rect"][0],
                                   snap["rect"][3] - snap["rect"][1]):
                # 尺寸已被样式改动污染，先按快照校正回原尺寸再挪走
                _gen_restore(hwnd, log_func=log)
                snap = None
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if hwnd not in _GENSHIN_PARK_POS:
                _GENSHIN_PARK_POS[hwnd] = (rect.left, rect.top)
            user32.SetWindowPos(hwnd, HWND_BOTTOM, -32000, -32000, 0, 0,
                                SWP_NOSIZE | SWP_NOACTIVATE)
            time.sleep(0.2)
            # 复核：独占/无边框全屏下 SetWindowPos 可能被系统直接忽略，窗口仍停在
            # 原位。这里真读回矩形与窗口状态，只有确实移出屏幕（或已不可见/图标
            # 化）才算成功，否则如实判失败，避免上层误以为游戏已经让位。
            moved = False
            try:
                chk = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(chk))
                if chk.left <= -16000 or chk.top <= -16000:
                    moved = True
                elif not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                    moved = True
            except Exception:
                moved = False
            if moved:
                ok = True
            else:
                # 挪屏无效：清掉定位缓存，恢复时自然不会再做还原动作
                _GENSHIN_PARK_POS.pop(hwnd, None)
                log("[警告] 游戏窗口既无法最小化也无法移出屏幕（疑似独占全屏），判定为未让位")
        except Exception:
            continue
    return ok


# 原神游戏进程名（国服 YuanShen.exe / 国际服 GenshinImpact.exe），统一小写比对
GAME_EXE_NAMES = ("yuanshen.exe", "genshinimpact.exe")

# 执行期卡死判定关注的进程（小写）：BetterGI 自身 + 游戏本体。
# 日志安静时若它们 CPU 仍在增长，说明流程在跑（如自动剧情），不能判卡死。
_HANG_PROC_NAMES = frozenset(GAME_EXE_NAMES) | {"bettergi.exe"}

# 自动化"自己人"进程：它们的窗口抢到前台属于流程自身行为（遮罩、脚本弹窗、
# 截图器、胡桃签到窗口），需要把游戏窗口抢回来，否则 BetterGI 会一直暂停。
# 除游戏和这些进程之外，前台无论是什么程序，都算用户在干别的事，一律让位。
_PARTNER_EXES = ("bettergi.exe", "snap.hutao.exe", "teyvatguide.exe")

# 用户在前台干别的事时，最多连续让位多少秒；超过后强制抢回一次，避免 BetterGI
# 无限期暂停推进。设为 0 表示永不抢回（完全让位，任务可能停到超时）。
_FG_YIELD_MAX_SEC = 180

# 「强制锁定游戏前台」开关（settings.keep_genshin_foreground_force）打开时的宽限秒数：
# 任一时刻发现游戏不在前台，先让 10 秒给用户看清/操作自己要用的窗口，随后强制
# 拉回。采样周期 1.2 秒，实际最迟 10.0+1.2≈11 秒回到游戏。
# 该模式下不再执行"用户主动切走一律让位"和 180 秒上限两套规则。
_FG_FORCE_GRACE_SEC = 10.0

# 本进程是否正在注入模拟输入（keybd_event/SendInput 会刷新系统输入时间，
# 会污染 GetLastInputInfo 的"人是否在操作"判断，注入期间需排除）
_INPUT_INJECTING = False


def _user_idle_ms():
    """距上次键鼠输入的毫秒数（GetLastInputInfo）；失败返回 -1。

    用于区分"人为切屏"还是"程序抢焦点"：
    - 失焦且 idle 很小（<=1500ms）→ 大概率用户手动切走；
    - 失焦但 idle 很大 → 多半是程序/遮罩/弹窗抢了前台。
    注意：本进程 keybd_event/SendInput 注入也会刷新该值，_INPUT_INJECTING 为真时应忽略。
    """
    import ctypes
    from ctypes import wintypes

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    try:
        li = _LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
            return -1
        # GetTickCount 为 32 位会回绕，用 GetTickCount64 计算
        now = ctypes.windll.kernel32.GetTickCount64()
        return int(now & 0xFFFFFFFF) - int(li.dwTime)
    except Exception:
        return -1


def _foreground_info():
    """采集当前前台窗口状态，供失焦判断/诊断日志使用。

    返回 dict：hwnd / pid / exe / title / is_genshin / iconic / idle_ms / human
    - human=True 表示"失焦且刚刚有输入"，大概率是人为切屏；
    - human=False 表示失焦但用户已空闲，多半是程序抢前台。
    """
    import ctypes
    info = {"hwnd": 0, "pid": 0, "exe": "", "title": "",
            "is_genshin": False, "iconic": False, "idle_ms": -1, "human": False}
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        info["hwnd"] = hwnd or 0
        if hwnd:
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            info["pid"] = pid.value
            info["exe"] = (_get_proc_name_by_hwnd(hwnd) or "").lower()
            info["title"] = _get_window_text(hwnd)
            info["is_genshin"] = info["exe"] in GAME_EXE_NAMES
            info["iconic"] = bool(user32.IsIconic(hwnd))
    except Exception:
        pass
    idle = _user_idle_ms()
    info["idle_ms"] = idle
    # 前台是否属于"自己人"（BetterGI/胡桃/TeyvatGuide 自己的窗口）
    info["partner"] = bool(info["exe"]) and info["exe"] in _PARTNER_EXES
    # foreign=True：前台既不是游戏、也不是自己人，且窗口正常显示
    #   → 用户正在别的程序里干活（浏览器看攻略、聊天、资源管理器…），必须让位。
    info["foreign"] = (bool(info["hwnd"]) and not info["is_genshin"]
                       and not info["partner"] and not info["iconic"])
    # 旧语义（仅诊断留痕）：失焦且刚有键鼠输入，可能是人刚切走。
    info["human_active"] = (not info["is_genshin"]) and (0 <= idle <= 1500) and not _INPUT_INJECTING
    # human 语义修正：老实现用"1.5 秒内有键鼠输入"判人为切屏，用户切走后手一离开
    # 键鼠（>1.5s）就被误判成"程序抢前台"，于是窗口被反复拉回游戏。
    # 现按"前台归属"判定：前台是别人的程序就等于用户在操作，一律让位。
    info["human"] = info["foreign"]
    return info


# Shell 桌面/任务栏窗口类名：explorer 收窗口、切虚拟桌面、任务栏取焦点时，
# 前台会短暂落在这些窗口上，进程名同样是 explorer.exe
_SHELL_DESKTOP_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd",
                          "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow",
                          "TaskListThumbnailWnd", "MultitaskingViewFrame",
                          "ForegroundStaging", "XamlExplorerHostIslandWindow")


def _fg_is_shell_desktop(info=None):
    """前台是否只是桌面/任务栏（窗口让渡），而不是用户在别的程序里干活。

    与 human 判定分开：human 仍按"前台归属"算，这里只用于窗口守护线程识别
    "explorer 收窗口导致的短暂让渡"，避免把桌面短暂获得前台当成人为切屏处理。
    """
    import ctypes
    info = info if info is not None else _foreground_info()
    if (info.get("exe") or "").lower() != "explorer.exe":
        return False
    hwnd = info.get("hwnd") or 0
    if not hwnd:
        return False
    try:
        buf = ctypes.create_unicode_buffer(256)
        if not ctypes.windll.user32.GetClassNameW(hwnd, buf, 256):
            return False
        return buf.value in _SHELL_DESKTOP_CLASSES
    except Exception:
        return False


def _is_genshin_foreground():
    """判断原神游戏窗口是否当前前台窗口。

    优先按前台窗口的进程 exe 名比对（YuanShen.exe / GenshinImpact.exe），
    避免旧实现按标题判断时"浏览器查原神攻略"被误判成游戏在前台；
    取不到 exe 名时回退标题关键字判断。
    """
    import ctypes
    try:
        user32 = ctypes.windll.user32
        fg = user32.GetForegroundWindow()
        if not fg:
            return False
        exe = (_get_proc_name_by_hwnd(fg) or "").lower()
        if exe:
            return exe in GAME_EXE_NAMES
        return any(k in _get_window_text(fg) for k in ("原神", "YuanShen", "Genshin Impact"))
    except Exception:
        return False


def _fg_is_game_window(hwnd):
    """前台窗口是否「就是该 hwnd」且该窗口确实属于原神游戏进程。

    旧校验只比 GetForegroundWindow() == hwnd：只要标题命中"原神/Genshin Impact"
    的**非游戏窗口**（BetterGI 自己的遮罩/主窗口、启动器残窗）被激活，也算"抢回
    成功"。于是守护线程每 1.2 秒刷一条「已把原神窗口抢回前台」，而游戏其实一直
    在后台（实测 12:13:36–12:13:58 连刷 17 条、期间前台 exe 恒为 bettergi.exe）。
    """
    import ctypes
    try:
        if ctypes.windll.user32.GetForegroundWindow() != hwnd:
            return False
        exe = (_get_proc_name_by_hwnd(hwnd) or "").lower()
        if exe:
            return exe in GAME_EXE_NAMES
        return any(k in _get_window_text(hwnd) for k in ("原神", "YuanShen", "Genshin Impact"))
    except Exception:
        return False


def _genshin_restore_candidates():
    """抢回/置顶/取消最小化 统一使用的窗口候选列表。

    先用 _genshin_hwnds()（已过滤不可见窗口、启动器、缩略残窗），取不到再退回
    裸标题匹配，保证改名/本地化环境的兜底能力。
    """
    try:
        cands = _genshin_hwnds()
    except Exception:
        cands = []
    if cands:
        return cands
    out = []
    game = []
    for hwnd in _walk_top_windows():
        if not any(k in _get_window_text(hwnd) for k in ("原神", "YuanShen", "Genshin Impact")):
            continue
        out.append(hwnd)
        # 兜底路径也优先只留真正属于游戏进程的窗口（最小化时 _genshin_hwnds()
        # 会因尺寸过滤返回空，这里补上按进程名归属的筛选）
        try:
            if (_get_proc_name_by_hwnd(hwnd) or "").lower() in GAME_EXE_NAMES:
                game.append(hwnd)
        except Exception:
            continue
    return game or out


def _pin_genshin_window_topmost(pin=True):
    """把原神窗口设为置顶（TOPMOST）或取消置顶。

    自动化执行期间把游戏窗口置顶，BetterGI 等第三方窗口弹到前台也盖不住游戏画面，
    屏幕截图始终截到游戏内容。执行结束后应调用 pin=False 恢复普通层级。
    """
    import ctypes
    user32 = ctypes.windll.user32
    HWND_TOPMOST = -1
    HWND_NOTOPMOST = -2
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    done = False
    # 候选窗口用 _genshin_restore_candidates()：旧实现遍历全部顶层窗口只取第一个
    # 标题命中的，可能把 BetterGI 自己的窗口置顶，把游戏画面整块盖住（表现为
    # "游戏明明抢回了前台却看不见"）。取消置顶时还要覆盖所有候选窗口。
    for hwnd in _genshin_restore_candidates():
        try:
            user32.SetWindowPos(hwnd, HWND_TOPMOST if pin else HWND_NOTOPMOST,
                                0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            done = True
            if pin:
                return True
        except Exception:
            continue
    return done


def _restore_genshin_window(log_func=None):
    """把原神游戏窗口恢复到前台（绕过 Windows 前台锁定）。

    返回值语义已修正为**真实结果**：抢完后校验 GetForegroundWindow 是否真的是游戏
    窗口，只有真的拿到前台焦点才返回 True。旧实现无条件 return True，调用方据此
    以为焦点已归位，实际焦点仍在 BetterGI，于是日志无限刷
    「当前获取焦点的窗口为: BetterGI，不是原神，暂停」，组就此卡死。
    """
    import ctypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    cur_thread = kernel32.GetCurrentThreadId()
    # 先还原被 minimize_genshin_window 改动过的窗口：样式 + 完整矩形（尺寸），
    # 再还原兜底挪出屏幕的坐标。只还原坐标不还原尺寸，会把 1904x1064 这类
    # 非 16:9 尺寸永久固化，BetterGI 之后所有任务都报分辨率错误。
    for _hwnd in list(_GENSHIN_SNAP.keys()):
        try:
            if user32.IsWindow(_hwnd):
                _gen_restore(_hwnd, log_func=log_func or _game_log)
        except Exception:
            _GENSHIN_SNAP.pop(_hwnd, None)
    for _hwnd, (_x, _y) in list(_GENSHIN_PARK_POS.items()):
        try:
            if user32.IsWindow(_hwnd):
                user32.SetWindowPos(_hwnd, 0, _x, _y, 0, 0, 0x0001 | 0x0004 | 0x0010)
        except Exception:
            pass
    _GENSHIN_PARK_POS.clear()
    for hwnd in _genshin_restore_candidates():
        try:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.2)
            if _fg_is_game_window(hwnd):
                return True
            # 绕过前台锁定：连接前台窗口线程 + 模拟 ALT 键（暗示用户输入）
            fg = user32.GetForegroundWindow()
            attached = False
            if fg and fg != hwnd:
                fg_thread = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_thread))
                if fg_thread.value and fg_thread.value != cur_thread:
                    if user32.AttachThreadInput(cur_thread, fg_thread.value, True):
                        attached = True
            user32.keybd_event(0x12, 0, 0, 0)      # ALT 按下
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            if attached:
                user32.AttachThreadInput(cur_thread, fg_thread.value, False)
            user32.keybd_event(0x12, 0, 0x0002, 0)  # ALT 抬起
            time.sleep(0.12)
            if _fg_is_game_window(hwnd):
                return True
            # 二次尝试：SetForegroundWindow 被前台锁定拒绝时，SwitchToThisWindow
            # 对后台进程抢前台成功率更高
            try:
                user32.SwitchToThisWindow(hwnd, True)
                time.sleep(0.12)
            except Exception:
                pass
            if _fg_is_game_window(hwnd):
                return True
        except Exception:
            continue
    return False


def _probe_genshin_window():
    """探测原神窗口是否处于"可截图"状态，返回 dict（找不到返回 None）。

    字段：hwnd / w / h / size / screen / minimized / visible / has_caption /
    borderless_fullscreen。用于启动调度组前与失败诊断时记录窗口真实状态。
    """
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    GWL_STYLE = -16
    WS_CAPTION = 0x00C00000
    for hwnd in _walk_top_windows():
        if not any(k in _get_window_text(hwnd) for k in ("原神", "YuanShen", "Genshin Impact")):
            continue
        try:
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            style = user32.GetWindowLongW(hwnd, GWL_STYLE) or 0
            sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
            return {
                "hwnd": hwnd, "w": w, "h": h, "size": f"{w}x{h}",
                "screen": f"{sw}x{sh}",
                "minimized": bool(user32.IsIconic(hwnd)),
                "visible": bool(user32.IsWindowVisible(hwnd)),
                "has_caption": bool(style & WS_CAPTION),
                "borderless_fullscreen": bool(w >= sw - 2 and h >= sh - 2
                                              and not (style & WS_CAPTION)),
            }
        except Exception:
            continue
    return None


def _describe_genshin_window():
    """一句话描述游戏窗口状态，便于日志诊断遮罩窗口起不来的原因。"""
    info = _probe_genshin_window()
    if not info:
        return "未找到原神窗口"
    flags = []
    if info["minimized"]:
        flags.append("已最小化")
    if not info["visible"]:
        flags.append("不可见")
    if info["borderless_fullscreen"]:
        flags.append("疑似独占/无边框全屏")
    if info["w"] < 800 or info["h"] < 600:
        flags.append("尺寸过小")
    tag = "，".join(flags) if flags else "正常"
    return f"{info['size']}（屏幕{info['screen']}，{tag}）"


def _ensure_genshin_window_ready(log_func=None):
    """确保原神窗口处于"可被截图"状态，返回 (ok, info)。

    BetterGI 执行调度组前要启动遮罩窗口并持续截取游戏画面；若游戏窗口被最小化、
    或尺寸异常（曾出现 199x34），遮罩窗口不会启动，日志会停在「开始连续执行选中
    配置组」之后一行不出、直接空等到超时。本函数依次做：
    1) 取消最小化（SW_RESTORE）；
    2) 尺寸过小时按 16:9 恢复到可用大小（保证有可用画面）；
    3) 还原被最小化改动过的样式与尺寸，并前置到前台；
    4) 最后校正宽高比——BetterGI 要求严格 16:9，1904x1064 这类被边框挤过的
       尺寸会直接触发「当前游戏分辨率不是16:9」并让一条龙/OCR/合成台全部失效。
    """
    import ctypes
    from ctypes import wintypes
    log = log_func or (lambda *_: None)
    user32 = ctypes.windll.user32
    SWP_NOZORDER = 0x0004
    SWP_SHOWWINDOW = 0x0040
    for hwnd in _walk_top_windows():
        if not any(k in _get_window_text(hwnd) for k in ("原神", "YuanShen", "Genshin Impact")):
            continue
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                time.sleep(0.4)
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            if w < 800 or h < 600:
                # 恢复尺寸必须保持 16:9，否则 BetterGI 仍会拒绝工作
                sw = max(800, user32.GetSystemMetrics(0))
                sh = max(600, user32.GetSystemMetrics(1) - 80)
                w2 = min(sw, int(round(sh * _GEN_ASPECT)))
                h2 = int(round(w2 / _GEN_ASPECT))
                # 位置必须居中，不能写 (0,0)：游戏刚启动时窗口尺寸极小，若就地
                # 在屏幕左上角展开，用户会看到"游戏从左上角闪一下"再跳到正式位置。
                x2 = max(0, (sw - w2) // 2)
                y2 = max(0, (sh - h2) // 2)
                user32.SetWindowPos(hwnd, 0, x2, y2, w2, h2,
                                    SWP_NOZORDER | SWP_SHOWWINDOW)
                time.sleep(0.6)
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                w, h = rect.right - rect.left, rect.bottom - rect.top
                log("warn", f"[游戏窗口] 游戏窗口尺寸过小，已恢复为 宽 {w} 高 {h}")
            _restore_genshin_window(log_func=log)
            time.sleep(0.2)
            # 兜底校验：宽高比必须回到 16:9，否则遮罩窗口/OCR/合成台全线失败
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            fixed = _gen_fix_aspect(hwnd, log_func=log)
            if fixed:
                w, h = fixed
            return True, f"窗口大小 宽 {w} 高 {h}（已切到前台）"
        except Exception:
            continue
    return False, "未找到原神游戏窗口"


_CT_NAME_CN = {
    "ButtonControl": "按钮",
    "ListItemControl": "列表项",
    "TextControl": "文字",
    "EditControl": "输入框",
    "ImageControl": "图片",
    "PaneControl": "面板",
    "GroupControl": "分组",
    "CheckBoxControl": "勾选框",
    "WindowControl": "窗口",
    "MenuControl": "菜单",
    "MenuItemControl": "菜单项",
    "TabItemControl": "标签页",
    "ComboBoxControl": "下拉框",
    "ScrollBarControl": "滚动条",
    "HyperlinkControl": "链接",
    "ProgressBarControl": "进度条",
    "RadioButtonControl": "单选按钮",
    "SeparatorControl": "分隔条",
    "SliderControl": "滑块",
    "SpinnerControl": "数值框",
    "StatusBarControl": "状态栏",
    "TitleBarControl": "标题栏",
    "ToolBarControl": "工具条",
    "ToolTipControl": "提示条",
    "TreeControl": "树形列表框",
    "TreeItemControl": "树形列表项",
    "CustomControl": "自定义控件",
    "DocumentControl": "文档区",
    "HeaderControl": "表头",
    "HeaderItemControl": "表头项",
    "DataGridControl": "表格",
    "DataItemControl": "表格行",
    "TableControl": "表格",
    "SplitButtonControl": "下拉按钮",
    "ThumbControl": "拖动块",
}


def _ct_cn(ct):
    """把界面控件的英文类型名翻成中文，日志里不出现英文类型名。"""
    if not ct:
        return "控件"
    return _CT_NAME_CN.get(str(ct).strip(), "控件")


def _dump_uia_tree_compact(ctrl, log_func, max_depth=3, cur_depth=1):
    """递归 dump UIA 树，每层缩进 2 空格，仅输出 ControlTypeName + Name + BoundingRectangle"""
    if cur_depth > max_depth:
        return
    prefix = "  " * cur_depth
    try:
        ct = ctrl.ControlTypeName
        name = ctrl.Name or ""
        r = ctrl.BoundingRectangle
        log_func(f"{prefix}[{ct}] name='{name}' ({r.left},{r.top}) {r.width()}x{r.height()}")
    except Exception as e:
        log_func(f"{prefix}[?] read error: {e}")
        return
    try:
        for child in ctrl.GetChildren():
            _dump_uia_tree_compact(child, log_func, max_depth, cur_depth + 1)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 纯 UIA 触发辅助（物理点击的替代路径）
# 原则：原有物理点击代码一律原样保留作回落分支 —— UIA 触发成功则跳过，
#        UIA 全部失败才执行原点击逻辑，确保任何一步都能退回旧行为。
# ---------------------------------------------------------------------------


def _uia_ctrl_score(ctrl):
    """候选控件打分：可见 + 有实际面积 + 可用 优先。
    同名控件常带不可见占位残留（BoundingRectangle 全 0），直接用会打空。"""
    score = 0
    try:
        r = ctrl.BoundingRectangle
        if (r.right - r.left) > 0 and (r.bottom - r.top) > 0:
            score += 4
        if ctrl.IsVisible:
            score += 2
        if ctrl.IsEnabled:
            score += 1
    except Exception:
        pass
    return score


def _uia_pick_best(ctrls):
    """从同名候选里挑最可能真实可见的那个"""
    best, best_score = None, -1
    for c in ctrls or []:
        s = _uia_ctrl_score(c)
        if s > best_score:
            best, best_score = c, s
    return best


def _uia_try_invoke(ctrl, log_func=None, desc="", allow_parent=True, max_up=3):
    """用 InvokePattern 触发控件；TextControl 自身不支持时向上找可 Invoke 的父级。
    返回 True=已触发；False=不支持/失败（调用方回落到原物理点击）。"""
    if ctrl is None:
        return False
    cur = ctrl
    levels = (max_up + 1) if allow_parent else 1
    for level in range(levels):
        pat = None
        try:
            pat = cur.GetPattern(auto.PatternId.InvokePattern)
        except Exception:
            pat = None
        if pat is not None:
            try:
                pat.Invoke()
                if log_func:
                    where = "" if level == 0 else f"（点的是它上{level}层的按钮）"
                    log_func(f"  {desc}：已点击{where}")
                return True
            except Exception as e:
                if log_func:
                    log_func(f"  {desc}：点击失败（试到上{level}层）：{e}")
        if not allow_parent:
            break
        try:
            cur = cur.GetParentControl()
        except Exception:
            break
        if cur is None:
            break
    return False


def _uia_try_select(ctrl, log_func=None, desc=""):
    """用 SelectionItemPattern.Select() 选中导航/列表项（替代 control.Click()）"""
    if ctrl is None:
        return False
    try:
        pat = ctrl.GetPattern(auto.PatternId.SelectionItemPattern)
    except Exception:
        pat = None
    if pat is None:
        return False
    try:
        pat.Select()
        time.sleep(0.2)
    except Exception as e:
        if log_func:
            log_func(f"  {desc}：选中失败：{e}")
        return False
    try:
        selected = pat.IsSelected
    except Exception:
        selected = None
    if selected is False:
        if log_func:
            log_func(f"  {desc}：已发出选中指令，但界面没有选中它")
        return False
    if log_func:
        log_func(f"  {desc}：已选中")
    return True


_hutao_update_pending = False  # 胡桃更新弹窗检测标记（_detect_and_dismiss_update_dialog 使用）


def _detect_and_dismiss_update_dialog(win_info, log_func):
    """检测胡桃更新弹窗并通过 UIA 点击「取消」关闭。
    弹窗显示时 WinUI 3 会暴露完整 UIA 树，按钮有明确的 AutomationId。
    返回 True 如果检测到更新弹窗并已关闭，否则 False。"""
    try:
        hwnd = win_info["hwnd"]
        window = auto.ControlFromHandle(hwnd)
    except Exception as e:
        log_func(f"  读取胡桃窗口内容时出错：{e}")
        return False

    # 搜索「取消」按钮（AutomationId=CloseButton）或「确认」按钮（AutomationId=PrimaryButton）
    cancel_btn = None
    primary_btn = None

    try:
        for control, depth in auto.WalkControl(window, maxDepth=12):
            try:
                aid = control.AutomationId
            except Exception:
                continue
            if aid == "CloseButton":
                cancel_btn = control
            elif aid == "PrimaryButton":
                primary_btn = control
            if cancel_btn and primary_btn:
                break
    except Exception as e:
        # WalkControl 遍历偶发 COMError（事件无法调用任何订户），
        # 不能让它把整个签到链路炸掉
        log_func(f"  读取更新弹窗内容时出错：{e}")

    if not cancel_btn and not primary_btn:
        return False

    # 两个按钮同时出现才是更新弹窗（避免误匹配其他对话框的单个按钮）
    if not cancel_btn or not primary_btn:
        return False

    global _hutao_update_pending
    _hutao_update_pending = True
    log_func("  [更新检测] 检测到更新弹窗（确认+取消按钮）")
    log_func("  点击「取消」关闭更新弹窗...")

    try:
        cancel_btn.GetInvokePattern().Invoke()
    except Exception:
        try:
            rect = cancel_btn.BoundingRectangle
            cx = rect.left + rect.width() // 2
            cy = rect.top + rect.height() // 2
            auto.Click(cx, cy)
        except Exception:
            log_func("  没能点到「取消」按钮关闭更新弹窗")
            _hutao_update_pending = False
            return False

    time.sleep(1)
    return True


def _dismiss_confirm_popup(win, log_func):
    """检测胡桃切换账号后的确认弹窗并点击确认按钮关闭"""
    import uiautomation as uia
    try:
        hwnd_ctrl = uia.ControlFromHandle(win["hwnd"])

        def _find_confirm_button(ctrl, depth=0):
            try:
                ct = ctrl.ControlTypeName
                name = ctrl.Name or ""
            except Exception:
                return None
            if depth > 12:
                return None
            if ct == "ButtonControl" and name:
                for kw in ["确认", "确定", "是"]:
                    if kw in name:
                        r = ctrl.BoundingRectangle
                        if r.width() > 20 and r.height() > 10:
                            return ctrl
            for child in ctrl.GetChildren():
                res = _find_confirm_button(child, depth + 1)
                if res:
                    return res
            return None

        # 弹窗是异步出现的：轮询到就立刻处理，不再固定先等 1 秒再只扫一次。
        # 单次全树扫描本身就有几百毫秒，轮询次数收敛为 3 次（合计不超过 ~0.5s 等待）
        btn = None
        for _i in range(3):
            if _i:                       # 首次直接扫，未命中才补等；命中即走
                time.sleep(0.25)
            btn = _find_confirm_button(hwnd_ctrl)
            if btn:
                break
        if btn:
            log_func(f"找到确认按钮「{btn.Name}」，点击关闭弹窗")
            try:
                btn.GetInvokePattern().Invoke()
            except Exception:
                btn.Click()
            time.sleep(0.3)
        # 无弹窗时不打日志：属正常路径，刷「未发现确认弹窗」只会干扰运行日志
    except Exception as e:
        log_func(f"检查弹窗时出错：{e}")


def _click_hutao_account_popup(win, target_name, log_func):
    """在账号弹出列表中查找并点击目标账号"""
    import uiautomation as uia
    if not win:
        log_func("[!] 未找到胡桃窗口，无法打开账号列表")
        return False
    time.sleep(0.1)
    hwnd_ctrl = uia.ControlFromHandle(win["hwnd"])

    def _search_target(ctrl, depth=0):
        try:
            ct = ctrl.ControlTypeName
            name = ctrl.Name or ""
        except Exception:
            return None
        if depth > 15:
            return None
        if ct == "TextControl" and name and target_name in name:
            r = ctrl.BoundingRectangle
            if r.width() > 20:
                parent = ctrl.GetParentControl()
                if parent:
                    try:
                        pct = parent.ControlTypeName
                        pr = parent.BoundingRectangle
                        if pr.width() > 30 and pr.height() > 20:
                            return parent
                    except Exception:
                        pass
                return ctrl
        try:
            for child in ctrl.GetChildren():
                res = _search_target(child, depth + 1)
                if res:
                    return res
        except Exception:
            pass
        return None

    # 弹出列表同样是懒渲染，但它是本地数据、铺开很快：直接进轮询，
    # 最多约 3 秒（15 × 0.2s），不再先写死等 2 秒再慢慢找。
    target = None
    for _try in range(15):
        try:
            hwnd_ctrl = uia.ControlFromHandle(win["hwnd"])
        except Exception:
            pass
        target = _search_target(hwnd_ctrl)
        if target:
            break
        time.sleep(0.2)
    if not target:
        log_func(f"[!] 未在列表中找到「{target_name}」")
        return False
    # 纯 UIA 触发：优先 InvokePattern，其次 SelectionItemPattern.Select，
    # 两者都不可用时直接放弃（不再做物理点击兜底）。
    triggered = False
    try:
        pat = target.GetInvokePattern()
    except Exception:
        pat = None
    if pat is not None:
        try:
            pat.Invoke()
            triggered = True
        except Exception as e:
            log_func(f"  点击目标账号失败：{e}")
    if not triggered:
        try:
            sel = target.GetSelectionItemPattern()
        except Exception:
            sel = None
        if sel is not None:
            try:
                sel.Select()
                triggered = True
            except Exception as e:
                log_func(f"  选中目标账号失败：{e}")
    if not triggered:
        log_func(f"[!] 没能点中「{target_name}」，跳过")
        return False
    # 点完账号切换后不再做确认弹窗扫描/全树复查：给界面 0.3 秒响应，直接返回，
    # 由调用方的收起动作（ESC）紧跟执行。
    time.sleep(0.3)
    return True


def _hutao_list_text_count(hwnd_ctrl, depth=0):
    """统计窗口内「像列表项」的文本控件数量，仅用于弹层收起前后的对比。

    不做绝对数量判断（页面内容会干扰），只看收起动作前后是否下降：
    账号列表弹层开着时列表项会把计数抬高，收起后应明显下降。
    """
    if not hwnd_ctrl or depth > 12:
        return 0
    cnt = 0
    try:
        children = hwnd_ctrl.GetChildren()
    except Exception:
        return 0
    for ch in children:
        try:
            ct = ch.ControlTypeName
            nm = (ch.Name or "").strip()
        except Exception:
            continue
        if ct == "TextControl" and 2 <= len(nm) <= 24 and "\n" not in nm:
            try:
                r = ch.BoundingRectangle
                if r.width() > 20 and r.height() > 10:
                    cnt += 1
            except Exception:
                pass
        cnt += _hutao_list_text_count(ch, depth + 1)
    return cnt


def _hutao_popup_open(win_or_ctrl):
    """判断胡桃「用户 / 账号切换」弹层是否还开着。

    实测该弹层在 UIA 中表现为可见的 PaneControl，Name ==「主机弹出窗口」；
    比「列表项文本计数」稳定得多（页面切换会让文本数量大起大落，旧判据常误判）。
    入参可以是窗口 dict（含 hwnd）、hwnd 整数，或已有的 uia 控件。
    """
    try:
        import uiautomation as _uia
    except Exception:
        return False

    ctrl = win_or_ctrl
    if isinstance(win_or_ctrl, dict):
        hwnd = win_or_ctrl.get("hwnd")
        if not hwnd:
            return False
        try:
            ctrl = _uia.ControlFromHandle(int(hwnd))
        except Exception:
            return False
    elif isinstance(win_or_ctrl, int):
        try:
            ctrl = _uia.ControlFromHandle(int(win_or_ctrl))
        except Exception:
            return False
    if ctrl is None:
        return False

    def _walk(node, depth):
        if depth > 16:
            return False
        try:
            children = node.GetChildren()
        except Exception:
            return False
        for ch in children:
            try:
                if ch.ControlTypeName == "PaneControl" and (ch.Name or "").strip() == "主机弹出窗口":
                    try:
                        if ch.IsOffscreen:
                            pass
                        else:
                            r = ch.BoundingRectangle
                            if r.width() > 50 and r.height() > 50:
                                return True
                    except Exception:
                        return True
            except Exception:
                pass
            if _walk(ch, depth + 1):
                return True
        return False

    try:
        return _walk(ctrl, 0)
    except Exception:
        return False


def _hutao_post_escape(win, log_func=None, win_ctrl=None, tries=3):
    """用「真实键盘 ESC」收起胡桃弹层（含账号 / 用户切换 Flyout）。

    实测结论（2026-11-13 探针）：
      - PostMessage 投递 WM_KEYDOWN(VK_ESCAPE) 无论打到主窗口还是
        InputSiteWindowClass 子窗口，都收不起 WinUI3 Flyout（键盘状态不在
        输入队列里，控件不认为发生了真实按键）；
      - 而「ShowWindow(SW_RESTORE) + SetForegroundWindow + keybd_event」
        等同于人工按 ESC，弹层立即收起。
    因此这里改为真实按键方式，并用 _hutao_popup_open 校验是否真的关掉，
    未关掉则重试；全程不移动鼠标、不做物理点击。

    返回 True 表示（关闭后或本就没开）弹层已不在。
    """
    log = log_func or (lambda *_a, **_k: None)
    try:
        import ctypes
        import uiautomation as _uia
        up = ctypes.windll.user32
        hwnd = win.get("hwnd") if isinstance(win, dict) else win
        if not hwnd:
            return False
        hwnd = int(hwnd)
        VK_ESCAPE = 0x1B
        SW_RESTORE = 9

        node = win_ctrl
        if node is None:
            try:
                node = _uia.ControlFromHandle(hwnd)
            except Exception:
                node = None
        if not _hutao_popup_open(node if node is not None else hwnd):
            return True  # 弹层本来就没开，无需按 ESC

        try:
            up.ShowWindow(hwnd, SW_RESTORE)
        except Exception:
            pass
        try:
            up.SetForegroundWindow(hwnd)
        except Exception:
            pass
        time.sleep(0.15)

        for i in range(max(1, int(tries))):
            up.keybd_event(VK_ESCAPE, 0x01, 0, 0)
            time.sleep(0.03)
            up.keybd_event(VK_ESCAPE, 0x01, 2, 0)  # KEYEVENTF_KEYUP
            time.sleep(0.35)
            try:
                node = _uia.ControlFromHandle(hwnd)
            except Exception:
                node = None
            if not _hutao_popup_open(node if node is not None else hwnd):
                log(f"  按 Esc 键把弹层收起来了（第 {i + 1} 次按键）")
                return True
        log("  [!] 按了 Esc 键，弹层还在")
        return False
    except Exception as e:
        try:
            log(f"  [!] 按 Esc 键收起弹层时出错：{e}")
        except Exception:
            pass
        return False


def _hutao_close_popup_and_blur(win, log_func=None, hwnd_ctrl=None, do_confirm=True,
                                fast=False):
    """切换账号后收掉账号列表弹层并取消聚焦（UIA 优先，物理点击仅兜底）。

    与启动链路、签到链路共用同一套动作，避免两处行为不一致：
      1) 纯 UIA 关确认弹窗（名称含「确认/确定」的按钮 Invoke）；
      2) 真实键盘 ESC（窗口恢复 + 置前 + keybd_event）收起 Flyout，按键后
         用 _hutao_popup_open 校验是否真的关掉，未关掉重试；
      3) ESC 未能收起才回落原行为：物理点击窗口空白处。

    do_confirm=False 用于「紧接 _click_hutao_account_popup 之后」的场景：
    那里刚做过一次确认弹窗检测，再全树扫一遍纯属浪费（一次全树 walk
    通常要几百毫秒）。

    「是否收起」用 _hutao_popup_open（可见的「主机弹出窗口」Pane）判定，
    不再用列表项文本计数——后者会被页面切换干扰，误判严重。
    """
    log = log_func or (lambda *_a, **_k: None)
    if not win:
        return False

    try:
        import uiautomation as uia
    except Exception:
        return False

    # fast=True：点完账号切换后直接收起，不做确认弹窗扫描。
    # 收起方式：真实键盘 ESC（窗口恢复+置前+keybd_event），实测能立刻关掉
    # WinUI3 Flyout；PostMessage 版本无效。仅在 ESC 未确认收起时才点空白处兜底。
    if fast:
        if _hutao_post_escape(win, log, hwnd_ctrl, tries=2):
            return True
        try:
            rect = (hwnd_ctrl or uia.ControlFromHandle(win["hwnd"])).BoundingRectangle
            cx = rect.left + int(rect.width() * 0.7)
            cy = rect.top + int(rect.height() * 0.5)
            log("  [兜底] Esc 键没能收起弹层，改点窗口空白处让它失去焦点")
            uia.Click(cx, cy)
        except Exception as e:
            log(f"  [!] 兜底点击失败：{e}")
        time.sleep(0.2)
        return True

    # 1) 确认弹窗（纯 UIA Invoke）
    if do_confirm:
        try:
            _dismiss_confirm_popup(win, log)
        except Exception as e:
            log(f"  检查确认弹窗时出错：{e}")
        time.sleep(0.3)

    # 2) 真实键盘 ESC 收起 Flyout（内置「弹层是否已关」校验）
    if _hutao_post_escape(win, log, hwnd_ctrl, tries=3):
        return True

    # 3) 兜底：物理点击窗口空白处取消聚焦（原行为）
    try:
        rect = (hwnd_ctrl or uia.ControlFromHandle(win["hwnd"])).BoundingRectangle
        cx = rect.left + int(rect.width() * 0.7)
        cy = rect.top + int(rect.height() * 0.5)
        log("  [兜底] 不确定弹层收没收起，先点窗口空白处让它失去焦点")
        uia.Click(cx, cy)
        time.sleep(0.3)
        return True
    except Exception as e:
        log(f"  [!] 取消聚焦失败：{e}")
        return False


def _bettergi_user_dir(cfg=None):
    """推导 BetterGI User 用户数据目录（含 config.json / ScriptGroup / OneDragon 那层）。

    兼容 bettergi/config 的两种填写口径：历史手动填写的是 <User>\\config.json（文件），
    「一键自动识别路径」（_probe_bettergi_config_dir）写入的是 <User> 目录本身；
    旧版布局还可能填 <安装目录>\\config 或整个安装目录。三种都要认，否则调度组
    （discover_scheduler_groups 扫 <User>\\ScriptGroup\\*.json）一条都读不到。

    全部推导失败时按 BetterGI 各版本默认布局兜底探测（安装目录、我的文档、
    %APPDATA%、%LOCALAPPDATA%），只认带用户数据特征文件的目录，不误认空目录。
    """
    cfg = cfg if cfg is not None else load_config()
    bg = (cfg.get("bettergi") or {}) if isinstance(cfg, dict) else {}
    config_path = str(bg.get("config") or "").strip()
    exe = str(bg.get("exe") or "").strip()

    def _is_user_dir(d):
        """目录是否是 BetterGI User 数据层：命中任一特征即认定。"""
        if not d or not os.path.isdir(d):
            return False
        for mark in ("config.json", "ScriptGroup", "OneDragon"):
            if os.path.exists(os.path.join(d, mark)):
                return True
        return False

    def _resolve(p):
        """把填写路径（文件 / User 目录 / 安装目录 / 旧版 config 目录）解析成 User 目录。"""
        if not p:
            return ""
        # 资源管理器「复制文件地址」会带上双引号，直接 abspath 会拼出非法路径，
        # 表现为「明明填了路径却一个调度组 / 一条龙配置都读不到」，这里先剥掉。
        p = str(p).strip().strip('"').strip("'").strip()
        if not p:
            return ""
        try:
            ap = os.path.abspath(p)
        except Exception:
            return ""
        if os.path.isfile(ap):
            d = os.path.dirname(ap)
            return d if _is_user_dir(d) else ""
        if _is_user_dir(ap):
            return ap
        # 目录但本身不是 User 层：向下探 User / config（旧版布局），向上探一级（exe 同级布局）
        cands = [os.path.join(ap, "User"), os.path.join(ap, "config"),
                 os.path.join(ap, "BetterGI", "User"),
                 os.path.join(os.path.dirname(ap), "User")]
        for cand in cands:
            if _is_user_dir(cand):
                return os.path.abspath(cand)
        # 填的是 User 的子目录（ScriptGroup / OneDragon / Logs 等常见误选）：
        # 逐级向上回溯，命中 User 层就认，避免「路径填到了子文件夹」直接读空。
        cur = ap
        for _ in range(4):
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            if _is_user_dir(parent):
                return os.path.abspath(parent)
            cur = parent
        return ""

    hit = _resolve(config_path)
    if hit:
        return hit
    if exe:
        try:
            hit = _resolve(os.path.dirname(os.path.abspath(exe)))
        except Exception:
            hit = ""
        if hit:
            return hit
    # 兜底：BetterGI 各版本默认布局（便携版 exe 同级 User / 安装版放我的文档或 AppData）
    home = os.environ.get("USERPROFILE", "")
    cands = []
    for env in ("APPDATA", "LOCALAPPDATA"):
        v = os.environ.get(env, "")
        if v:
            cands.extend([os.path.join(v, "BetterGI", "User"),
                          os.path.join(v, "BetterGI")])
    if home:
        cands.extend([os.path.join(home, "Documents", "BetterGI", "User"),
                      os.path.join(home, "Documents", "BetterGI"),
                      os.path.join(home, "BetterGI", "User")])
    for cand in cands:
        if _is_user_dir(cand):
            return os.path.abspath(cand)
    return ""


def bettergi_config_path(cfg=None):
    """BetterGI 全局配置 User/config.json 的绝对路径；不存在返回空串。

    与 OneDragon/<配置名>.json 是两套文件：自动秘境的领奖树脂设定、分解圣遗物
    星级、奖励识别、培养计划刷取设置、冒险者协会领奖队伍等，在 BetterGI 里属于
    AllConfig（User/config.json）下的 autoDomainConfig / autoArtifactSalvageConfig
    段；一条龙配置文件（OneDragonFlowConfig）根本没有这些属性。写错文件时
    BetterGI 反序列化会静默丢弃，界面上就表现为「我们这边配了、BetterGI 里是空的」。
    """
    user_dir = _bettergi_user_dir(cfg)
    if not user_dir:
        return ""
    p = os.path.join(user_dir, "config.json")
    return p if os.path.isfile(p) else ""


def write_bgi_config_sections(patch, cfg=None, log_func=None):
    """按段合并写回 BetterGI User/config.json，只覆盖 patch 里点名的字段。

    patch 形如 {"autoDomainConfig": {"specifyResinUse": True}, ...}。
    只写目标文件里已存在的段与字段，绝不新建段/键（BetterGI 结构以它自己为准）。
    返回 (ok, old, err)：old 与 patch 同构、值为写前原值（缺键记 None），供快照还原。
    """
    import shutil as _shutil
    _lg = log_func or (lambda *_: None)
    if not patch:
        return True, {}, ""
    p = bettergi_config_path(cfg)
    if not p:
        return False, {}, "未找到 BetterGI User/config.json"
    try:
        with open(p, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as e:
        return False, {}, f"读取失败：{e}"
    if not isinstance(data, dict):
        return False, {}, "配置内容不是有效对象"
    old = {}
    changed = False
    for sect, fields in patch.items():
        if not isinstance(fields, dict) or not fields:
            continue
        node = data.get(sect)
        if not isinstance(node, dict):
            _lg(f"[便签] BetterGI 配置里没有 {sect} 段，跳过 {len(fields)} 个字段")
            continue
        for fld, val in fields.items():
            # 界面层沿用 C# 属性名（大驼峰），配置里是小驼峰，这里做一次归一，
            # 再退一步做大小写不敏感匹配，避免因写法差异把整段配置写不进去。
            real = fld
            if real not in node:
                _low = str(real)[:1].lower() + str(real)[1:]
                if _low in node:
                    real = _low
                else:
                    _hit = {str(x).lower(): x for x in node}.get(str(fld).lower())
                    if _hit is not None:
                        real = _hit
            if real not in node:
                _lg(f"[便签] BetterGI 配置里没有 {sect}.{fld}，跳过")
                continue
            cur = node.get(real)
            ok, v = _od_value_like(cur, val)
            if not ok:
                _lg(f"[便签] {sect}.{real} 的界面值 {val!r} 与配置类型不符，跳过")
                continue
            if cur == v:
                continue
            old.setdefault(sect, {})[real] = cur
            node[real] = v
            changed = True
            _lg(f"[便签] 写入 BetterGI 配置 {sect}.{real} = {v}")
    if not changed:
        return True, {}, ""
    bak = p + ".autobak_note"
    try:
        if not os.path.isfile(bak):
            _shutil.copy2(p, bak)
    except Exception:
        pass
    if not _save_json_safe(p, data, backup=False):
        return False, {}, "写回失败：写盘异常，详见 config_errors.log"
    _lg(f"[便签] 已写入 BetterGI 全局配置：{p}")
    return True, old, ""


def _bettergi_log_dir(cfg=None):
    """推导 BetterGI 运行日志目录：优先安装目录/Log，其次 User/Logs、%TEMP%\\BetterGI；
    目录未创建时返回默认候选，BetterGI 启动后自动生成，避免监视空转。"""
    cfg = cfg if cfg is not None else load_config()
    gi_exe = (cfg.get("bettergi") or {}).get("exe", "")
    if gi_exe:
        cand = os.path.join(os.path.dirname(gi_exe), "Log")
        if os.path.isdir(cand):
            return cand
    user_dir = _bettergi_user_dir(cfg)
    if user_dir:
        cand = os.path.join(user_dir, "Logs")
        if os.path.isdir(cand):
            return cand
    temp_bg = os.path.join(os.environ.get("TEMP", ""), "BetterGI")
    if os.path.isdir(temp_bg):
        return temp_bg
    if gi_exe:
        return os.path.join(os.path.dirname(gi_exe), "Log")
    if user_dir:
        return os.path.join(user_dir, "Logs")
    return ""


def discover_scheduler_groups(cfg=None):
    """扫描 BetterGI User/ScriptGroup 下 *.json 取调度组名（对齐老版）。

    字段口径按 BetterGI 版本差异依次兜底：Name / name → 正则提取 → 文件名，
    避免某个版本换了字段名就整列表读空（表现为下拉框没数据）。
    """
    user_dir = _bettergi_user_dir(cfg)
    if not user_dir:
        return []
    groups = []
    files = sorted(_glob.glob(os.path.join(user_dir, "ScriptGroup", "*.json")))
    if not files:
        # 少数版本把调度组放在子目录里
        files = sorted(_glob.glob(os.path.join(user_dir, "ScriptGroup", "*", "*.json")))
    for p in files:
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        name = ""
        if isinstance(data, dict):
            name = data.get("Name") or data.get("name") or ""
            if not name and "name" in str(data)[:200]:
                m = _re.search(r'"name"\s*:\s*"([^"]+)"', json.dumps(data, ensure_ascii=False))
                if m:
                    name = m.group(1)
        if not name:
            # 兜底：BetterGI 里调度组文件名通常就是组名
            name = os.path.splitext(os.path.basename(p))[0]
        if name:
            groups.append(str(name))
    return groups


def discover_onedragon_configs(cfg=None):
    """扫描 BetterGI User/OneDragon/*.json 取一条龙配置名。"""
    user_dir = _bettergi_user_dir(cfg)
    if not user_dir:
        return []
    names = []
    for p in sorted(_glob.glob(os.path.join(user_dir, "OneDragon", "*.json"))):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if isinstance(data, dict):
            n = data.get("Name") or data.get("name") or ""
            if n:
                names.append(str(n))
    return names


def account_onedragon_map(cfg=None):
    """账号名 -> 它使用的一条龙配置名（优先 bettergi_group，其次 config_name，最后账号名）。"""
    try:
        c = cfg if isinstance(cfg, dict) else load_config()
    except Exception:
        c = {}
    m = {}
    for a in (c.get("accounts") or []):
        if not isinstance(a, dict):
            continue
        nm = str(a.get("name") or "").strip()
        if not nm:
            continue
        cn = str(a.get("bettergi_group") or "").strip() \
            or str(a.get("config_name") or "").strip() or nm
        m[nm] = cn
    return m


def discover_onedragon_tasks(cfg=None):
    """扫描 BetterGI 一条龙配置，汇总「任务 → 使用它的账号」。

    一条龙配置（User/OneDragon/<配置名>.json）里 TaskDefinitions{uuid: 任务名}、
    TaskEnabledList{uuid: bool}。配置 ≠ 账号：真实账号在 config.json 的 accounts
    里，靠 bettergi_group / config_name 指向自己使用的那份一条龙配置，多个账号可
    共用同一份配置（如「测试」被小号、大号、柳如烟共用）。因此这里把配置翻译成
    账号名，输出的就是「自动化任务 → 跑在哪些账号上」。
    返回 [{"label": 任务名, "accounts": [启用该任务的账号], "off": [未启用账号]}]，
    顺序优先按配置里 TaskOrder 的顺序。
    """
    out = []
    idx = {}
    user_dir = _bettergi_user_dir(cfg)
    if not user_dir:
        return out
    acc_map = account_onedragon_map(cfg)
    conf2acc = {}
    for acc_name, conf_name in acc_map.items():
        conf2acc.setdefault(conf_name, []).append(acc_name)
    for p in sorted(_glob.glob(os.path.join(user_dir, "OneDragon", "*.json"))):
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        conf = str(data.get("Name")
                   or os.path.splitext(os.path.basename(p))[0]).strip()
        owners = conf2acc.get(conf) or ([conf] if conf else [])
        defs = data.get("TaskDefinitions") or {}
        enabled = data.get("TaskEnabledList") or {}
        if not isinstance(defs, dict):
            continue
        order = [str(u) for u in (data.get("TaskOrder") or [])]
        uids = order + [u for u in defs.keys() if u not in order]
        for u in uids:
            name = defs.get(u)
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()
            it = idx.get(name)
            if it is None:
                it = {"label": name, "accounts": [], "off": []}
                idx[name] = it
                out.append(it)
            bucket = it["accounts"] if bool(enabled.get(u, False)) else it["off"]
            for acc in owners:
                if acc and acc not in bucket:
                    bucket.append(acc)
    return out


# ============================================================
# 智能便签 → BetterGI 一条龙真实配置执行链
# 七分区零散配置映射到 OneDragon/<账号>.json 少数字段：
#   应用前备份涉及字段原值快照，任务结束后按快照回写恢复，
#   其余结构（TaskOrder/Name/NextTaskId/TaskDefinitions 等）一律保留。
# ============================================================

_SMART_NOTE_TASK_KEYWORDS = {
    # 分区 -> 需要在 TaskEnabledList 启用的任务名关键词（遍历 TaskDefinitions 匹配）
    "blessed":    ["自动秘境"],
    "material":   ["自动秘境"],
    "leyline":    ["自动地脉花"],
    "realm":      ["尘歌壶"],
    # abyss 两个关键词：「幽境危战」为官方叫法；「幽战危境」为兼容历史误写而保留，
    # 部分用户按旧误写自建了任务名（如「自动幽战危境（大号）」），本表按
    # 「任务名包含关键词」匹配，删掉旧写法会导致这些既有配置漏命中，故不许删。
    "abyss":      ["幽境危战", "幽战危境"],
}

# 支持「默认 / 自行配置」双模式的分区：默认 = 便签洞天宝钱收满时下发到 BetterGI
# 一条龙（勾尘歌壶任务 + 写进壶方式与购买选择）；自行配置 = 一条龙启动前先跑本地
# 调度组、一条龙一律不碰。
# 只有洞天宝钱有模式划分：参量质变仪与励行修远没有模式开关，一律走调度组，
# 触发条件由便签数值决定（见 note_numeric_state）。
_NOTE_PART_DUAL_MODE = ("realm",)


def _note_part_is_custom(secp):
    """分区是否为「自行配置」模式（大小写/空白容错，缺省视为默认）。"""
    if not isinstance(secp, dict):
        return False
    return str(secp.get("mode") or "默认").strip() == "自行配置"

# 分区 -> 智能便签面板开关名（中文），闸门用；与 main.py SmartNoteAccItem.NOTE_SWITCHES 对齐
_NOTE_PART_SWITCH = {
    "abyss":      "幽境危战",
    "blessed":    "祝圣移涌",
    "material":   "盛材移涌",
    "leyline":    "地脉移涌",
    "realm":      "洞天宝钱",
    "parametric": "参量质变仪",
    "diligence":  "励行修远",
}

# 活动类分区 -> 当期活动名核心词（只放稳定核心词，不带会变的期数/后缀；
# 匹配方式为「活动名包含核心词」，活动轮换改名后仍能命中）
_SMART_NOTE_ACTIVITY_KEYWORDS = {
    # 同上：「幽战危境」仅为兼容历史误写的自建任务名/旧活动名而保留，勿删。
    "abyss":    ["幽境危战", "幽战危境", "紊乱"],
    "blessed":  ["祝圣移涌"],
    "leyline":  ["地脉移涌"],
    "material": ["盛材移涌"],
}


def _note_flag_on(flags, part):
    """分区对应开关是否为开；flags 为 None/非法时不做闸门（保持旧行为）。"""
    if not isinstance(flags, dict):
        return True
    for key in (_NOTE_PART_SWITCH.get(part) or part, part):
        if key in flags:
            return bool(flags.get(key))
    return True


# ── 智能便签：三分区的便签数值触发 ─────────────────────────────────────
# 洞天宝钱 / 参量质变仪 / 励行修远 不看活动日历、也不看手动日期时间，只看米游社
# 便签里的实时数值（mihoyo_notes._structure 产出的结构）：
#   realm       home_coin.current >= home_coin.max   收满（1800 或 2400）
#   parametric  transformer.ready                    冷却完成（未完成时带倒计时）
#   diligence   week_active.current >= week_active.total   本周 5/5
# 去重钥匙：洞天宝钱/质变仪按自然日，励行修远按 ISO 周（一条龙跑完进度才 +1，
# 一周只需补一次），钥匙进 _note_locks_of 那套时段锁，一天/一周只执行一次。
_NOTE_NUMERIC_PARTS = ("realm", "parametric", "diligence")


def _note_day_key():
    return datetime.now().strftime("%Y-%m-%d")


def _note_week_key(ts=None):
    if ts is None:
        return datetime.now().strftime("%G-W%V")
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%G-W%V")
    except Exception:
        return datetime.now().strftime("%G-W%V")


def _note_num(x):
    try:
        return float(str(x).strip())
    except Exception:
        return None


def note_numeric_state(part, note):
    """按便签数值判定分区是否达到触发条件：返回 (ready, reason, key)。

    note 为 mihoyo_notes 解析后的结构；取不到对应段时 ready=False、key 为空
    （不写锁，宁可下次多判一次也不锁死）。
    """
    n = note if isinstance(note, dict) else {}
    if part == "realm":
        hc = n.get("home_coin") if isinstance(n.get("home_coin"), dict) else {}
        cur, mx = _note_num(hc.get("current")), _note_num(hc.get("max"))
        if cur is None or mx is None or mx <= 0:
            return False, "便签里没有洞天宝钱数据", ""
        if cur >= mx:
            return True, f"洞天宝钱已收满（{int(cur)}/{int(mx)}）", \
                f"realm|{_note_day_key()}"
        return False, f"洞天宝钱未收满（{int(cur)}/{int(mx)}）", \
            f"realm|{_note_day_key()}"
    if part == "parametric":
        tf = n.get("transformer") if isinstance(n.get("transformer"), dict) else {}
        if not tf:
            return False, "便签里没有参量质变仪数据", ""
        if tf.get("ready") is True:
            return True, "参量质变仪冷却已完成", \
                f"parametric|{_note_day_key()}"
        rec = str(tf.get("recovery") or "").strip()
        return False, (f"参量质变仪冷却中（{rec}）" if rec
                       else "参量质变仪冷却中"), ""
    if part == "diligence":
        wa = n.get("week_active") if isinstance(n.get("week_active"), dict) else {}
        cur, total = _note_num(wa.get("current")), _note_num(wa.get("total"))
        if cur is None or total is None or total <= 0:
            return False, "便签里没有励行修远进度数据", ""
        if cur >= total:
            return True, f"励行修远本周进度已满（{int(cur)}/{int(total)}）", \
                f"diligence|{_note_week_key()}"
        return False, f"励行修远本周进度 {int(cur)}/{int(total)}", \
            f"diligence|{_note_week_key()}"
    return False, "该分区不按便签数值触发", ""


def note_numeric_ready(part, note):
    """便捷判定：该分区便签数值是否已到触发条件。"""
    return bool(note_numeric_state(part, note)[0])


# ── 智能便签：便签数据的每日缓存 ───────────────────────────────────────
# 便签一天只取一次：米游社接口有频率限制，且励行修远要等一条龙跑完进度才 +1，
# 必须在一条龙结束后取。缓存落 note_config.json 的 note_cache 段：
# {账号: {"date": "YYYY-MM-DD", "ts": 时间戳, "data": 便签结构}}，跨日自动失效。
def note_cache_get(account_name, date_key=None):
    """取该账号当天的便签缓存；没缓存或已跨日返回 None。"""
    acc = str(account_name or "").strip()
    if not acc:
        return None
    data = load_note_config() or {}
    cache = data.get("note_cache") if isinstance(data.get("note_cache"), dict) else {}
    row = cache.get(acc) if isinstance(cache.get(acc), dict) else {}
    if str(row.get("date") or "") != (date_key or _note_day_key()):
        return None
    note = row.get("data")
    return note if isinstance(note, dict) else None


def note_cache_set(account_name, note, date_key=None):
    """写入该账号当天的便签缓存（读-合并-写，不动其它段）。"""
    acc = str(account_name or "").strip()
    if not acc or not isinstance(note, dict):
        return False
    data = load_note_config() or {}
    cache = data.get("note_cache") if isinstance(data.get("note_cache"), dict) else {}
    cache[acc] = {"date": date_key or _note_day_key(),
                  "ts": time.time(), "data": note}
    data["note_cache"] = cache
    try:
        _save_json_safe(NOTE_CONFIG_PATH, data)
        return True
    except Exception:
        return False


def _resolve_login_acc(alias, accs=None):
    """把「账号名 / 米游社昵称 / ltuid」解析成某个已登录的米游社账号 dict。

    智能便签面板的绑定值写的是米游社昵称（cookies["_profile_name"]），而后端
    NotesPoller.list_accounts() 的 name 取的是 cookies["_display_name"]（历史
    登录可能只是「米游社+尾号」占位名）。只按 name 比对会把绑定值判成不存在，
    多账号时取错号或直接报「未找到对应的米游社登录账号」。

    这里统一按账号自有标识（name / ltuid / _profile_name / _display_name /
    nickname / mihoyo_name）比对；同名歧义（多个账号共有同一别名）时返回 None，
    宁可不命中也不猜。找不到返回 None。
    """
    want = str(alias or "").strip()
    if not want:
        return None
    if accs is None:
        try:
            accs = list_accounts() or []
        except Exception:
            accs = []
    hit = None
    for a in accs:
        if not isinstance(a, dict):
            continue
        ck = a.get("cookies") if isinstance(a.get("cookies"), dict) else {}
        own = set()
        for x in (a.get("name"), a.get("ltuid"),
                  ck.get("_profile_name"), ck.get("_display_name"),
                  ck.get("nickname"), ck.get("mihoyo_name")):
            x = str(x or "").strip()
            if x:
                own.add(x)
        if want in own:
            if hit is not None and hit is not a:
                return None
            hit = a
    return hit


def fetch_note_for_account(account_name, log_func=None, use_cache=True):
    """取该账号的便签结构（优先用当日缓存）。返回 (note, err)。"""
    acc = str(account_name or "").strip()
    if not acc:
        return None, "账号名为空"
    if use_cache:
        cached = note_cache_get(acc)
        if cached:
            return cached, ""
    try:
        bind = _note_bind_of(acc) or ""
    except Exception:
        bind = ""
    try:
        rows = _poller().fetch_all() or []
    except Exception as e:
        return None, f"便签获取失败：{e}"
    want = {acc, str(bind).strip()} - {""}
    # 绑定值可能是米游社昵称、面板账号名或 ltuid，而便签行的 name 取的是
    # cookies["_display_name"]（历史登录可能只是「米游社+尾号」占位名），
    # 只比 name 会永远比不中，退化成「只有一个账号时免绑定」的兜底：
    # 多账号一上线就会取错账号或直接报「未找到对应的米游社登录账号」。
    # 这里先把绑定值解析成登录账号的 ltuid，再按 ltuid 精确命中一次。
    want_lt = set()
    try:
        _accs = list_accounts() or []
    except Exception:
        _accs = []
    for _alias in want:
        _a = _resolve_login_acc(_alias, _accs)
        if isinstance(_a, dict):
            _lt = str(_a.get("ltuid") or "").strip()
            if _lt:
                want_lt.add(_lt)
    hit = None
    # 绑定值唯一归属到一个登录账号时按 ltuid 命中（该行 name 可能是占位名）
    if len(want_lt) == 1:
        _lt = next(iter(want_lt))
        for r in rows:
            if isinstance(r, dict) and str(r.get("ltuid") or "").strip() == _lt:
                hit = r
                break
    if hit is None:
        for r in rows:
            if isinstance(r, dict) and str(r.get("name") or "").strip() in want:
                hit = r
                break
    if hit is None:
        # 没绑定或名称对不上：只有一个米游社账号时直接用它（单号用户免绑定）
        oks = [r for r in rows if isinstance(r, dict) and r.get("ok")]
        if len(oks) == 1:
            hit = oks[0]
        else:
            return None, "未找到对应的米游社登录账号（请先在账号里绑定米游社账号）"
    if not hit.get("ok"):
        return None, f"便签获取失败：{hit.get('error') or '未知原因'}"
    note = hit.get("note")
    if not isinstance(note, dict):
        return None, "便签返回结构异常"
    note_cache_set(acc, note)
    if log_func:
        log_func(f"[便签] 账号「{acc}」便签已刷新并写入当日缓存")
    return note, ""


def note_groups_for_phase(account_name, config_name, phase, cfg=None):
    """该阶段要执行的调度组 [(分区, 组名)]。

    before = 一条龙启动前：洞天宝钱（仅自行配置模式）→ 参量质变仪；
    after  = 一条龙结束后：励行修远（跑完一条龙进度才 +1）。
    """
    want = ("realm", "parametric") if phase == "before" else ("diligence",)
    try:
        sec = _note_section_cfg(account_name, config_name, cfg) or {}
    except Exception:
        sec = {}
    flags = _note_flags_of(account_name)
    out = []
    for part in want:
        if not _note_flag_on(flags, part):
            continue
        sp = sec.get(part) if isinstance(sec.get(part), dict) else {}
        # 洞天宝钱默认模式是在一条龙里找尘歌壶任务打开，不跑调度组；只有自行配置
        # 模式才在一条龙前跑调度组。质变仪与修远只有调度组，无此判断。
        if part == "realm" and not _note_part_is_custom(sp):
            continue
        g = str(sp.get("group") or "").strip()
        # 占位值「未配置」只是界面空态提示，绝不能当成真实调度组去执行
        if g and g not in ("未配置", "（未配置）", "(未配置)"):
            out.append((part, g))
    return out


def run_note_groups(account_name, config_name, phase, gi_exe,
                    genshin_proc="YuanShen.exe", cfg=None, log_func=None,
                    timeout_sec=600, stop_event=None):
    """按便签数值在一条龙前/后执行调度组，返回 [(分区, 组名, 是否完成)]。

    数值不满足条件就跳过该组（例如质变仪还在冷却、修远本周没到 5/5）；
    任何异常只记日志、不中断账号流程——调度组是补充动作，不能拖垮一条龙。
    """
    def _lg(m, lv="info"):
        if log_func:
            try:
                log_func(lv, m)
            except Exception:
                pass

    try:
        pairs = note_groups_for_phase(account_name, config_name, phase, cfg)
    except Exception as e:
        _lg(f"[便签] 调度组计划生成失败（{e}），本阶段跳过", "warn")
        return []
    if not pairs:
        return []
    note, err = fetch_note_for_account(account_name, log_func=_lg)
    if note is None:
        _lg(f"[便签] 账号「{account_name}」便签取不到（{err}），本阶段调度组跳过", "warn")
        return []
    done = []
    for part, group in pairs:
        if stop_event is not None and stop_event.is_set():
            break
        ready, why, _key = note_numeric_state(part, note)
        _lg(f"[便签/{part}] {why}")
        if not ready:
            continue
        _lg(f"[便签/{part}] 条件已满足，执行调度组「{group}」")
        try:
            if not find_proc(genshin_proc):
                # 一条龙后游戏可能已关闭：先拉起登录态，否则调度组没有可操作的游戏
                _lg(f"[便签/{part}] 原神未运行，先拉起游戏再执行调度组「{group}」", "warn")
                pid_gs = start_bettergi_with_args(gi_exe, ["start"], log_func=lambda m: _lg(m, "info"))
                if not pid_gs or not wait_proc_appear(genshin_proc, 180,
                                                     lambda m: _lg(m, "info"), stop_event):
                    _lg(f"[便签/{part}] 原神拉起失败，调度组「{group}」跳过", "err")
                    continue
                time.sleep(3)
                kill_proc("BetterGI.exe", graceful=True)
                time.sleep(2)
            if find_proc("BetterGI.exe"):
                kill_proc("BetterGI.exe", graceful=True)
                time.sleep(2)
            log_date = datetime.now().strftime("%Y-%m-%d")
            _fg_box = []

            def _note_start(_g=group):
                # 启动前先把游戏摆回前台：失焦时组会空等主界面判定，跑起来也会被跳过
                _ev = threading.Event()
                _fg_box.append(_ev)
                _restore_genshin_window()
                time.sleep(0.5)
                return start_bettergi_with_args(gi_exe, ["--startGroups", _g],
                                                foreground_until=_ev,
                                                log_func=lambda m: _lg(m, "info"))

            def _note_monitor(_base, _g=group):
                try:
                    return monitor_config_group(log_date, _g, timeout_sec,
                                                lambda m: _lg(m, "info"), stop_event,
                                                baseline=_base)
                finally:
                    while _fg_box:
                        _fg_box.pop().set()

            ok, _nf = _focus_retry_loop(
                lambda lv, t: _lg(t, lv), stop_event, None,
                f"便签调度组「{group}」", _note_start, _note_monitor, log_date)
            if _nf.get("retries"):
                _lg(f"[便签/{part}] 焦点异常已自动重跑 {_nf['retries']} 次", "info")
            kill_proc("BetterGI.exe", graceful=True)
            time.sleep(2)
            done.append((part, group, bool(ok)))
            _lg(f"[便签/{part}] 调度组「{group}」{'已执行完成' if ok else '未确认完成'}",
                "ok" if ok else "warn")
        except Exception as e:
            _lg(f"[便签/{part}] 执行调度组「{group}」异常（{e}），跳过", "warn")
    return done


def _note_flags_of(account_name):
    """读该账号在「智能便签调度」面板里保存的七分区开关。

    落盘位置为 note_config.json 的 smart_note.accounts[账号].flags（中文开关名 -> bool），
    由 main.py 的 _smart_note_save 写入。缺键按未开启处理；读不到文件或该账号
    没有面板记录时返回空表，同样视为未开启，避免「没开开关也去改写一条龙配置」。
    """
    try:
        sn = (load_note_config() or {}).get("smart_note") or {}
    except Exception:
        return {}
    rows = sn.get("accounts") if isinstance(sn.get("accounts"), dict) else sn
    row = (rows or {}).get(account_name)
    if not isinstance(row, dict):
        return {}
    fl = row.get("flags") if isinstance(row.get("flags"), dict) else row
    return {nm: bool(fl.get(nm, False)) for nm in _NOTE_PART_SWITCH.values()}

def smart_note_activity_hit(part, events):
    """活动类分区是否命中当期活动：核心词包含匹配。

    返回命中的活动名；无对应活动/非活动类分区返回 ""。
    """
    keys = _SMART_NOTE_ACTIVITY_KEYWORDS.get(part) or ()
    if not keys:
        return ""
    for ev in events or []:
        nm = str((ev or {}).get("name") or "")
        if not nm:
            continue
        for k in keys:
            if k in nm:
                return nm
    return ""


# 三种移涌（祝圣 / 地脉 / 盛材）同版本互斥，日历里正常只列当期那一个。
# 版本末新旧衔接期可能同时列出两期，此时按 start_time（公告发布时刻）取最新一期，
# 避免两个移涌分区同时被判成「活动进行中」而互相覆盖配置。
_NOTE_MOVE_PARTS = ("blessed", "leyline", "material")


def note_events_pick(events):
    """从活动日历里挑出各活动类分区本期对应的活动名，并处理三移涌互斥。

    返回 (hits, note)：hits = {分区: 活动名}；note 为移涌冲突说明（无冲突为空串）。
    events 传 None（没取到日历）时返回 ({}, "")，调用方据此回退到公告判定。
    """
    hits = {}
    moves = []
    for ev in events or []:
        nm = str((ev or {}).get("name") or "").strip()
        if not nm:
            continue
        for part, keys in _SMART_NOTE_ACTIVITY_KEYWORDS.items():
            if not any(k in nm for k in keys):
                continue
            if part in _NOTE_MOVE_PARTS:
                moves.append((str((ev or {}).get("start_time") or ""), nm, part))
            else:
                hits.setdefault(part, nm)
            break
    note = ""
    if len(moves) > 1:
        moves.sort(key=lambda x: x[0], reverse=True)
        note = ("本期移涌在日历里同时出现 " + "、".join(m[1] for m in moves)
                + f"，按最新一期取「{moves[0][1]}」，其余移涌分区按默认预设处理")
        hits[moves[0][2]] = moves[0][1]
    elif moves:
        hits[moves[0][2]] = moves[0][1]
    return hits, note


def _note_any_activity_on(flags):
    """活动类分区里是否有任何一个开着（决定本次要不要去拉活动日历）。"""
    if not isinstance(flags, dict):
        return False
    for part in _SMART_NOTE_ACTIVITY_KEYWORDS:
        if flags.get(_NOTE_PART_SWITCH.get(part) or part) or flags.get(part):
            return True
    return False


def _note_bind_of(account_name):
    """读该本地账号在调度面板里绑定的米游社登录账号名（没绑返回空串）。"""
    try:
        sn = (load_note_config() or {}).get("smart_note") or {}
        rows = sn.get("accounts") or {}
    except Exception:
        return ""
    row = rows.get(str(account_name or ""))
    if not isinstance(row, dict):
        return ""
    return str(row.get("bind") or "").strip()


# 活动类分区 -> 官方公告标题关键词（用来从公告正文取活动真实起止时间）
# 注意地脉移涌只能用「移涌」类精确标题词：「幽境危战」的公告标题里也带「地脉」
# （「幽境危战」活动：紊乱地脉挑战），用宽词会误命中到别的活动。
_NOTE_ACTIVITY_ANN_KEYWORD = {
    "abyss":    "幽境危战",
    "blessed":  "祝圣移涌",
    "leyline":  "地脉移涌",
    "material": "盛材移涌",
}

# 活动类分区 -> 公告正文里要盯的小节标题
# abyss（幽境危战）必须取「紊乱爆发期」：正文里「整体活动时间」是
# 2026/11/11 10:00 ~ 12/15 03:59，而「紊乱爆发期」只到 11/21 03:59（开启后
# 10 天，爆发期结束后不能再消耗树脂），便签按整段活动时间跑就会错。
_NOTE_ACTIVITY_ANN_MARKERS = {
    "abyss":    ("紊乱爆发期", "爆发期", "活动时间"),
    "blessed":  ("活动时间",),
    "leyline":  ("活动时间",),
    "material": ("活动时间",),
}

# 分区 -> 公告时间窗缓存：抓一次用一期，避免每次判定都打公告接口
_NOTE_ANN_WINDOW_CACHE = {}


def note_activity_running(window, ts=None):
    """活动时间窗内返回 True，窗外返回 False；无有效时间窗返回 None。"""
    if not isinstance(window, dict):
        return None
    st = int(window.get("start_ts") or 0)
    et = int(window.get("end_ts") or 0)
    if not st or not et:
        return None
    t = int(ts if ts is not None else time.time())
    return st <= t <= et


def smart_note_activity_window(part, log_func=None, timeout=15):
    """取该分区当期活动的真实起止时间窗（来自公告正文，不是公告发布时间）。

    活动日历接口（act_calendar）给的 start_time 是「公告发布时刻」，比活动实际
    开始早约 2 天（实测地脉移涌：公告 2026-12-05 12:00 发布，正文活动时间
    2026/12/07 04:00 才开始），不能拿来判断活动是否已开。故改从官方公告正文
    指定小节解析（mihoyo_notes.fetch_ann_activity_time），一期只抓一次。

    小节按 _NOTE_ACTIVITY_ANN_MARKERS 取：abyss 取「紊乱爆发期」，其余取
    「活动时间」。返回里的 marker 标明实际用了哪一段。

    返回 {"ann_id","title","start_time","end_time","start_ts","end_ts","marker",
          "ann_start_time","ann_end_time"}。分区无公告关键词、当期无对应公告、
    接口失败、或正文里没有时间段时返回 None —— 调用方据此回退到原有行为，
    不因网络问题改变触发判定。
    """
    kw = _NOTE_ACTIVITY_ANN_KEYWORD.get(part)
    if not kw:
        return None
    _lg = log_func or (lambda *_: None)
    now = int(time.time())
    ce = _NOTE_ANN_WINDOW_CACHE.get(part)
    if isinstance(ce, dict) and int(ce.get("end_ts") or 0) > now:
        return ce
    try:
        import mihoyo_notes as _mn
        info = _mn.fetch_ann_activity_time(
            kw, markers=_NOTE_ACTIVITY_ANN_MARKERS.get(part), timeout=timeout)
    except Exception as e:
        _lg(f"[便签/活动] 分区「{part}」活动时间获取失败（本次按无时间信息处理）：{e}")
        return None
    if not info.get("start_ts") or not info.get("end_ts"):
        _lg(f"[便签/活动] 分区「{part}」公告正文里没有可识别的时间段，按无时间信息处理")
        return None
    _NOTE_ANN_WINDOW_CACHE[part] = info
    _lg(f"[便签/活动] 分区「{part}」活动时间（取自公告正文「"
        f"{info.get('marker') or '活动时间'}」段）："
        f"{info.get('start_time')} ~ {info.get('end_time')}")
    return info


def _trig_mode(node):
    """读取分区触发方式四态：auto / activity / manual / off。

    trig_mode 为唯一真源（UI 由「智能 / 手动」两个开关合成后写入）：
      auto     智能开 + 手动开 → 活动优先，活动信息取不到时按日期时间兜底
      activity 只开智能       → 纯活动驱动，无手动保底
      manual   只开手动       → 完全不读活动信息，按日期时间执行
      off      都关           → 不按日期时间触发
    旧配置没有 trig_mode 时：只有 trig_auto / trig_manual 就按两开关合成；
    连开关都没有（只有 trig_on 布尔）时按 True→manual、False→off 迁移。
    """
    n = node or {}
    m = str(n.get("trig_mode") or "").strip().lower()
    if m in ("auto", "activity", "manual", "off"):
        return m
    if n.get("trig_auto") is not None or n.get("trig_manual") is not None:
        a, b2 = bool(n.get("trig_auto")), bool(n.get("trig_manual"))
        return "auto" if (a and b2) else ("activity" if a else ("manual" if b2 else "off"))
    return "manual" if bool(n.get("trig_on")) else "off"


def smart_note_fallback_plan(part, cfg, events=None, log_func=None):
    """移涌类分区的触发判定：按 trig_mode 四态互斥决定，不看别的开关。

    四态语义（UI 由「智能 / 手动」两个开关合成）：
    - auto（智能+手动）：活动信息命中该分区活动 → 由活动驱动，返回 None（界面
      配置不参与）；命中但当前不在活动时间窗内，同样返回 None（不按兜底日期
      提前跑，活动没开就不该执行）。只有取不到活动信息（events 为 None/空、
      命中不到）才读 cfg[part] 的日期时间兜底，reason="activity_missing"。
    - activity（只开智能）：纯活动驱动，没有手动保底；命中活动同 auto 处理，
      取不到活动信息直接返回 None（跳过）。
    - manual（只开手动）：完全忽略活动信息，直接按 cfg[part] 的日期时间触发，
      reason="manual"。
    - off（都关）：不按日期触发，直接返回 None。
    auto / manual 下若日期为空或时间非 HH:MM，一律返回 None（跳过不执行）。
    返回 None 一律表示本次不执行。

    注意：活动是否「进行中」用公告正文里的真实起止时间判断，不能用活动日历接口
    的 start_time —— 那是公告发布时刻，比活动实开早约 2 天。

    返回 {"part", "mode", "dates": [YYYY-MM-DD], "dates_text", "time": "HH:MM",
          "events_ok": bool, "activity": 命中活动名,
          "activity_start"/"activity_end": 活动真实起止（取不到为空串）,
          "reason": "activity_missing" | "manual"}。
    """
    _lg = log_func or (lambda *_: None)
    node = (cfg or {}).get(part)
    if not isinstance(node, dict):
        node = {}
    mode = _trig_mode(node)
    if mode == "off":
        _lg(f"[{part}] 触发方式为关闭，跳过")
        return None
    _act_name = ""
    if mode in ("auto", "activity"):
        _act_name = smart_note_activity_hit(part, events or [])
        if _act_name:
            win = smart_note_activity_window(part, log_func=_lg)
            running = note_activity_running(win)
            _mk = (win or {}).get("marker") or "活动时间"
            if running is False:
                _lg(f"[{part}] 活动「{_act_name}」当前不在{_mk}"
                    f"（{win.get('start_time')} ~ {win.get('end_time')}），"
                    f"不按兜底日期提前执行")
            else:
                _lg(f"[{part}] 活动「{_act_name}」在{_mk}内，由活动驱动")
            return None
        # 只开「智能」时没有手动保底：取不到活动信息就直接跳过（auto 才走兜底）。
        if mode == "activity":
            _lg(f"[{part}] 只开智能触发（纯活动驱动），未取到活动信息且无手动保底，跳过")
            return None
    spans = _note_span_pairs(node)
    if not spans:
        _lg(f"[{part}] {mode} 模式配置不完整（没有可用的执行区间），跳过")
        return None
    _dates = []
    for _sp in spans:
        for _dt in (_sp[0], _sp[1]):
            _k = _dt.strftime("%Y-%m-%d")
            if _k not in _dates:
                _dates.append(_k)
    _dates.sort()
    _s0, _e0 = spans[0][2], spans[0][3]
    return {
        "part": part,
        "mode": mode,
        "spans": [{"start": sp[2], "end": sp[3]} for sp in spans],
        "span_text": _note_spans_text(spans),
        "dates": _dates,
        "dates_text": "、".join(_dates),
        "time": _s0[11:],
        "time_end": (_e0[11:] if (_e0[:10] == _s0[:10] and _e0[11:] > _s0[11:])
                     else ""),
        "events_ok": bool(events),
        "activity": "",
        "activity_start": "",
        "activity_end": "",
        "reason": "manual" if mode == "manual" else "activity_missing",
    }


# ── 智能便签：自动调度「该套哪一份配置」的判定与执行 ────────────────────
# 业务口径：
#   · 应用智能配置 = 活动进行中 → 把该分区的「分区预设配置」
#     （note_config.json 的 part_presets[账号][分区]）写进一条龙配置；
#   · 恢复默认预设 = 活动已结束/未开始（或手动时间已到）→ 该分区按
#     「预设默认配置」（onedragon_defaults）复位；
#   · 整个链路只改配置字段，绝不替用户勾选/取消一条龙任务开关；
#   · 判定数据源优先级：活动真实时间窗（公告正文）> 活动日历命中 >
#     手动日期时间；全都取不到 → 跳过，宁可不改也不乱改。

def _note_date_key(s):
    """把日期文本归一成 YYYY-MM-DD；无法识别返回 ""。"""
    t = str(s or "").strip().replace("/", "-").replace(".", "-")
    if not t:
        return ""
    for f in ("%Y-%m-%d", "%Y-%m-%d %H:%M", "%m-%d"):
        try:
            d = datetime.strptime(t, f)
        except Exception:
            continue
        if f == "%m-%d":
            d = d.replace(year=datetime.now().year)
        return d.strftime("%Y-%m-%d")
    return ""


_NOTE_SPAN_FMT = "%Y-%m-%d %H:%M"


def _note_span_dt(s):
    """解析「YYYY-MM-DD HH:MM」为 datetime；识别不了返回 None。"""
    t = str(s or "").strip().replace("/", "-").replace(".", "-")
    if not t:
        return None
    for f in (_NOTE_SPAN_FMT, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(t, f)
        except Exception:
            continue
    return None


def _note_span_pairs(node):
    """把分区节点归一成执行区间列表 [(起, 止, 起文本, 止文本)]，按起始升序。

    新格式 trig_spans = [["2026-12-06 20:30", "2026-12-08 22:00"], ...]
    ——与官方公告正文的明细同格式：起、止都是「日期 时分」，一段区间内连续
    有效，一天可以有任意多段、也可以跨天。

    没有 trig_spans 时按旧字段派生，老配置行为完全不变：
      trig_dates（多天）+ trig_time（起）+ trig_time_end（止，可选）
      → 每天各成一段；未设结束时刻的一段视为「当天到点触发一次」，判定时
        窗口终点补到当天 23:59（与旧版「当天到点后即算到点」一致）。
    """
    n = node if isinstance(node, dict) else {}
    out = []
    raw = n.get("trig_spans")
    if isinstance(raw, (list, tuple)) and raw:
        for it in raw:
            s_raw = e_raw = ""
            try:
                if isinstance(it, (list, tuple)) and len(it) >= 2:
                    s_raw, e_raw = it[0], it[1]
                elif isinstance(it, dict):
                    s_raw = it.get("start") or it.get("s") or ""
                    e_raw = it.get("end") or it.get("e") or ""
            except Exception:
                continue
            s_dt, e_dt = _note_span_dt(s_raw), _note_span_dt(e_raw)
            if s_dt is None or e_dt is None or e_dt < s_dt:
                continue
            out.append((s_dt, e_dt,
                        s_dt.strftime(_NOTE_SPAN_FMT),
                        e_dt.strftime(_NOTE_SPAN_FMT)))
        if out:
            out.sort(key=lambda x: x[0])
            return out
    dates = []
    for s in str(n.get("trig_dates") or "").replace(",", "、").split("、"):
        k = _note_date_key(s)
        if k and k not in dates:
            dates.append(k)
    tm = str(n.get("trig_time") or "").strip()
    _ok_tm = (len(tm) == 5 and tm[2] == ":" and tm[:2].isdigit()
              and tm[3:].isdigit() and int(tm[:2]) < 24 and int(tm[3:]) < 60)
    if not dates or not _ok_tm:
        return []
    te = str(n.get("trig_time_end") or "").strip()
    _ok_te = (len(te) == 5 and te[2] == ":" and te[:2].isdigit()
              and te[3:].isdigit() and int(te[:2]) < 24 and int(te[3:]) < 60
              and te > tm)
    for d in sorted(dates):
        s_dt = _note_span_dt(f"{d} {tm}")
        e_dt = _note_span_dt(f"{d} {te}") if _ok_te else s_dt
        if s_dt is None or e_dt is None:
            continue
        out.append((s_dt, e_dt,
                    s_dt.strftime(_NOTE_SPAN_FMT), e_dt.strftime(_NOTE_SPAN_FMT)))
    return out


def _note_span_end_eff(s_dt, e_dt):
    """区间有效终点：起止相同的「到点触发一次」补到当天 23:59（旧语义兼容）。"""
    if e_dt > s_dt:
        return e_dt
    return s_dt.replace(hour=23, minute=59, second=0, microsecond=0)


def _note_spans_text(spans, limit=0):
    """区间列表转文本：「12-06 20:30 ~ 12-08 22:00、12-10 08:00 ~ 12-15 09:00」。"""
    if not spans:
        return ""
    items = list(spans)
    _tail = ""
    if limit and len(items) > limit:
        _tail = f" 等 {len(items)} 段"
        items = items[:limit]
    return "、".join(f"{sp[2]} ~ {sp[3]}" for sp in items) + _tail


def _note_span_pick(spans, t):
    """挑出与当前时刻最相关的区间：命中优先 → 最近未开始 → 最近已结束。

    t 既接受 datetime，也接受时间戳（各调用方口径不完全一致）。
    """
    if not spans:
        return None
    if not isinstance(t, datetime):
        try:
            t = datetime.fromtimestamp(t)
        except Exception:
            return spans[0]
    for sp in spans:
        if sp[0] <= t <= _note_span_end_eff(sp[0], sp[1]):
            return sp
    fut = [sp for sp in spans if sp[0] > t]
    if fut:
        return min(fut, key=lambda x: x[0])
    past = [sp for sp in spans if _note_span_end_eff(sp[0], sp[1]) < t]
    if past:
        return max(past, key=lambda x: x[1])
    return spans[-1]


def _manual_key(part, st):
    """手动触发的「重来钥匙」：按「命中的那一段区间」签名。

    多区间场景下（例：12-06~12-08 一段、12-10~12-15 一段），钥匙落到具体某一段，
    各段各执行一次，不会互相顶锁；改任一段的起止即视为新计划、自动重来。
    """
    sp = st.get("span") or {}
    if sp.get("start") and sp.get("end"):
        return f"{part}|manual|{sp['start']}~{sp['end']}"
    return f"{part}|manual|{st.get('span_text') or ''}"


def _note_manual_state(node, now_ts=None):
    """手动执行区间状态（支持多段区间，格式与公告一致：起止都带日期与时分）。

    返回 {"ok": bool, "state": "now"/"future"/"past"/"none",
          "spans": [{"start","end"}], "span_text", "span": 当前最相关的一段,
          "dates": [YYYY-MM-DD], "dates_text", "time": "HH:MM",
          "time_end": "HH:MM", "max_date": "YYYY-MM-DD"}
    ok=False 表示没配置（没有可用区间）。state 含义：
      now    当前时刻落在某一段区间内 → 该应用智能配置
      future 所有区间都还没开始 → 保持默认预设
      past   所有区间都已结束 → 已错过，不再重复应用默认预设
      none   落在区间之间的空隙 → 本次跳过
    """
    n = node if isinstance(node, dict) else {}
    spans = _note_span_pairs(n)
    out = {"ok": bool(spans), "state": "none", "spans": [], "span_text": "",
           "span": None, "dates": [], "dates_text": "", "time": "",
           "time_end": "", "max_date": ""}
    if not spans:
        return out
    _dates = []
    for sp in spans:
        for dt in (sp[0], sp[1]):
            k = dt.strftime("%Y-%m-%d")
            if k not in _dates:
                _dates.append(k)
    _dates.sort()
    _s0, _e0 = spans[0][2], spans[0][3]
    out.update({
        "spans": [{"start": sp[2], "end": sp[3]} for sp in spans],
        "span_text": _note_spans_text(spans),
        "dates": _dates,
        "dates_text": "、".join(_dates),
        "time": _s0[11:],
        "time_end": (_e0[11:] if (_e0[:10] == _s0[:10] and _e0[11:] > _s0[11:])
                     else ""),
        "max_date": _dates[-1],
    })
    t = datetime.fromtimestamp(now_ts if now_ts is not None else time.time())
    hit = _note_span_pick(spans, t)
    out["span"] = ({"start": hit[2], "end": hit[3]} if hit else None)
    if any(sp[0] <= t <= _note_span_end_eff(sp[0], sp[1]) for sp in spans):
        out["state"] = "now"
    elif all(sp[0] > t for sp in spans):
        out["state"] = "future"
    elif all(_note_span_end_eff(sp[0], sp[1]) < t for sp in spans):
        out["state"] = "past"
    else:
        out["state"] = "none"
    return out


def note_apply_plan(part, node, events=None, now_ts=None, log_func=None):
    """判定单个分区本次该做什么。

    返回 (action, reason, key)：action = "preset"（应用预设配置）/ "default"（恢复默认）
    / "skip"（不动）。key 为「本时段执行钥匙」，同一个 key 只执行一次（去重锁见
    apply_smart_note_plan）；取活动时间窗或手动日期列表+时间，换期/改日期即自动失效。
    key 为空串表示信息不足、不做锁 —— 宁可多写一次，也不能用脏钥匙把后面的正常执行锁死。

    events 语义：None = 没取到活动日历（回退只看公告）；列表（含空列表）= 取到了，
    其中空列表表示「本期确实没有该活动」，活动类分区据此直接走默认预设。
    """
    _lg = log_func or (lambda *_: None)
    n = node if isinstance(node, dict) else {}
    mode = _trig_mode(n)
    if mode == "off":
        _lg(f"[便签/{part}] 触发方式为关闭，本次不动")
        return "skip", "触发方式为关闭", ""
    if mode == "manual":
        st = _note_manual_state(n, now_ts)
        if not st["ok"]:
            _lg(f"[便签/{part}] 仅手动触发但执行区间未配置，本次不动")
            return "skip", "手动执行区间未配置", ""
        _span = st.get("span_text") or ""
        key = _manual_key(part, st)
        if st["state"] == "now":
            _lg(f"[便签/{part}] 正处于手动执行区间（{_span}），应用分区预设配置")
            return "preset", f"手动执行区间进行中（{_span}）", key
        _rs = {"future": f"手动执行区间未到（{_span}）",
               "past": "手动执行区间已过",
               "none": "当前不在手动执行区间内"}.get(st["state"], "手动执行区间未到")
        _lg(f"[便签/{part}] {_rs}，保持默认预设")
        return "default", _rs, key
    # auto / activity：先看活动日历，日历明确没有该活动就直接走默认
    ev_ok = isinstance(events, list)
    hit = smart_note_activity_hit(part, events or []) if ev_ok else ""
    if ev_ok and part in _SMART_NOTE_ACTIVITY_KEYWORDS and not hit:
        _lg(f"[便签/{part}] 本期活动日历里没有该活动，恢复默认预设")
        return "default", "本期活动日历未出现该活动", f"{part}|none"
    win = smart_note_activity_window(part, log_func=_lg)
    running = note_activity_running(win, ts=now_ts)
    _mk = (win or {}).get("marker") or "活动时间"
    # 活动钥匙 = 分区 + 活动时间窗：换期或时间一变钥匙就变，天然实现「下一期重来」
    act_key = ""
    if win and win.get("start_time") and win.get("end_time"):
        act_key = f"{part}|act|{win.get('start_time')}~{win.get('end_time')}"
    if running is True:
        _lg(f"[便签/{part}] 活动「{hit or part}」在{_mk}内（{win.get('start_time')} ~ {win.get('end_time')}），应用分区预设配置")
        return "preset", f"活动进行中（{hit or part}）", act_key
    if running is False:
        _lg(f"[便签/{part}] 活动「{hit or part}」不在{_mk}内（{win.get('start_time')} ~ {win.get('end_time')}），恢复默认预设")
        return "default", f"活动不在时间窗内（{hit or part}）", act_key
    # 取不到活动时间窗 → 视为活动此刻不在进行
    if mode == "activity":
        _lg(f"[便签/{part}] 仅智能触发且取不到活动时间，跳过（不改一条龙配置）")
        return "skip", "取不到活动时间（仅智能触发）", ""
    # auto：取不到活动时间 → 手动日期时间兜底
    st = _note_manual_state(n, now_ts)
    if not st["ok"]:
        _lg(f"[便签/{part}] 取不到活动时间且手动执行区间未配置，跳过")
        return "skip", "取不到活动时间且手动未配置", ""
    _span = st.get("span_text") or ""
    key = _manual_key(part, st)
    if st["state"] == "now":
        _lg(f"[便签/{part}] 取不到活动时间，按手动执行区间（{_span}）应用预设")
        return "preset", "取不到活动时间，手动执行区间进行中", key
    _lg(f"[便签/{part}] 取不到活动时间，且当前不在手动执行区间内（{_span}），保持默认预设")
    return "default", "取不到活动时间，手动执行区间未生效", key


# ── 智能便签：时段执行锁 ────────────────────────────────────────────────
# 目的：同一时段只执行一次，避免「活动早已结束 / 手动日期已过去好几天」仍然每天
# 重复把默认预设写一遍。锁按分区独立，钥匙换期即自动失效：
#   活动类   <分区>|act|<活动开始>~<活动结束>   换期或改时间 → 自动重来
#   无活动   <分区>|none                        日历明确本期没有该活动
#   手动类   <分区>|manual|<起>~<止>           按命中的那一段区间签名，改区间 → 自动重来
# 钥匙算不出来（公告和日历都拿不到）时不写锁，宁可多写一次也不锁死。

def _note_locks_of(account_name):
    """读该账号各分区的时段执行锁：{分区: {"key","state","at"}}。"""
    try:
        sn = (load_note_config() or {}).get("smart_note") or {}
        rows = sn.get("accounts") or {}
    except Exception:
        return {}
    row = rows.get(str(account_name or ""))
    if not isinstance(row, dict):
        return {}
    lk = row.get("locks")
    return dict(lk) if isinstance(lk, dict) else {}


def _note_lock_set(account_name, part, key, state):
    """写入单分区时段执行锁（只动 smart_note.accounts[账号].locks，其余段原样保留）。"""
    acc = str(account_name or "").strip()
    if not acc or not key:
        return
    try:
        old = load_note_config() or {}
        sn = old.get("smart_note") if isinstance(old.get("smart_note"), dict) else {}
        rows = sn.get("accounts") if isinstance(sn.get("accounts"), dict) else {}
        row = rows.get(acc) if isinstance(rows.get(acc), dict) else {}
        locks = row.get("locks") if isinstance(row.get("locks"), dict) else {}
        locks[str(part)] = {"key": str(key), "state": str(state),
                            "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        row["locks"] = locks
        rows[acc] = row
        sn["accounts"] = rows
        save_note_config(
            old.get("defaults") if isinstance(old.get("defaults"), dict) else {},
            old.get("accounts") if isinstance(old.get("accounts"), dict) else {},
            smart_note=sn)
    except Exception:
        pass


def _merge_note_snapshot(dst, src):
    """合并两次写入的快照：先出现的原值才是真原值，一律保留 dst 的。"""
    if not src:
        return dst
    if not dst:
        return src
    for k, v in (src.get("fields") or {}).items():
        dst.setdefault("fields", {}).setdefault(k, v)
    for k, v in (src.get("task_enabled") or {}).items():
        dst.setdefault("task_enabled", {}).setdefault(k, v)
    _src_exp = src.get("expired_reset") or {}
    if _src_exp:
        _exp = dst.setdefault("expired_reset", {"fields": [], "task_enabled": []})
        for _k in ("fields", "task_enabled"):
            _cur = _exp.setdefault(_k, [])
            for _f in (_src_exp.get(_k) or []):
                if _f not in _cur:
                    _cur.append(_f)
    _to = src.get("task_order")
    if isinstance(_to, dict) and not isinstance(dst.get("task_order"), dict):
        dst["task_order"] = _to
    dst.setdefault("changes", []).extend(src.get("changes") or [])
    return dst


def apply_smart_note_plan(account_name, config_name, cfg=None, events=None,
                          flags=None, log_func=None, dry_run=False,
                          touch_tasks=False, now_ts=None, only_parts=None,
                          note=None, touch_parts=None):
    """按「分区开关 + 触发方式 + 活动/手动时间」把配置套进一条龙配置。

    对每个分区独立判定：应用分区预设配置 / 恢复默认预设 / 不动；本条链路
    默认不碰一条龙任务开关（touch_tasks=False），只改配置字段。
    flags 里没有任何分区开启（总开关未开）时整体跳过。
    返回合并后的恢复快照（结构同 apply_smart_note_config），无写入返回 None。
    """
    _lg = log_func or (lambda *_: None)
    acc = str(account_name or "").strip()
    cfg_name = str(config_name or "").strip()
    if not acc or not cfg_name:
        _lg("[便签] 账号或一条龙配置名为空，跳过")
        return None
    if isinstance(flags, dict):
        if not any(bool(v) for v in flags.values()):
            _lg("[便签] 智能调度总开关未开启，本次不改写一条龙配置")
            return None
    else:
        _lg("[便签] 智能调度总开关未开启，本次不改写一条龙配置")
        return None
    sec = _note_section_cfg(acc, cfg_name, cfg)
    if not isinstance(sec, dict) or not sec:
        _lg("[便签] 找不到该账号的智能便签配置，跳过")
        return None
    _want = set(only_parts) if only_parts else None
    plan = {}
    keys = {}
    # 时段执行锁：同一时段只执行一次，避免「活动早结束 / 手动日期早过去」每天重复写盘
    locks = _note_locks_of(acc)
    for part in _NOTE_PART_SWITCH:
        if _want is not None and part not in _want:
            continue
        if not _note_flag_on(flags, part):
            plan[part] = ("skip", "分区开关未开启")
            _lg(f"[便签/{part}] 分区开关未开启，本次不动")
            continue
        if part in _NOTE_NUMERIC_PARTS:
            # 洞天宝钱 / 参量质变仪 / 励行修远：只看便签数值，不看活动日历与手动
            # 日期；未达条件时也不复位一条龙（这几区是触发式下发或调度组，
            # 没有「默认预设」概念），避免把用户的一条龙配置乱改回去。
            _note = note if note is not None else note_cache_get(acc)
            if _note is None:
                # 今日第一次触发：缓存没值就现拉一次米游社便签（拉完写缓存，
                # 后面几个分区直接命中缓存，不会重复请求）
                _note, _nerr = fetch_note_for_account(acc, log_func=_lg)
                if _note is None:
                    _lg(f"[便签] 便签取不到（{_nerr}），本分区本次跳过")
                    plan[part] = ("skip", "便签取不到")
                    continue
            _ready, _nwhy, _nkey = note_numeric_state(part, _note)
            _lg(f"[便签/{part}] {_nwhy}")
            if not _ready:
                plan[part] = ("skip", _nwhy)
                continue
            _act, _why, _key = "preset", _nwhy, _nkey
        else:
            _act, _why, _key = note_apply_plan(
                part, sec.get(part) or {}, events=events, now_ts=now_ts,
                log_func=_lg)
        _lk = locks.get(part) if isinstance(locks.get(part), dict) else {}
        if _key and _lk.get("key") == _key and _lk.get("state") == _act:
            _lg(f"[便签/{part}] 本时段已执行过「"
                f"{'预设' if _act == 'preset' else '默认'}」，本次不重复写盘（{_key}）")
            plan[part] = ("skip", "本时段已执行过")
            continue
        plan[part] = (_act, _why)
        if _key:
            keys[part] = _key
    snap = None
    _done = []
    for part, (act, _why) in plan.items():
        if act == "preset":
            # 取该账号该分区保存的预设模板；空壳值（界面留痕但没填）一律丢弃，
            # 保留 False / 0 这类真实取值；「（空白）」交给后端归一成 BetterGI 的 "0"
            _pp = note_part_preset(acc, part)
            pp = {}
            if isinstance(_pp, dict):
                for _k, _v in _pp.items():
                    if _od_is_blank(_v):
                        continue
                    pp[str(_k)] = _v
            if not pp:
                _lg(f"[便签/{part}] 该分区没有保存过预设配置，跳过（保持一条龙原值）")
                continue
            try:
                _sem = (_od_dict_to_sections(pp) or {}).get(part) or {}
            except Exception:
                _sem = {}
            s = apply_smart_note_config(
                acc, cfg_name, cfg=cfg, log_func=_lg,
                flags={nm: True for nm in _NOTE_PART_SWITCH.values()},
                activity_events=None, dry_run=dry_run, only_parts=[part],
                sections={part: _sem} if _sem else None, od_fields=pp,
                touch_tasks=touch_tasks, touch_parts=touch_parts)
            snap = _merge_note_snapshot(snap, s)
            if s:
                _done.append(f"{part}=预设")
                if not dry_run:
                    _note_lock_set(acc, part, keys.get(part), "preset")
        elif act == "default":
            s = restore_smart_note_to_defaults(
                acc, cfg_name, cfg=cfg, log_func=_lg, dry_run=dry_run,
                parts=[part], touch_tasks=touch_tasks)
            snap = _merge_note_snapshot(snap, s)
            if s:
                _done.append(f"{part}=默认")
                if not dry_run:
                    _note_lock_set(acc, part, keys.get(part), "default")
    if _done:
        _lg("[便签] 本次改写：" + "、".join(_done))
    else:
        _lg("[便签] 本次没有任何分区需要改写一条龙配置")
    return snap


def gather_account_events(account_name, log_func=None):
    """按账号名拉取该账号当期活动日历（纯只读，绝不改任何配置）。

    账号名先在米游社登录账号里精确匹配，匹配不到再按包含匹配兜底；只返回
    未结束的活动（is_finished=False），含活动列表与常驻挑战。
    返回 {"ok", "events", "error", "account", "uid"}。
    """
    _lg = log_func or (lambda *_: None)
    name = str(account_name or "").strip()
    if not name:
        return {"ok": False, "events": [], "error": "账号名为空",
                "account": "", "uid": ""}
    try:
        accs = _poller().list_accounts()
    except Exception as e:
        return {"ok": False, "events": [], "error": f"读取登录账号失败：{e}",
                "account": "", "uid": ""}
    # 绑定值可能是米游社昵称或 ltuid，而 list_accounts() 的 name 可能只是
    # 「米游社+尾号」占位名；先按账号自有标识统一解析一次，再走原名精确/包含匹配。
    hit = _resolve_login_acc(name, accs)
    for a in ([] if hit is not None else (accs or [])):
        if str(a.get("name") or "").strip() == name:
            hit = a
            break
    if hit is None:
        for a in accs or []:
            an = str(a.get("name") or "").strip()
            if an and (an in name or name in an):
                hit = a
                break
    if hit is None:
        _lg(f"[便签/活动] 账号「{name}」不在米游社登录列表里，无法获取活动")
        return {"ok": False, "events": [],
                "error": "未在米游社登录账号中找到该账号（需先登录该账号）",
                "account": "", "uid": ""}
    try:
        ev = _poller().fetch_events(hit.get("cookies") or {})
    except Exception as e:
        _lg(f"[便签/活动] 账号「{name}」活动日历获取失败：{e}")
        return {"ok": False, "events": [], "error": str(e),
                "account": str(hit.get("name") or ""), "uid": ""}
    events = list(ev.get("events") or []) + list(ev.get("challenges") or [])
    events = [x for x in events if not x.get("is_finished")]
    _lg(f"[便签/活动] 账号「{name}」当期进行中活动 {len(events)} 个")
    return {"ok": True, "events": events, "error": "",
            "account": str(hit.get("name") or ""), "uid": str(ev.get("uid") or "")}


def _note_onedragon_path(config_name, cfg=None):
    """定位账号对应 OneDragon json 绝对路径；不存在返回 None。"""
    user_dir = _bettergi_user_dir(cfg)
    if not user_dir or not config_name:
        return None
    p = os.path.join(user_dir, "OneDragon", f"{config_name}.json")
    return p if os.path.isfile(p) else None


# 智能便签七分区 <- BetterGI 一条龙真实字段（与 apply_smart_note_config 的写入
# 映射严格对称，仅用于「导入配置」反解，纯只读，绝不写 OneDragon 文件）。
# 元组：(分区, 分区字段, OneDragon 顶层字段, 类型)；类型为 bool 表示布尔开关。
_ONEDRAGON_NOTE_FIELDS = (
    ("leyline",   "craft_country", "CraftingBenchCountry",       str),
    ("blessed",   "domain",        "DomainName",                 str),
    ("blessed",   "team",          "PartyName",                  str),
    ("blessed",   "weekly",        "WeeklyDomainEnabled",        bool),
    ("material",  "domain",        "DomainName",                 str),
    ("material",  "team",          "PartyName",                  str),
    ("material",  "sunday",        "SundayEverySelectedValue",   str),
    ("realm",     "tp",            "SereniteaPotTpType",         str),
    ("abyss",     "team",          "AutoBossTeamName",           str),
    ("abyss",     "strategy",      "AutoBossStrategyName",       str),
    ("abyss",     "boss",          "AutoBossName",               str),
)


# 「预设默认配置」涉及的字段按一条龙任务分区归集：模板里一条龙的每个可编辑
# 字段都归属某个分区，分区触发条件过期/开关关闭时按模板整段复位，而不是只复位
# 少数几个可反解字段。exact 为精确字段名，prefix 为字段前缀（如 LeyLine/AutoBoss
# 系列按前缀整族归入同一分区）。
_OD_PART_FIELDS_EXACT = {
    "leyline": {"CraftingBenchCountry", "MinResinToKeep"},
    "blessed": {"DomainName", "PartyName", "WeeklyDomainEnabled",
    "MondayPartyName",
    "MondayDomainName",
    "MondaySelectedValue",

    "TuesdayPartyName",
    "TuesdayDomainName",
    "TuesdaySelectedValue",

    "WednesdayPartyName",
    "WednesdayDomainName",
    "WednesdaySelectedValue",

    "ThursdayPartyName",
    "ThursdayDomainName",
    "ThursdaySelectedValue",

    "FridayPartyName",
    "FridayDomainName",
    "FridaySelectedValue",

    "SaturdayPartyName",
    "SaturdayDomainName",
    "SaturdaySelectedValue",

    "SundayPartyName",
    "SundayDomainName",
    "SundaySelectedValue",
    # 每周配置里周日的奖励序号是独立字段（周一到周六用 <Day>SelectedValue），
    # 必须归在每周(blessed)分区，否则只跑每周分区时会被闸门剔掉写不进去。
    "SundayWeeklySelectedValue",
                },
    "material": {"DomainName", "PartyName", "SundayEverySelectedValue",
                 "SecretTreasureObjects",
                 "MinResinToKeep"},
    "realm": {"SereniteaPotTpType"},
    "abyss": set(),
    "diligence": {"DailyRewardPartyName", "AdventurersGuildCountry",
                  "CompletionAction"},
}
_OD_PART_FIELDS_PREFIX = {
    "leyline": ("LeyLine",),
    "abyss": ("AutoBoss",),
}
# 属于 BetterGI 全局配置（User/config.json）的「段.字段」：自动秘境的树脂设定、
# 分解圣遗物星级、奖励识别、培养计划刷取设置都是每日秘境刷取的设置项。
# BetterGI「自动幽境危战」独立任务（C# 层 AllConfig）的配置节名：只在
# User/config.json 里，一条龙 json 没有这个属性。界面上这 10 项挂在智能便签
# abyss 分区的 stygian 子段下，键为「段.字段」点号键。
_STYGIAN_CFG_SECT = "autoStygianOnslaughtConfig"

_OD_NESTED_PARTS = {
    "autoDomainConfig": {"material"},
    "autoArtifactSalvageConfig": {"material"},
    # 照抄「自动幽境危战」的执行参数只归幽境危战（紊乱爆发期）分区：其它场景
    # （地脉/祝圣/盛材/洞天/质变仪/励行修远）一律不写这 10 项。
    _STYGIAN_CFG_SECT: {"abyss"},
}

# 一条龙 json 里的结构与任务调度字段：界面不直接编辑，也绝不允许被「界面值兜底
# 写入」覆盖（顺序/开关另有专门链路处理）。
_OD_PROTECTED_KEYS = {
    "Name", "Config", "NextTaskId", "TaskOrder", "TaskEnabledList",
    "TaskDefinitions", "Group", "Groups", "SchedulerConfig", "Server",
}

# 一条龙配置的全部业务字段（顶层、界面可编辑，不含结构与调度字段）。
# 来源：BetterGI User/OneDragon/*.json 多份真实配置的顶层键并集，共 71 项：
#   通用/每日秘境/尘歌壶/领取奖励/完成操作 12 项、自动首领 13 项、
#   自动地脉花 25 项（含 Mon~Sun 的 Run/Type/Country）、
#   每周秘境 Mon~Sun × (队伍/秘境/奖励序号) 21 项。
# 历史模板只存了其中 38 项，导入/复位时会漏掉其余字段；用它兜底即可补齐。
_OD_DAYS_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
               "Saturday", "Sunday")
_OD_BIZ_KEYS = (
    "CraftingBenchCountry", "MinResinToKeep", "PartyName", "DomainName",
    "WeeklyDomainEnabled", "SundayEverySelectedValue",
    "SundayWeeklySelectedValue", "SereniteaPotTpType",
    "AdventurersGuildCountry", "DailyRewardPartyName",
    "SecretTreasureObjects", "CompletionAction",
    "AutoBossName", "AutoBossStrategyName", "AutoBossTeamName",
    "AutoBossSpecifyRunCount", "AutoBossRunCount",
    "AutoBossTotalRunCountLimit", "AutoBossCompletedRunCount",
    "AutoBossUseTransientResin", "AutoBossUseFragileResin",
    "AutoBossReviveRetryCount", "AutoBossReturnToStatueAfterEachRound",
    "AutoBossRewardRecognitionEnabled", "AutoBossTimeout",
    "LeyLineOneDragonMode", "LeyLineResinExhaustionMode",
    "LeyLineOpenModeCountMin", "LeyLineRunCount",
) + tuple("LeyLineRun" + _d for _d in _OD_DAYS_EN) \
  + tuple("LeyLine" + _d + "Type" for _d in _OD_DAYS_EN) \
  + tuple("LeyLine" + _d + "Country" for _d in _OD_DAYS_EN) \
  + tuple(_d + _s for _d in _OD_DAYS_EN
          for _s in ("PartyName", "DomainName", "SelectedValue"))


# 允许「界面选空 → 真写空串」的字段。地脉花按星期的类型/国家在 BetterGI 里
# 留空即「使用独立任务默认设置」，界面选「（空）」必须能退回去，否则配置里
# 的旧类型永远清不掉，界面与 BetterGI 会一直不一致。
_OD_EMPTY_OK_KEYS = frozenset(
    tuple("LeyLine" + _d + _s for _d in _OD_DAYS_EN
          for _s in ("Type", "Country")))


def od_business_keys():
    """一条龙配置业务字段全集（71 项，供模板补齐/导入兜底使用）。"""
    return _OD_BIZ_KEYS


def _od_part_field_names(part):
    """某分区在「预设默认配置」里对应的字段名集合（不含前缀族）。"""
    return _OD_PART_FIELDS_EXACT.get(part) or set()


def _od_field_parts(key):
    """一条龙原始字段归属的智能便签分区集合（无归属返回空集）。

    DomainName / PartyName / MinResinToKeep 这类字段被多个分区共用，返回全部
    归属，供闸门判定「所有归属分区都被跳过才跳过」。
    """
    k = str(key or "")
    if "." in k:
        _sect = k.partition(".")[0].strip()
        return set(_OD_NESTED_PARTS.get(_sect) or ())
    out = {p for p, ns in _OD_PART_FIELDS_EXACT.items() if k in ns}
    for p, pres in _OD_PART_FIELDS_PREFIX.items():
        if any(k.startswith(x) for x in pres):
            out.add(p)
    return out


def _od_value_like(cur, val):
    """把界面值转成与目标配置现有值同类型；转不了返回 (False, None)。

    一条龙 json 里同一字段的类型是固定的（bool/int/str），界面读出来都是文本，
    直接写会把 false 写成 "False"、把 3 写成 "3"，BetterGI 读配置就会异常。
    """
    if val is None:
        val = ""
    if isinstance(cur, bool):
        if isinstance(val, bool):
            return True, val
        txt = str(val).strip().lower()
        if txt in ("true", "1", "yes", "y", "是", "开", "on"):
            return True, True
        if txt in ("false", "0", "no", "n", "否", "关", "off", "", "（空白）"):
            return True, False
        return False, None
    if isinstance(cur, int) and not isinstance(cur, bool):
        try:
            return True, int(float(str(val).strip() or 0))
        except Exception:
            return False, None
    if isinstance(cur, float):
        try:
            return True, float(str(val).strip() or 0)
        except Exception:
            return False, None
    if isinstance(cur, str):
        txt = str(val).strip()
        return True, ("" if txt == "（空白）" else str(val))
    if isinstance(cur, (list, tuple)):
        # 有序字符串数组（如幽境危战的 resinPriorityList）：界面存的是列表，
        # 历史模板也可能写成顿号/逗号分隔的一行文本，两种都收成列表。
        if isinstance(val, (list, tuple)):
            items = [str(x).strip() for x in val if str(x).strip()]
        else:
            _txt = str(val or "").strip()
            items = [x.strip() for x in re.split(r"[,，、]", _txt) if x.strip()]
        return True, items
    return False, None


def note_od_defaults():
    """取「预设默认配置」中保存的一条龙全量字段模板（onedragon_defaults 段）。"""
    try:
        nc = load_note_config()
    except Exception:
        return {}
    od = nc.get("onedragon_defaults") if isinstance(nc, dict) else None
    return od if isinstance(od, dict) else {}


def note_part_presets() -> dict:
    """取「分区预设配置」段：{账号: {分区: {一条龙全量字段: 值}}}。"""
    try:
        nc = load_note_config()
    except Exception:
        return {}
    pp = nc.get("part_presets") if isinstance(nc, dict) else None
    return pp if isinstance(pp, dict) else {}


def note_part_preset(account, part) -> dict:
    """取某账号某分区保存的预设模板（未设置过返回空 dict）。"""
    pp = note_part_presets()
    acc = pp.get(str(account or "").strip())
    if not isinstance(acc, dict):
        return {}
    one = acc.get(str(part or "").strip())
    return one if isinstance(one, dict) else {}


def _od_is_blank(val):
    """模板值是否为空壳（界面留痕但用户没填）。

    note_config.json 的 onedragon_defaults 现在会为「界面上每个可编辑字段」
    都留一条记录（含空值），这样字段不会整键缺失、测试链路不再恒定缺项。
    代价是读取侧必须把空壳当「未设置」：bool / 数字（含 False / 0）是有效
    取值，空串、空白串、空列表、空字典、None 才是空壳。
    """
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    if isinstance(val, (list, tuple, dict, set)):
        return len(val) == 0
    return False


def _od_field_to_text(raw):
    """模板值 → 写入一条龙 json 的文本值（「（空白）」下拉回落为 BetterGI 的 "0"）。"""
    txt = "" if raw is None else str(raw).strip()
    if txt == "（空白）":
        return "0"
    return txt


def _od_dict_to_sections(od):
    """把一条龙模板字典反解为智能便签七分区结构（仅取能归入分区的字段）。"""
    if not isinstance(od, dict) or not od:
        return {}
    _EMPTY_MEANS_UNSET = {("blessed", "team"), ("material", "team"), ("abyss", "team")}
    out = {}
    for part, key, od_key, typ in _ONEDRAGON_NOTE_FIELDS:
        if od_key not in od:
            continue
        val = od.get(od_key)
        if typ is bool:
            out.setdefault(part, {})[key] = bool(val)
            continue
        txt = _od_field_to_text(val)
        if not txt and (part, key) not in _EMPTY_MEANS_UNSET:
            continue
        out.setdefault(part, {})[key] = txt
    if "MinResinToKeep" in od:
        try:
            keep = int(float(od.get("MinResinToKeep")))
        except Exception:
            keep = None
        if keep is not None and keep >= 0:
            out.setdefault("material", {})["resin"] = str(keep)
            out.setdefault("leyline", {})["resin"] = str(keep)
    return out


def note_section_to_od_fields(part, sec):
    """把一个分区的账号级配置（短键 domain/team/resin…）转成一条龙扁平字段模板。

    「复制导入配置」里以某账号的「让用配置分类」为源时，源数据是分区短键
    结构（domain / team / weekly / sunday / resin / craft_country / tp /
    strategy / boss），而落进预设模板走的是一条龙扁平字段名（DomainName /
    PartyName / MinResinToKeep…）。两者不同名，直接拿短键去匹配会一个字段
    都命中不了，表现为「导入 0 项」「秘境和队伍没复制过来」。这里按
    _ONEDRAGON_NOTE_FIELDS 反查短键 → 扁平键，保证这类源也能复制。
    """
    if not isinstance(sec, dict) or not sec:
        return {}
    part = str(part or "").strip()
    out = {}
    for _p, key, od_key, typ in _ONEDRAGON_NOTE_FIELDS:
        if _p != part or key not in sec:
            continue
        val = sec.get(key)
        if typ is bool:
            # 账号配置里的开关可能被历史版本存成字符串（"False" / "0"），
            # 直接 bool(val) 会把它变成 True，这里按文本判定一次
            if isinstance(val, bool):
                out[od_key] = val
            else:
                out[od_key] = str(val).strip().lower() in (
                    "true", "1", "yes", "y", "是", "开", "on")
        else:
            out[od_key] = _od_field_to_text(val)
    # 领奖树脂保留：短键 resin → MinResinToKeep（material / leyline 共用同一字段）
    if part in ("material", "leyline") and "resin" in sec:
        try:
            keep = int(float(sec.get("resin")))
        except Exception:
            keep = None
        if keep is not None and keep >= 0:
            out["MinResinToKeep"] = keep
    return out


def load_onedragon_note_sections(config_name, cfg=None):
    """读取 BetterGI 一条龙配置（OneDragon/<配置名>.json）并反解为智能便签分区。

    仅抽取能映射到七项智能便签的真实字段（DomainName/PartyName/CraftingBenchCountry/
    WeeklyDomainEnabled/MinResinToKeep/SundayEverySelectedValue/SereniteaPotTpType/
    AutoBoss*），空值不返回，避免用空串覆盖用户既有默认配置。励行修远只保留调度组
    配置，不再映射 AdventurersGuildCountry/CompletionAction。返回 {分区: {字段: 值}}；
    无文件/异常/无可映射字段返回 {}。
    """
    p = _note_onedragon_path(config_name, cfg)
    if not p:
        return {}
    try:
        with open(p, "r", encoding="utf-8") as f:
            od = json.load(f)
    except Exception:
        return {}
    if not isinstance(od, dict):
        return {}
    # 队伍类字段：BetterGI 里空串是有效语义（留空=不切换队伍，OneDragon 面板
    # 占位即为「留空不更换」），必须如实反解为空串、不能跳过；否则界面继续显示
    # 旧值（历史上的伪默认「默认队伍」），与 BetterGI 实际配置不一致。
    _EMPTY_MEANS_UNSET = {("blessed", "team"), ("material", "team"), ("abyss", "team")}
    out = {}
    for part, key, od_key, typ in _ONEDRAGON_NOTE_FIELDS:
        if od_key not in od:
            continue
        val = od.get(od_key)
        if typ is bool:
            out.setdefault(part, {})[key] = bool(val)
            continue
        txt = "" if val is None else str(val).strip()
        if not txt:
            if (part, key) in _EMPTY_MEANS_UNSET:
                out.setdefault(part, {})[key] = ""
            continue  # 其它字段空值跳过：不覆盖已有默认
        out.setdefault(part, {})[key] = txt
    # 「周日/限时」下拉 UI 用「（空白）」表示未选；BetterGI 存 "0"，导入时归一
    _mat = out.get("material")
    if isinstance(_mat, dict) and _mat.get("sunday") == "0":
        _mat["sunday"] = "（空白）"
    # 领奖树脂保留：真实字段 MinResinToKeep。BetterGI 里 0 是有效值（不保留树脂），
    # 不能当「未配置」跳过，否则导入后界面仍留着旧值（如 160），看起来像没导入。
    # 只有字段整体缺失或无法解析时才不覆盖。
    if "MinResinToKeep" in od:
        try:
            keep = int(float(od.get("MinResinToKeep")))
        except Exception:
            keep = None
        if keep is not None and keep >= 0:
            out.setdefault("material", {})["resin"] = str(keep)
            # 全局默认弹窗里「合成树脂保留」输入框绑定的是 leyline.resin，
            # material.resin 保存时复用同一输入框的值；只写 material 会导致
            # 界面输入框仍显示旧值（160），并在确定时把旧值反写回 material。
            out.setdefault("leyline", {})["resin"] = str(keep)
    return out


def _find_note_onedragon_tasks(od, keywords):
    """按任务名关键词在 TaskDefinitions 中匹配 uuid 列表。"""
    defs = od.get("TaskDefinitions") or {}
    hits = []
    if not isinstance(defs, dict):
        return hits
    for uid, nm in defs.items():
        try:
            text = str(nm)
        except Exception:
            continue
        if any(k in text for k in keywords):
            hits.append(uid)
    return hits


def _note_section_cfg(account_name, config_name, cfg=None):
    """取账号级智能便签配置；优先账号名，其次 config_name，
    均无则回退「智能便签·预设默认配置」（defaults）。"""
    nc = load_note_config()
    accs = nc.get("accounts") or {}
    if not isinstance(accs, dict):
        accs = {}
    sec = accs.get(str(account_name)) or accs.get(str(config_name)) or {}
    if not isinstance(sec, dict):
        sec = {}
    sec_cfg = sec.get("cfg")
    if isinstance(sec_cfg, dict) and sec_cfg:
        return sec_cfg
    # 账号级无配置：回退「预设默认配置」——defaults 段与 onedragon_defaults
    # 段合并后的基线（界面编辑的是后者，必须以它为最终依据，否则改的配置不生效）
    dft = note_defaults_cfg()
    if isinstance(dft, dict) and dft:
        return dft
    return {}


def note_task_order_preset(account_name, cfg=None):
    """取账号「调整顺序」保存的本地预设（note_config.json 的 task_order 段）。

    这些值只是预设，不写回 BetterGI；执行（应用智能便签配置）时才被消费。
    返回 {"order": [uuid...], "enabled": {uuid: bool}}；无记录返回 {}。
    账号级缺失时回退 global 段。
    """
    try:
        nc = load_note_config()
    except Exception:
        return {}
    to = nc.get("task_order") if isinstance(nc, dict) else None
    if not isinstance(to, dict):
        return {}
    cand = None
    accs = to.get("accounts")
    if isinstance(accs, dict):
        cand = accs.get(str(account_name))
    if not isinstance(cand, dict):
        cand = to.get("global")
    if not isinstance(cand, dict):
        return {}
    out = {}
    order = cand.get("order")
    if isinstance(order, list):
        out["order"] = [str(x) for x in order if isinstance(x, (str, int))]
    en = cand.get("enabled")
    if isinstance(en, dict):
        out["enabled"] = {str(k): bool(v) for k, v in en.items()
                          if isinstance(v, (bool, int))}
    return out


def note_defaults_cfg():
    """取「预设默认配置」基线（note_config.json 的 defaults 段 +
    onedragon_defaults 段合并）。

    这是基线/复位目标：某个分区的触发条件（分区开关关闭、当期无对应活动）
    过期后，把该分区在一条龙里的字段恢复为这里的值；账号未单独配置时同样
    以此作为写盘依据。

    合并顺序：defaults 段（旧七分区结构）在前，onedragon_defaults 段（与
    BetterGI 一条龙字段一一对应的全量模板）覆盖其后——界面编辑的是后者，
    因此以它为最终基线，避免旧值把新手改的配置盖回去。
    """
    try:
        nc = load_note_config()
    except Exception:
        return {}
    if not isinstance(nc, dict):
        return {}
    d = nc.get("defaults")
    base = {}
    if isinstance(d, dict):
        for k, v in d.items():
            base[k] = dict(v) if isinstance(v, dict) else v
    od = nc.get("onedragon_defaults")
    if isinstance(od, dict) and od:
        # 空壳不参与覆盖：模板里每个界面字段都留了记录，空值 update 进去会把
        # defaults 段的真实基线清掉，账号回填时就变成空串了。
        od = {k: v for k, v in od.items() if not _od_is_blank(v)}
        for part, vals in (_od_dict_to_sections(od) or {}).items():
            cur = base.get(part)
            if isinstance(cur, dict):
                nb = dict(cur)
                nb.update(vals)
                base[part] = nb
            else:
                base[part] = dict(vals)
    return base

def apply_smart_note_config(account_name, config_name, cfg=None, log_func=None,
                            flags=None, activity_events=None, dry_run=False,
                            task_order=None, only_parts=None, sections=None,
                            od_fields=None, touch_tasks=True, touch_parts=None):
    """将账号智能便签分区配置应用到 OneDragon json，返回恢复快照。

    快照 {"path": ..., "fields": {字段: 原值}, "task_enabled": {uuid: 原值},
    "task_order": {"old": [...], "new": [...]},
    "expired_reset": {"fields": [...], "task_enabled": [...]},
    "changes": [{...}]}；无配置/无文件/读取异常返回 None，此时绝不写入，
    保证不破坏原文件。恢复请用 restore_smart_note_config。

    触发条件过期（分区开关关闭 / 当期无对应活动）的分区不跳过，而是按
    「预设默认配置」（note_defaults_cfg）复位字段并停用该分区任务；
    这些复位值记在 expired_reset，restore 时不回滚，保持复位后的基线。

    闸门参数（全部可选，缺省保持旧行为）：
    flags          账号七开关 {开关名: bool}；关闭的分区既不启用任务也不写字段
    activity_events 当期活动列表（gather_account_events 的 events）；活动类分区
                   未命中活动则跳过，避免无活动时启用一条龙任务空跑
    dry_run        True 时只计算不落盘，返回快照供预览（changes 里是旧值→新值）
    task_order     「调整顺序」的本地预设 {"order": [uuid...], "enabled": {uuid: bool}}；
                   缺省时自动读 note_config.json 的 task_order 段。仅在此处消费——
                   顺序写入 TaskOrder，开关收敛 TaskEnabledList，不改动源配置。
    only_parts     只处理这些分区（如 ["leyline"]）。给定时范围外分区一律不碰：
                   不写字段、不启停任务、也不按 defaults 复位，且本地「调整顺序」
                   预设不参与。用于分区级测试，避免测一个分区把其余分区连带改写。
    sections       显式指定的七分区字段（{分区: {字段: 值}}）。给定时直接用它作为
                   本次要写入的字段来源，不再读本地已保存的智能便签预设——预设弹窗
                   「测试触发」用它把界面当前值原样落到一条龙配置。
    od_fields      界面上能直接编辑的一条龙原始字段（{字段名: 值}）。七分区语义字段
                   之外的部分（幽境危战执行参数、地脉刷取模式、每日奖励队伍、冒险者
                   协会国家/完成后操作等）由这里原样补齐，类型按目标配置现值对齐；
                   只写目标 json 里已存在的键，不新增字段。
    """
    _lg = log_func or (lambda *_: None)
    _sec_arg = sections if isinstance(sections, dict) and sections else None
    sec = _sec_arg if _sec_arg is not None else _note_section_cfg(
        account_name, config_name, cfg)
    if not sec:
        _lg(f"[便签] 账号「{account_name}」没有智能便签配置，跳过写入一条龙配置")
        return None
    p = _note_onedragon_path(config_name, cfg)
    if not p:
        _lg(f"[便签] 配置「{config_name}」找不到对应的一条龙配置文件，跳过写入")
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            od = json.load(f)
    except Exception as e:
        _lg(f"[便签] 读取一条龙配置文件失败，本次不写入：{p}（错误：{e}）")
        return None
    if not isinstance(od, dict):
        _lg(f"[便签] 一条龙配置内容不是有效对象，本次不写入：{p}")
        return None
    _lg(f"[便签] 开始把智能便签配置写入一条龙配置文件：{p}")
    snapshot = {"path": p, "fields": {}, "changes": []}
    enabled = od.setdefault("TaskEnabledList", {})
    if not isinstance(enabled, dict):
        enabled = {}
        od["TaskEnabledList"] = enabled

    def _snap_field(key):
        if key not in snapshot["fields"]:
            snapshot["fields"][key] = od.get(key)

    def _set_field(key, val):
        _snap_field(key)
        old = od.get(key)
        if old != val:
            snapshot["changes"].append(
                {"scope": "field", "key": key, "old": old, "new": val})
        od[key] = val
        _lg(f"[便签] 写入字段 {key} = {val}")

    # 闸门：先按账号开关剔除关闭的分区，再按当期活动剔除无活动的分区。
    # 被剔除的分区既不启用一条龙任务，也不写对应字段。
    _skip = {}
    _only = set(str(x) for x in only_parts) if only_parts else None
    for part in _NOTE_PART_SWITCH:
        if _only is not None and part not in _only:
            # 分区级测试：范围外分区整体不参与（既不应用，也不按 defaults 复位）
            _skip[part] = "不在本次测试范围"
            continue
        if not _note_flag_on(flags, part):
            _skip[part] = "开关未开启"
    if activity_events is not None:
        for part in _SMART_NOTE_ACTIVITY_KEYWORDS:
            if part in _skip:
                continue
            # 触发方式为「仅手动」的分区主动放弃活动信息：即使当期没有对应活动，
            # 也照常启用任务、写入字段，何时触发由用户手动日期时间决定。
            if _trig_mode(sec.get(part) or {}) == "manual":
                _lg(f"[便签] 分区「{part}」触发方式为仅手动，跳过活动闸门")
                continue
            hit = smart_note_activity_hit(part, activity_events)
            if not hit:
                _skip[part] = "当期无对应活动"
            else:
                # 只用于日志核对：活动日历的 start_time 是公告发布时间，真实起止
                # 在公告正文里（早约 2 天差别），这里把正文时间打出来
                win = smart_note_activity_window(part, log_func=_lg)
                if isinstance(win, dict) and win.get("start_time"):
                    _lg(f"[便签] 分区「{part}」命中当期活动「{hit}」"
                        f"（活动时间 {win.get('start_time')} ~ {win.get('end_time')}）")
                else:
                    _lg(f"[便签] 分区「{part}」命中当期活动「{hit}」")
    for part, why in _skip.items():
        if _only is not None and part not in _only:
            continue
        _lg(f"[便签] 分区「{part}」{why}，跳过该分区")
    snapshot["skipped"] = dict(_skip)

    defs = od.get("TaskDefinitions") or {}
    if not isinstance(defs, dict):
        defs = {}

    # 活动类分区：启用对应一条龙任务（按真实任务名匹配 uuid）
    # 开关快照单独存 task_enabled，避免与顶层字段快照混淆（uuid 属 TaskEnabledList 内）
    # touch_tasks=False 时整段不执行：自动调度链路只负责改配置，不替用户勾选/
    # 取消一条龙任务——任务跑不跑由用户在 BetterGI 里自己配好（有些配置根本
    # 没有这些任务开关项，硬去勾选反而添乱）。
    for part, keywords in (_SMART_NOTE_TASK_KEYWORDS.items() if touch_tasks else ()):
        # touch_parts 给定时只替这些分区勾任务开关：自动链路只需要洞天宝钱
        # 触发时打开尘歌壶任务，不能顺手把别的分区的任务也一起勾上。
        if touch_parts is not None and part not in touch_parts:
            continue
        secp = sec.get(part) or {}
        if part in _skip:
            continue
        # 双模式分区：自行配置 = 交给自定义调度组执行，一条龙任务开关不碰
        if part in _NOTE_PART_DUAL_MODE and _note_part_is_custom(secp):
            _lg(f"[便签] 分区「{part}」为自行配置模式，不启用一条龙任务")
            continue
        if not isinstance(secp, dict) or not secp:
            _lg(f"[便签] 分区「{part}」没有配置，跳过该分区的任务勾选")
            continue
        _uids = _find_note_onedragon_tasks(od, keywords)
        for uid in _uids:
            snapshot.setdefault("task_enabled", {})[uid] = enabled.get(uid, False)
            if not enabled.get(uid, False):
                snapshot["changes"].append(
                    {"scope": "task", "uuid": uid,
                     "name": str(defs.get(uid) or uid),
                     "old": False, "new": True})
            enabled[uid] = True
        if _uids:
            _lg(f"[便签] 分区「{part}」勾选启用 {len(_uids)} 个一条龙任务")
        else:
            _lg(f"[便签] 分区「{part}」没匹配到任何一条龙任务，该分区不会执行")

    # 1) 地脉移涌：合成台国家（树脂保留无真实字段，忽略）
    ley = sec.get("leyline") or {}
    if "leyline" not in _skip and isinstance(ley, dict) and ley.get("craft_country"):
        _set_field("CraftingBenchCountry", str(ley["craft_country"]))

    # 2) 祝圣移涌：圣遗物秘境 + 秘境队伍 + 每周刷取
    bls = sec.get("blessed") or {}
    if "blessed" not in _skip and isinstance(bls, dict):
        if bls.get("domain"):
            _set_field("DomainName", str(bls["domain"]))
        if bls.get("team"):
            _set_field("PartyName", str(bls["team"]))
        if "weekly" in bls:
            _set_field("WeeklyDomainEnabled", bool(bls["weekly"]))

    # 3) 盛材移涌：材料秘境 + 秘境队伍 + 领奖树脂 + 周日/限时
    mat = sec.get("material") or {}
    if "material" not in _skip and isinstance(mat, dict):
        if mat.get("domain"):
            _set_field("DomainName", str(mat["domain"]))
        if mat.get("team"):
            _set_field("PartyName", str(mat["team"]))
        if mat.get("resin"):
            try:
                _set_field("MinResinToKeep", int(float(mat["resin"])))
            except Exception:
                pass
        sunday = str(mat.get("sunday") or "")
        if sunday and sunday not in ("（空白）", "0"):
            _set_field("SundayEverySelectedValue", sunday)

    # 4) 洞天宝钱：进壶方式（仅写真实 BetterGI 枚举，手动不在枚举内则忽略）
    rlm = sec.get("realm") or {}
    if "realm" not in _skip and isinstance(rlm, dict) and rlm.get("tp") in ("地图传送", "尘歌壶道具"):
        _set_field("SereniteaPotTpType", str(rlm["tp"]))

    # 5) 参量质变仪：只有调度组，没有模式开关。便签显示冷却完成时在一条龙
    #    启动前执行该调度组，一条龙配置与任务开关一律不碰。
    prm = sec.get("parametric") or {}
    if "parametric" not in _skip and isinstance(prm, dict) and prm.get("group"):
        _lg(f"[便签] 参量质变仪使用调度组「{prm['group']}」，"
            "便签冷却完成后在一条龙前执行，不改写一条龙开关/字段")

    # 6) 幽境危战：幽境危战队伍 + 首领策略 + 选择 Boss
    absy = sec.get("abyss") or {}
    if "abyss" not in _skip and isinstance(absy, dict):
        if absy.get("team"):
            _set_field("AutoBossTeamName", str(absy["team"]))
        if absy.get("strategy"):
            _set_field("AutoBossStrategyName", str(absy["strategy"]))
        if absy.get("boss"):
            _set_field("AutoBossName", str(absy["boss"]))

    # 7) 励行修远：只有调度组，没有模式开关，也不写一条龙的国家/完成后操作
    #    （这些由调度组自身持有）。便签本周进度 5/5 时在一条龙结束后执行——
    #    跑完一条龙进度才 +1，所以取便签必须排在一条龙之后。
    dil = sec.get("diligence") or {}
    if "diligence" not in _skip and isinstance(dil, dict) and dil.get("group"):
        _lg(f"[便签] 励行修远使用调度组「{dil['group']}」，"
            "便签 5/5 后在一条龙结束后执行，不改写一条龙国家/完成操作字段")

    # 7.5) 界面可直接编辑的一条龙原始字段兜底写入
    # 七分区语义字段只覆盖 10 个键，幽境危战执行参数、地脉刷取模式、每日奖励队伍、
    # 冒险者协会国家/完成后操作这些界面同样能改的字段原先完全没落盘，导致「点了测试
    # 触发但部分配置没改成功」。这里按目标 json 现有键与类型逐字段补齐：
    # 只写已存在的键、只做同类型转换、分闸门照旧剔除被跳过分区。
    # 属于 BetterGI 全局配置（User/config.json）的嵌套字段：「段.字段」这种键在
    # 一条龙 json 里根本不存在，硬写会被 BetterGI 反序列化静默丢弃，导致界面上
    # 明明配了、BetterGI 里仍是空的。这类字段单独收集，最后落到 config.json。
    _bgi_patch = {}
    if isinstance(od_fields, dict) and od_fields:
        _written_od = 0
        _written_cfg = 0
        for _k, _v in od_fields.items():
            _k = str(_k)
            if _k in _OD_PROTECTED_KEYS:
                continue
            if "." in _k:
                _sect, _, _fld = _k.partition(".")
                _sect = _sect.strip()
                _fld = _fld.strip()
                if not _sect or not _fld:
                    continue
                # config.json 里是小驼峰（specifyResinUse），模板历史写法有大驼峰
                _fld = _fld[:1].lower() + _fld[1:]
                _parts = _od_field_parts(_k)
                if _parts and all(_p in _skip for _p in _parts):
                    continue
                if _only is not None and _parts and not (_parts & _only):
                    continue
                # 空壳表示界面上该字段未设置，不覆盖真实配置里的值
                if _v is None or (isinstance(_v, str) and not _v.strip()) or \
                        (isinstance(_v, (list, tuple, dict, set)) and len(_v) == 0):
                    continue
                _bgi_patch.setdefault(_sect, {})[_fld] = _v
                _written_cfg += 1
                continue
            if _k not in od:
                continue
            _parts = _od_field_parts(_k)
            if _parts and all(_p in _skip for _p in _parts):
                continue
            # 空壳（空串/空列表/空字典/None）表示「界面上该字段未设置」，
            # 模板里会为每个界面字段留一条空记录，这里必须跳过，否则会把
            # 真实配置里已有的内容被空值覆盖清掉。bool/数字照常写。
            # 例外：地脉花按星期的「类型/国家」在 BetterGI 里留空表示「使用独立
            # 任务默认设置」，界面选「（空）」是用户主动清空，必须真写空串，
            # 否则 BetterGI 里的旧类型永远退不回默认，两边一直对不上。
            if _k in _OD_EMPTY_OK_KEYS and isinstance(_v, str) \
                    and not _v.strip():
                _cur = od.get(_k)
                if isinstance(_cur, str) and _cur:
                    _set_field(_k, "")
                    _written_od += 1
                continue
            if _v is None or (isinstance(_v, str) and not _v.strip()) or \
                    (isinstance(_v, (list, tuple, dict, set)) and len(_v) == 0):
                continue
            if _only is not None and _parts and not (_parts & _only):
                continue
            _cur = od.get(_k)
            _ok, _val = _od_value_like(_cur, _v)
            if not _ok:
                _lg(f"[便签] 字段 {_k} 的界面值 {_v!r} 与配置类型不符，跳过")
                continue
            if _cur == _val:
                continue
            _set_field(_k, _val)
            _written_od += 1
        if _written_od:
            _lg(f"[便签] 补齐一条龙界面字段 {_written_od} 项")
        if _written_cfg:
            _lg(f"[便签] 待写入 BetterGI 全局配置的字段 {_written_cfg} 项")

    # 7.6) 幽境危战执行参数：照抄 BetterGI「自动幽境危战」独立任务的 C# 配置
    #      （User/config.json 的 autoStygianOnslaughtConfig 段，共 10 项）。
    #      存在本账号 abyss 分区的 stygian 子段，键为「段.字段」点号键，
    #      与 7.5) 的 config.json 字段同一口径、同一落盘通道（7b 段合并写入）。
    #      只在 abyss 分区未被闸门跳过时收集——归属映射见 _OD_NESTED_PARTS，
    #      其它场景（地脉/祝圣/盛材/洞天/质变仪/励行修远）一律不写这 10 项。
    if "abyss" not in _skip and isinstance(absy, dict):
        _sty = absy.get("stygian")
        if isinstance(_sty, dict) and _sty:
            _n_sty = 0
            for _sk, _sv in _sty.items():
                _sk = str(_sk)
                if not _sk.startswith(_STYGIAN_CFG_SECT + "."):
                    continue
                _sf = _sk.partition(".")[2].strip()
                # 空壳＝界面上没填：跳过不写，避免用空值盖掉 BetterGI 现有设置
                if not _sf or _od_is_blank(_sv):
                    continue
                _bgi_patch.setdefault(_STYGIAN_CFG_SECT, {})[_sf] = _sv
                _n_sty += 1
            if _n_sty:
                _lg(f"[便签] 幽境危战执行参数 {_n_sty} 项"
                    "待写入 BetterGI 全局配置")

    # 7.7) 幽境危战执行参数兜底：上面 7.6) 只从 sec 的 abyss.stygian 取，而
    #      自动/定时链路传给本函数的 sec 来自 note_defaults_cfg()，那里被
    #      _od_dict_to_sections 按七分区白名单过滤，点号键会被整条丢弃，
    #      结果是「预设默认配置里填了、自动执行时 BetterGI 里没变」。
    #      这里直接从预设模板原文（onedragon_defaults 段 + sec 顶层的点号键）
    #      再收一遍，只补 7.5)/7.6) 没写过的字段，不覆盖界面当前值。
    if "abyss" not in _skip and (_only is None or "abyss" in _only):
        _tpl_pool = {}
        try:
            _tpl_pool.update(note_od_defaults() or {})
        except Exception:
            pass
        if isinstance(sec, dict):
            for _tk, _tv in sec.items():
                if isinstance(_tk, str) and _tk.startswith(_STYGIAN_CFG_SECT + "."):
                    _tpl_pool.setdefault(_tk, _tv)
        _n_tpl = 0
        for _tk, _tv in _tpl_pool.items():
            if not isinstance(_tk, str) \
                    or not _tk.startswith(_STYGIAN_CFG_SECT + "."):
                continue
            _tf = _tk.partition(".")[2].strip()
            if not _tf or _od_is_blank(_tv):
                continue
            _node = _bgi_patch.setdefault(_STYGIAN_CFG_SECT, {})
            if _tf in _node:
                continue
            _node[_tf] = _tv
            _n_tpl += 1
        if _n_tpl:
            _lg(f"[便签] 幽境危战执行参数 {_n_tpl} 项"
                "按预设默认配置补齐")

    # 8) 「调整顺序」的本地预设：顺序写 TaskOrder、开关收敛 TaskEnabledList。
    #    这些预设只在这里消费（触发执行时应用），源配置的 task_order 段不受影响。
    #    被闸门剔除（开关关闭 / 当期无活动）的分区任务不因预设 True 而被启用。
    # 显式传入的 task_order（预设弹窗「测试触发」带左列顺序/开关）即使只应用
    # 单个分区也要落地；没传时沿用旧口径——分区测试不碰顺序/开关。
    if isinstance(task_order, dict):
        preset = task_order
        _ord_src = "界面当前值"
    elif _only is not None:
        preset = {}
        _ord_src = "本地预设"
    else:
        preset = note_task_order_preset(account_name, cfg)
        _ord_src = "本地预设"
    p_order = preset.get("order") if isinstance(preset.get("order"), list) else []
    p_en = preset.get("enabled") if isinstance(preset.get("enabled"), dict) else {}
    # 预设 key 有两种：账号级存 uuid，全局默认段（task_order.global）存任务名
    # （跨账号 uuid 不同，只能按名匹配）。任务名统一按 TaskDefinitions 反查为
    # uuid，两套预设并存、互不覆盖；匹配不上的 key 交由下面循环自然跳过。
    _nm2u = {}
    for _u, _n in (defs or {}).items():
        _nm2u.setdefault(str(_n), str(_u))

    def _pre_u(k):
        k = str(k)
        return k if k in defs else _nm2u.get(k, "")

    if p_order:
        p_order = [_pre_u(u) for u in p_order]
    if p_en:
        _pe = {}
        for _k, _v in p_en.items():
            _u = _pre_u(_k)
            if _u:
                _pe[_u] = bool(_v)
        p_en = _pe
    if p_order or p_en:
        _gated = set()
        for part in _skip:
            _gated.update(_find_note_onedragon_tasks(
                od, _SMART_NOTE_TASK_KEYWORDS.get(part) or []))
        # 顺序：本地有效 uuid 保序在前，其余原顺序任务按原相对顺序追加在后
        _valid = []
        for u in p_order:
            u = str(u)
            if u in defs and u not in _valid:
                _valid.append(u)
        if _valid:
            _old_order = od.get("TaskOrder")
            _known = set(_valid)
            _rest = []
            for u in (_old_order if isinstance(_old_order, list) else []):
                if isinstance(u, (str, int)):
                    u = str(u)
                    if u in defs and u not in _known:
                        _known.add(u)
                        _rest.append(u)
            _new_order = _valid + _rest
            if _old_order != _new_order:
                snapshot["task_order"] = {"old": _old_order, "new": _new_order}
                snapshot["changes"].append(
                    {"scope": "order", "old": _old_order, "new": _new_order})
                od["TaskOrder"] = _new_order
                _lg(f"[便签] 按{_ord_src}写入执行顺序（{len(_new_order)} 个任务）")
        # 开关：本地 False 强制关闭；本地 True 在闸门未剔除时启用
        _on = _off = _skip_gated = 0
        for u, want in p_en.items():
            u = str(u)
            if u not in defs:
                continue
            want = bool(want)
            if want and u in _gated:
                _skip_gated += 1
                continue
            if bool(enabled.get(u, False)) != want:
                snapshot.setdefault("task_enabled", {})[u] = enabled.get(u, False)
                snapshot["changes"].append(
                    {"scope": "task", "uuid": u,
                     "name": str(defs.get(u) or u),
                     "old": bool(enabled.get(u, False)), "new": want})
                enabled[u] = want
                if want:
                    _on += 1
                else:
                    _off += 1
        if _on or _off:
            _lg(f"[便签] 按{_ord_src}收敛任务开关：启用 {_on} 个、关闭 {_off} 个")
        if _skip_gated:
            _lg(f"[便签] {_skip_gated} 个任务属开关关闭/当期无活动的分区，"
                "本地预设的启用不落地")

    # 9) 触发条件已过期的分区（开关关闭 / 当期无对应活动）：按「预设默认配置」
    #    复位该分区的字段与任务开关。默认初始配置就是这里的复位目标——不是
    #    「跳过不动」，否则上次活动写进去的值会一直残留。
    if _skip:
        _dft = note_defaults_cfg()
        # 过期复位属「稳定基线」，执行结束不被快照回滚（否则又会退回上次活动的值）
        _exp = snapshot.setdefault("expired_reset", {"fields": [], "task_enabled": []})
        # 要让位给仍然有效的分区：blessed/material 共用 DomainName/PartyName，
        # 若该字段已被有效分区写入，过期分区不得再把它改回初始值。
        _active_written = set(snapshot["fields"].keys())
        for part, why in _skip.items():
            if _only is not None and part not in _only:
                continue  # 分区级测试：范围外分区不复位，保持原样
            base = _dft.get(part)
            if not isinstance(base, dict):
                base = {}
            _n_reset = 0
            for _p, key, od_key, typ in _ONEDRAGON_NOTE_FIELDS:
                if _p != part or key not in base:
                    continue
                if od_key in _active_written or od_key in _exp["fields"]:
                    continue  # 已被有效分区写入 / 已被更早的过期分区复位
                raw = base.get(key)
                if typ is bool:
                    _set_field(od_key, bool(raw))
                    _exp["fields"].append(od_key)
                    _n_reset += 1
                    continue
                txt = "" if raw is None else str(raw).strip()
                if txt == "（空白）":
                    # 初值里的「（空白）」表示该下拉未选；BetterGI 实际存 "0"
                    # （导入时把 "0" 归一为「（空白）」），复位写 "0" 形成闭环
                    txt = "0"
                if not txt:
                    continue
                _set_field(od_key, txt)
                _exp["fields"].append(od_key)
                _n_reset += 1
            # 模板里该分区的其余一条龙字段同样按「预设默认配置」复位：
            # 模板覆盖一条龙全部可编辑字段，不止上面那 13 个可反解字段。
            # 只写模板里有值、且原配置本来就有该字段的项（不新增字段），
            # 值一致时跳过，避免无谓写盘。
            _od_tpl = note_od_defaults()
            _dft_names = set(_od_part_field_names(part))
            for _pfx in (_OD_PART_FIELDS_PREFIX.get(part) or ()):
                _dft_names.update(_k for _k in _od_tpl if str(_k).startswith(_pfx))
            for _fk in sorted(_dft_names):
                if _fk in _active_written or _fk in _exp["fields"]:
                    continue
                if _fk not in _od_tpl or _fk not in od:
                    continue
                _raw = _od_tpl.get(_fk)
                _old = od.get(_fk)
                if isinstance(_raw, bool):
                    if bool(_old) == _raw:
                        continue
                    _set_field(_fk, _raw)
                elif isinstance(_raw, (list, dict)):
                    if _old == _raw:
                        continue
                    _set_field(_fk, _raw)
                else:
                    _txt = _od_field_to_text(_raw)
                    if not _txt or str(_old) == _txt:
                        continue
                    _set_field(_fk, _txt)
                _exp["fields"].append(_fk)
                _n_reset += 1

            # 领奖树脂保留跑在 _ONEDRAGON_NOTE_FIELDS 之外（0 视为未配置）
            if part == "material" and base.get("resin") \
                    and "MinResinToKeep" not in _exp["fields"]:
                try:
                    _set_field("MinResinToKeep", int(float(base["resin"])))
                    _exp["fields"].append("MinResinToKeep")
                    _n_reset += 1
                except Exception:
                    pass
            # 过期分区内的任务一律不启用，清掉上次活动残留的 True
            # touch_tasks=False 时同样不碰（见上方说明）
            _n_off = 0
            for uid in (_find_note_onedragon_tasks(
                    od, _SMART_NOTE_TASK_KEYWORDS.get(part) or [])
                    if touch_tasks else ()):
                if enabled.get(uid, False):
                    snapshot.setdefault("task_enabled", {})[uid] = True
                    snapshot["changes"].append(
                        {"scope": "task", "uuid": uid,
                         "name": str(defs.get(uid) or uid), "old": True,
                         "new": False})
                    enabled[uid] = False
                    _exp["task_enabled"].append(uid)
                    _n_off += 1
            if _n_reset or _n_off:
                _lg(f"[便签] 分区「{part}」{why}，已按预设默认配置复位 "
                    f"{_n_reset} 个字段、停用 {_n_off} 个任务")
            else:
                _lg(f"[便签] 分区「{part}」{why}，预设默认配置里没有该分区"
                    "可复位的字段，保持原样")

    # 7b) BetterGI 全局配置（User/config.json）的嵌套字段单独落盘：这些是自动
    #     秘境的领奖树脂设定、分解圣遗物星级、奖励识别、培养计划刷取设置等，
    #     一条龙配置文件里没有对应属性，只能写 config.json 才会生效。
    _cfg_written = False
    if _bgi_patch:
        _cfg_p = bettergi_config_path(cfg)
        snapshot["cfg_path"] = _cfg_p
        if dry_run:
            snapshot["cfg_dry_patch"] = _bgi_patch
            snapshot["written"] = False
            snapshot["dry_run"] = True
            _lg(f"[便签] 预览模式（dry_run），BetterGI 全局配置本次不写入：{_cfg_p}")
        elif not _cfg_p:
            _lg("[便签] 未找到 BetterGI User/config.json，全局配置字段未写入")
        else:
            _okc, _cfg_old, _errc = write_bgi_config_sections(
                _bgi_patch, cfg, log_func=_lg)
            if not _okc:
                _lg(f"[便签] 写入 BetterGI 全局配置失败：{_errc}")
            elif _cfg_old:
                snapshot["cfg_fields"] = _cfg_old
                _cfg_written = True
                _n_cfg = sum(len(v) for v in _cfg_old.values())
                snapshot["changes"].append(
                    {"scope": "bgi_config", "path": _cfg_p, "count": _n_cfg})

    if not snapshot["fields"] and not snapshot.get("task_enabled") \
            and not snapshot.get("task_order") and not _cfg_written:
        _lg(f"[便签] 本次没有产生任何需要写入的改动，跳过写回：{p}")
        if dry_run:
            snapshot["written"] = False
            snapshot["dry_run"] = True
            return snapshot
        return None
    if dry_run:
        _lg(f"[便签] 预览模式（dry_run），本次不写入文件：{p}")
        snapshot["written"] = False
        snapshot["dry_run"] = True
        return snapshot
    if not _save_json_safe(p, od, backup=False):
        _lg(f"[便签] 写回一条龙配置失败：{p}（详见 config_errors.log）")
        return None
    _lg(f"[便签] 已写入 {len(snapshot['fields'])} 个字段、"
        f"{len(snapshot.get('task_enabled') or {})} 个任务开关"
        f"{'、执行顺序' if snapshot.get('task_order') else ''}，配置文件：{p}")
    snapshot["written"] = True
    return snapshot


def restore_smart_note_to_defaults(account_name, config_name, cfg=None,
                                   log_func=None, dry_run=False,
                                   parts=None, touch_tasks=True):
    """把一条龙配置恢复成「预设默认配置」（defaults 段）的基线值。

    复用与「触发条件过期复位」完全相同的实现：把 defaults 里真实存在的分区
    一律视为触发条件已过期（开关全部关闭），由 apply_smart_note_config 按
    defaults 复位这些分区的字段；defaults 里没有的分区完全不动。
    不需要网络、不看当期活动。

    parts 给定时只处理这些分区（按分区粒度恢复）；touch_tasks=False 时不改
    OneDragon 的任务启用开关（自动调度链路专用）。

    返回恢复快照（结构与 apply_smart_note_config 一致）。注意复位写回记在
    expired_reset 里，属稳定基线，restore_smart_note_config 不会把它撤回。
    """
    _lg = log_func or (lambda *_: None)
    dft = note_defaults_cfg()
    _want = set(parts) if parts else None
    parts = [p for p in _NOTE_PART_SWITCH
             if isinstance(dft.get(p), dict) and dft.get(p)
             and (_want is None or p in _want)]
    if not parts:
        _lg("[便签] 预设默认配置里没有任何分区可恢复，本次不写入")
        return None
    _lg("[便签] 按预设默认配置恢复分区：" + "、".join(parts))
    flags = {name: False for name in _NOTE_PART_SWITCH.values()}
    return apply_smart_note_config(
        account_name, config_name, cfg=cfg, log_func=log_func, flags=flags,
        activity_events=None, dry_run=dry_run, only_parts=parts,
        touch_tasks=touch_tasks)


def restore_bgi_config_sections(path, fields, log_func=None):
    """把快照里的 {段: {字段: 原值}} 还原进 BetterGI User/config.json。

    只还原快照点名的字段，不动其余内容；原值为 None 表示写入前该键缺失，
    还原时直接删除，避免留下我们自己造出来的键。
    """
    _lg = log_func or (lambda *_: None)
    if not path or not isinstance(fields, dict) or not fields:
        return False
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as e:
        _lg(f"[便签] 还原时读取 BetterGI 配置失败：{path}（错误：{e}）")
        return False
    if not isinstance(data, dict):
        _lg(f"[便签] 还原时 BetterGI 配置不是有效对象，跳过：{path}")
        return False
    changed = False
    _skipped_sty = False
    for sect, kv in fields.items():
        # 幽境危战执行参数（autoStygianOnslaughtConfig 段）只应用、不还原：
        # 这 10 项是账号本地存的方案配置，执行时写进 BetterGI 生效即可，
        # 跑完回滚会把刚应用的值又抹回旧值，等于白写。
        if sect == _STYGIAN_CFG_SECT:
            _skipped_sty = True
            continue
        node = data.get(sect)
        if not isinstance(node, dict) or not isinstance(kv, dict):
            continue
        for fld, old in kv.items():
            if old is None:
                if fld in node:
                    node.pop(fld, None)
                    changed = True
            elif node.get(fld) != old:
                node[fld] = old
                changed = True
    if _skipped_sty:
        _lg("[便签] 幽境危战执行参数只应用不还原，本次跳过该段回滚")
    if not changed:
        _lg(f"[便签] BetterGI 配置没有需要还原的字段，保持原样：{path}")
        return True
    if not _save_json_safe(path, data, backup=False):
        _lg(f"[便签] 还原时写回 BetterGI 配置失败：{path}（详见 config_errors.log）")
        return False
    _lg(f"[便签] 已还原 BetterGI 全局配置：{path}")
    return True


def restore_smart_note_config(snapshot, log_func=None):
    """按快照回写 OneDragon json 涉及字段原值。快照为空/异常静默跳过。

    BetterGI 全局配置（User/config.json）与一条龙 json 是两套文件，还原也分开走：
    任一侧无效都不能挡住另一侧回滚。
    """
    _lg = log_func or (lambda *_: None)
    if not snapshot:
        _lg("[便签] 没有需要还原的一条龙配置改动，跳过还原")
        return
    _cfg_p = snapshot.get("cfg_path")
    _cfg_fields = snapshot.get("cfg_fields") or {}
    if _cfg_p and _cfg_fields and os.path.isfile(_cfg_p):
        restore_bgi_config_sections(_cfg_p, _cfg_fields, log_func=_lg)
    p = snapshot.get("path")
    fields = snapshot.get("fields") or {}
    _te = snapshot.get("task_enabled") or {}
    _tord = snapshot.get("task_order")
    if not p or not (fields or _te or isinstance(_tord, dict)) or not os.path.isfile(p):
        _lg("[便签] 还原快照无效或配置文件已不存在，跳过还原")
        return
    try:
        with open(p, "r", encoding="utf-8") as f:
            od = json.load(f)
    except Exception as e:
        _lg(f"[便签] 还原时读取一条龙配置失败：{p}（错误：{e}）")
        return
    if not isinstance(od, dict):
        _lg(f"[便签] 还原时配置内容不是有效对象，跳过还原：{p}")
        return
    changed = False
    # 先恢复本地预设写入的 TaskOrder 原值（原本无该键则删回缺失状态）
    if isinstance(_tord, dict):
        _old = _tord.get("old")
        if _old is None:
            if "TaskOrder" in od:
                od.pop("TaskOrder", None)
                changed = True
        elif od.get("TaskOrder") != _old:
            od["TaskOrder"] = _old
            changed = True
    # 过期复位（触发条件已过期，按预设默认配置写回的字段/任务）不回滚：
    # 它们就是复位后的稳定基线，回滚只会退回上次活动留下的值。
    _exp = snapshot.get("expired_reset") or {}
    _exp_f = set(_exp.get("fields") or [])
    _exp_t = set(_exp.get("task_enabled") or [])
    # 再恢复 TaskEnabledList 内的任务开关原值
    te = snapshot.get("task_enabled") or {}
    if te and isinstance(od.get("TaskEnabledList"), dict):
        tel = od["TaskEnabledList"]
        for uid, v in te.items():
            if uid in _exp_t:
                continue
            if uid in tel:
                tel[uid] = v
            elif v is not None:
                tel[uid] = v
            changed = True
    # 再恢复顶层字段原值
    fields = snapshot.get("fields") or {}
    for k, v in fields.items():
        if k in _exp_f:
            continue
        if k in od:
            od[k] = v
            changed = True
        elif v is not None:
            od[k] = v
            changed = True
    if not changed:
        _lg(f"[便签] 没有需要还原的字段，配置文件保持原样：{p}")
        return
    if not _save_json_safe(p, od, backup=False):
        _lg(f"[便签] 还原时写回一条龙配置失败：{p}（详见 config_errors.log）")
        return
    _lg(f"[便签] 已还原一条龙配置：{p}")


def _no_window_kwargs():
    """静默执行子进程的通用参数：不创建控制台窗口，不发焦点。

    所有 tasklist/taskkill/powershell/explorer 之类的短命子进程都必须带，
    否则 Windows 会为每次调用新建一个控制台窗口，任务栏上闪一下。
    """
    kw = {}
    if os.name != "nt":
        return kw
    try:
        kw["creationflags"] = getattr(_subprocess, "CREATE_NO_WINDOW", 0x08000000)
    except Exception:
        pass
    try:
        si = _subprocess.STARTUPINFO()
        si.dwFlags |= _subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kw["startupinfo"] = si
    except Exception:
        pass
    return kw


def _list_procs_by_name(name):
    if _HAS_PSUTIL:
        return [p for p in psutil.process_iter(["pid", "name"])
                if p.info.get("name", "").lower() == name.lower()]
    return []


def find_proc(name):
    """返回匹配进程 PID 列表（psutil 缺失时用 tasklist 兜底）。"""
    if _HAS_PSUTIL:
        return [p.info["pid"] for p in _list_procs_by_name(name)]
    try:
        out = _subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, **_no_window_kwargs())
        pids = []
        for line in out.stdout.strip().splitlines():
            parts = line.strip('"').split('","')
            if len(parts) >= 2 and parts[0].lower() == name.lower():
                pid = _re.sub(r"\D", "", parts[1])
                if pid:
                    pids.append(int(pid))
        return pids
    except Exception:
        return []


# ============================================================================
# 退出语义开关：主程序进入"关闭/退出"流程时置 True。
# 置位后 kill_proc 一律跳过——退出＝只中断本进程，不关原神/BetterGI/胡桃/TG，
# 也不做任何收尾清理。仅由 main.py 的 closeEvent/_quit_app 在退出时置位。
# ============================================================================
PROCESS_EXIT_LOCKED = False


def lock_process_ops():
    """主程序退出时调用：此后任何 kill_proc 都不再真正结束外部进程。"""
    global PROCESS_EXIT_LOCKED
    PROCESS_EXIT_LOCKED = True


def _close_proc_windows(pid):
    """向指定进程的所有顶层窗口发 WM_CLOSE，请其自行退出（顺带由它自己摘掉托盘图标）。

    返回已投递的窗口数。用 PostMessage 而非 SendMessage：目标程序正忙时不会卡住本线程。
    """
    import ctypes
    n = 0
    try:
        user32 = ctypes.windll.user32
        WM_CLOSE = 0x0010
        target_pid = int(pid)
        wndproc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _lparam):
            nonlocal n
            try:
                wpid = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
                if wpid.value == target_pid:
                    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                    n += 1
            except Exception:
                pass
            return True

        user32.EnumWindows(wndproc(_cb), 0)
    except Exception:
        return n
    return n


def _log1(log_func, msg, lv="info"):
    """按「单参优先、双参兜底」调用日志回调。

    本模块历史遗留两种回调约定：log_func(msg) 与 log_func(lv, msg)。
    同一个回调被透传给不同消费者时极易踩签名（典型：双参 lambda 传给
    单参的 kill_proc，报 missing argument 't'），统一经此转发。
    """
    if not log_func:
        return
    try:
        log_func(msg)
    except TypeError:
        try:
            log_func(lv, msg)
        except Exception:
            pass
    except Exception:
        pass


def _log2(log_func, lv, msg):
    """按「双参优先、单参兜底」调用日志回调，用于声明为双参约定的函数。"""
    if not log_func:
        return
    try:
        log_func(lv, msg)
    except TypeError:
        try:
            log_func(msg)
        except Exception:
            pass
    except Exception:
        pass


def _proc_cpu_seconds(names):
    """累计给定进程名（小写）占用的 CPU 秒数（user+system）。

    用途：执行期卡死判定时区分「真卡死」与「正常但安静」。实测 BetterGI 走自动剧情
    时日志可连续 8~14 分钟不写一行，但进程仍在截图/OCR，CPU 持续增长；真卡死（脚本
    线程等待截图或 IPC 无响应）时 CPU 增量为 0。
    psutil 不可用时返回 None，调用方据此退回纯日志判定。
    """
    if not _HAS_PSUTIL:
        return None
    total = 0.0
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                nm = (proc.info.get("name") or "").lower()
                if nm not in names:
                    continue
                ct = proc.cpu_times()
                total += float(ct.user) + float(ct.system)
            except Exception:
                continue
    except Exception:
        return None
    return total


# ---------------------------------------------------------------- 画面轴（卡死判定辅助）
_HANG_ACT_SIM = 0.80    # 画面相似度低于此值 → 画面明显在动（判定为"活着"）
_HANG_FREE_SIM = 0.95   # 画面相似度高于此值 → 画面冻结（配合 CPU 无活动判死）


def _hang_genshin_hwnd():
    """轻量查找原神窗口句柄（排除 BetterGI 自身与 AutoPilotKit 窗口）；找不到返回 0。"""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return 0
    try:
        user32 = ctypes.windll.user32
    except Exception:
        return 0
    found = {"hwnd": 0}
    _PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lp):
        try:
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value or ""
        except Exception:
            return True
        tl = title.lower()
        if (("原神" in title) or ("yuanshen" in tl) or ("genshin impact" in tl)) \
                and ("bettergi" not in tl) and ("更好的原神" not in title) \
                and ("autopilotkit" not in tl):
            found["hwnd"] = int(hwnd)
            return False
        return True

    try:
        user32.EnumWindows(_PROC(_cb), 0)
    except Exception:
        return 0
    return found["hwnd"]


def _hang_frame_small(hwnd):
    """抓原神窗口画面并缩成 128x72 灰度小图；失败返回 None。"""
    if not hwnd:
        return None
    try:
        img, _rect = _lg_grab(hwnd)
    except Exception:
        return None
    if img is None:
        return None
    try:
        import numpy as np
        from PIL import Image
        gray = Image.fromarray(img).convert("L").resize((128, 72))
        return np.asarray(gray, dtype=np.uint8)
    except Exception:
        return None


def _hang_frame_sim(prev, cur):
    """两张小灰度图的相似度（0~1）。

    按 16x9 分块：块平均灰度差 <=5 且块内 80% 像素灰度差 <=10 记该块"相似"。
    实测依据：原神待机呼吸/粒子/水面会让帧帧都不同，"逐块完全相同"永远不成立，
    所以只能用相似度阈值判"算不算动了"。
    """
    try:
        import numpy as np
        if prev is None or cur is None or prev.shape != cur.shape:
            return None
        h, w = prev.shape
        bh, bw = h // 9, w // 16
        if bh < 1 or bw < 1:
            return None
        a = prev[:bh * 9, :bw * 16].astype(np.int16).reshape(9, bh, 16, bw)
        b = cur[:bh * 9, :bw * 16].astype(np.int16).reshape(9, bh, 16, bw)
        am = a.mean(axis=(1, 3))
        bm = b.mean(axis=(1, 3))
        frac = (np.abs(a - b) <= 10).mean(axis=(1, 3))
        same = (np.abs(am - bm) <= 5) & (frac >= 0.8)
        return float(same.mean())
    except Exception:
        return None


def kill_proc(name, log_func=None, stop_event=None, wait_exit=10, graceful=True,
              close_grace=3):
    """结束指定名称进程（graceful=True 先 WM_CLOSE 请其自行退出，超时再强杀；False 直接强杀）。

    graceful 的真实语义是「先给目标程序一次自己退出的机会」：先向它的全部顶层窗口
    发 WM_CLOSE，程序走正常退出流程，连带执行 Shell_NotifyIcon(NIM_DELETE) 摘掉自己
    的托盘图标；只有它赖着不退才 terminate/kill。Windows 上 psutil.terminate() 本质
    就是 TerminateProcess，进程毫无善后机会，任务栏就会留下「鼠标划过才消失」的僵尸
    图标，所以绝不能一上来就 terminate。
    close_grace: 发出 WM_CLOSE 后最多等几秒；没有窗口可发的进程直接跳过等待，不拖慢流程。

    PROCESS_EXIT_LOCKED 为 True 时（主程序已在退出流程）直接跳过：
    退出语义＝只中断本进程，绝不因为收尾流程去结束外部软件。
    """
    log_func = log_func or (lambda *_: None)
    if PROCESS_EXIT_LOCKED:
        return True
    if _HAS_PSUTIL:
        if not graceful:
            for p in _list_procs_by_name(name):
                try:
                    p.kill()
                except Exception:
                    pass
            return True
        # 第一步：先请目标程序自己关窗口（WM_CLOSE），让它走正常退出流程并自行摘掉托盘图标。
        # 这一步是幽灵图标的根治点：TerminateProcess 一上，程序就再没有机会调
        # Shell_NotifyIcon(NIM_DELETE)，图标只能等 explorer 在鼠标划过时惰性清理。
        sent_total = 0
        for p in _list_procs_by_name(name):
            try:
                sent_total += _close_proc_windows(p.pid)
            except Exception:
                pass
        if sent_total and log_func:
            _log1(log_func, "[%s] 已请求关闭 %d 个窗口，等待自行退出…" % (name, sent_total))
        grace_deadline = _time.time() + max(0.0, float(close_grace))
        while sent_total and _time.time() < grace_deadline:
            if not _list_procs_by_name(name):
                return True
            if stop_event is not None and stop_event.is_set():
                break  # 停止任务时不为它多等，直接进入强杀
            _time.sleep(0.3)
        # 第二步：仍未退出，terminate（TerminateProcess）后继续等
        for p in _list_procs_by_name(name):
            try:
                p.terminate()
            except Exception:
                pass
        deadline = _time.time() + wait_exit
        while _time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return False
            if not _list_procs_by_name(name):
                return True
            _time.sleep(0.3)
        for p in _list_procs_by_name(name):
            try:
                p.kill()
            except Exception:
                pass
        return not _list_procs_by_name(name)
    try:
        # 无 psutil：先发不带 /F 的关闭请求（等价于请各窗口 WM_CLOSE），再强杀兜底
        _subprocess.run(["taskkill", "/IM", name, "/T"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                        **_no_window_kwargs())
        if close_grace > 0:
            _time.sleep(min(float(close_grace), 2.0))
        _subprocess.run(["taskkill", "/IM", name, "/T", "/F"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                        **_no_window_kwargs())
        return True
    except Exception:
        return False


def kill_tray_proc(name, log_func=None, close_grace=2, wait_exit=5):
    """关闭「带托盘图标」的桌面程序（BetterGI / 胡桃工具箱 / TeyvatGuide）。

    这几类程序被 TerminateProcess 强杀时会留下僵尸托盘图标（鼠标划过才消失），
    所以统一走 kill_proc(graceful=True)：先 WM_CLOSE 请它自己走正常退出流程，
    由它自己调 Shell_NotifyIcon(NIM_DELETE) 摘图标，赖着不退才强杀兜底。

    两点刻意设计：
    1) 不接收 stop_event：手动停止时 stop_event 早已置位，若透传进去，
       kill_proc 的优雅等待会被立刻 break，等于又退回强杀老路。
    2) close_grace 默认 2 秒：停止流程要串行关好几个进程，太长会让「停止」
       等上十几秒；2 秒足够程序响应 WM_CLOSE 并开始退出。

    注意：若程序自身设置成「关闭窗口即最小化到托盘」，WM_CLOSE 不会让它退出，
    随后仍是强杀，图标可能残留——那属于程序侧设置，不在本函数职责内。
    """
    return kill_proc(name, log_func=log_func, stop_event=None,
                     wait_exit=wait_exit, graceful=True, close_grace=close_grace)


# --- 托盘残留异步清理 --------------------------------------------------------
_TRAY_CLEAN_LOCK = threading.Lock()
_TRAY_CLEAN_LAST = [0.0]


def async_clean_tray_residue(log_func=None, extra_exes=None,
                             delay=2.0, min_interval=60.0,
                             restart_explorer=False, protect_running=True):
    """异步清理托盘残留僵尸图标，不阻塞调用线程、不影响任务耗时。

    为什么必须异步：清理若需要重启 explorer 时，全程 3~8 秒且含多次 sleep。
    若在收尾流程里同步调用，这段耗时会被算进任务总时长，正是要避免的。

    为什么用独立子进程而不是本进程线程：本进程退出时 daemon 线程会被直接掐断，
    若恰好停在「explorer 已结束、还没拉起」的窗口内，会留下裸桌面。子进程做成
    detached，本进程退出不影响它跑完。

    restart_explorer：是否在清理后重启资源管理器，默认 False（设置项
    restart_explorer_after_clean 默认关闭）。只在收尾失败/异常时由调用方传 True。
    即便传 True 也不是每次都重启：清理模块内部还要求「本次真删到了僵尸按钮」
    且「距上次重启满 30 分钟」才会重启一次，避免频繁重启把托盘反复拆掉重建。

    min_interval：默认 60 秒内最多触发一次。清理本身已改成不重启 explorer，
    代价很小，窗口放窄是为了少漏清（一轮任务连跑数次也不至于反复折腾）。

    log_func：仅为兼容既有调用签名保留，清理过程不输出任何日志（不打 UI 日志、
    不写 tray_clean_*.log，子进程 stdout/stderr 一律丢弃）。

    protect_running：存活保护，默认 True，与 clean_tray_zombies 同名参数同义。
    目标程序当前还活着就保留它的托盘图标与注册表记录，只清「已经退出」的残留。
    本函数是本项目所有托盘清理的唯一出口，线程分支与子进程分支都按这个值走，
    调用方（手动停止 / 正常收尾 / 异常兜底 / 调度器任务 / 定时任务）一处不漏。

    返回是否真正发起了清理（未发起时返回 False，调用方无需处理）。
    """
    now = _time.time()
    with _TRAY_CLEAN_LOCK:
        if min_interval > 0 and (now - _TRAY_CLEAN_LAST[0]) < min_interval:
            return False
        _TRAY_CLEAN_LAST[0] = now

    # 打包成 exe 后 sys.executable 是程序本体，没法再起一个 python 解释器跑 .py
    # 脚本，所以改为在本进程里用「非 daemon 线程」执行：非 daemon 线程在解释器
    # 退出时会被 join，主流程结束也会把清理跑完，不会停在删一半的中间态。
    if getattr(sys, "frozen", False):
        def _run_inproc():
            try:
                _time.sleep(max(0.0, delay))
                import tray_zombie_cleaner as _tzc
                # protect_running：只处理「进程已经退出」的残留图标，
                # 目标程序当前还活着就一律保留。这条对每个清理入口一致，
                # 不因走线程还是子进程而不同。
                _tzc.clean_tray_zombies(
                    [p for p in (extra_exes or []) if p] or None,
                    restart_explorer=restart_explorer, silent=True,
                    protect_running=protect_running)
            except Exception:
                pass

        try:
            threading.Thread(target=_run_inproc, name="tray-clean",
                             daemon=False).start()
        except Exception:
            return False
        return True

    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    # 跨进程节流：同时开着两个 AutoPilotKit 实例时，两边收尾都会触发，
    # 用标记文件 mtime 兜住，避免同一时间连清两次、连重启两次 explorer。
    stamp = os.path.join(log_dir, ".tray_clean_stamp")
    if min_interval > 0:
        try:
            if now - os.path.getmtime(stamp) < min_interval:
                return False
        except OSError:
            pass
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(stamp, "a", encoding="utf-8"):
            pass
        os.utime(stamp, (now, now))
    except OSError:
        pass

    exe_args = []
    for p in (extra_exes or []):
        if p and os.path.isfile(p):
            exe_args += ["--exe", p]
    # 默认不重启 explorer；只有设置项显式开启时才让子进程带这个开关。
    if restart_explorer:
        exe_args.append("--restart-explorer")
    # 存活保护：默认开启，命令行只有 --force-running 能关掉。
    # 子进程 / 线程 / 直接调用三条路必须一致 —— 目标程序还活着就绝不动它的图标。
    if not protect_running:
        exe_args.append("--force-running")

    def _launch():
        # import 也放在子线程里：tray_zombie_cleaner 首次导入约 200ms，
        # 放在调用线程会拖慢收尾，挪进来后主线程只剩节流判断。
        try:
            import tray_zombie_cleaner as _tzc
            module_path = getattr(_tzc, "__file__", "") or ""
            if not module_path or not os.path.isfile(module_path):
                return
            # 优先用 pythonw.exe 启动：python.exe 是控制台子系统程序，DETACHED_PROCESS
            # 在部分 Win10 上会为它新建一个可见控制台（任务收尾时表现为黑框弹出），
            # pythonw 没有控制台，从根上避免；找不到再退回 python.exe。
            _pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
            _launcher = _pyw if os.path.isfile(_pyw) else sys.executable
            cmd = [_launcher, module_path] + exe_args
            # 只保留 CREATE_NO_WINDOW + CREATE_NEW_PROCESS_GROUP：
            # 不再叠加 DETACHED_PROCESS，否则可能与 NO_WINDOW 冲突而抢先生成控制台。
            flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
            # 子进程输出全部丢弃：托盘清理属于静默收尾动作，不产日志文件、不打日志。
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, close_fds=True,
                             creationflags=flags)
        except Exception:
            pass

    t = threading.Timer(max(0.0, delay), _launch)
    t.daemon = True
    t.start()
    return True


def wait_proc_gone(name, timeout_sec, log_func, stop_event=None):
    log_func = log_func or (lambda *_: None)
    deadline = _time.time() + timeout_sec
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if not find_proc(name):
            return True
        _time.sleep(0.5)
    return False


def wait_proc_appear(name, timeout_sec, log_func, stop_event=None):
    log_func = log_func or (lambda *_: None)
    deadline = _time.time() + timeout_sec
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if find_proc(name):
            return True
        _time.sleep(0.5)
    return False


def cleanup_bettergi(log_func=None, stop_event=None):
    """清理 BetterGI 残留进程（只针对 BetterGI 自身，不影响游戏）。"""
    log_func = log_func or (lambda *_: None)
    for name in ("BetterGI.exe",):
        if find_proc(name):
            _log2(log_func, "info", f"[BetterGI] 清理残留进程 {name} ...")
            kill_proc(name, log_func, stop_event)
    return True


def modify_bettergi_config(config_path, target_name):
    """把 BetterGI config.json 的 uid 相关调度组改写为目标组名（UID 识别用）。"""
    if not config_path or not os.path.isfile(config_path):
        return False
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        return False
    new_text = _re.sub(
        r'("(?:uid|uid_group|识别uid|识别UID)"\s*:\s*")[^"]*(")',
        lambda m: m.group(1) + target_name + m.group(2), text)
    if new_text == text:
        return False
    try:
        _config_backup(config_path, keep=3)
    except Exception:
        pass
    try:
        _atomic_write_text(config_path, new_text)
        return True
    except Exception:
        return False


def wait_for_mutex_release(wait_sec=5, log_func=None, stop_event=None):
    """清理后等待 BetterGI 互斥体/句柄释放（反多开防御，纯新增不改流程）。

    强杀后即使进程退出，内核回收命名互斥体句柄仍有一小段窗口；
    若此时立即带参启动新实例，官方可能判定已有实例而报反多开(3,0,0)。
    本函数只做等待，不影响调用方既有逻辑。
    """
    log_func = log_func or (lambda *_: None)
    log_func(f"[防重复启动] 上一个程序还没完全退出，最多等 {wait_sec} 秒 ...")
    deadline = _time.time() + wait_sec
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        _time.sleep(0.5)
    return True


def ensure_bettergi_closed(log_func=None, stop_event=None):
    """启动前确认 BetterGI 旧实例彻底退出（反多开防御，纯新增不改流程）。

    单实例模式下带参启动不会转发给已运行实例，必须确认旧实例退出后
    再以全新实例身份带参启动；配合 wait_for_mutex_release 一起防止
    官方检测到"已有实例"而报反多开(3,0,0)。
    """
    log_func = log_func or (lambda *_: None)
    for name in ("BetterGI.exe",):
        if find_proc(name):
            log_func(f"[防重复启动] 发现旧的进程 {name}，正在结束它 ...")
            kill_proc(name, log_func, stop_event, graceful=True)
            if not wait_proc_gone(name, 15, log_func, stop_event):
                log_func(f"[防重复启动] 没能确认 {name} 已经退出")
                return False
    return True


_SKIP_BG_WAIT = 5.0     # 开关打开时，等胡桃联动拉起 BetterGI 的最长秒数


def _bettergi_launch_skipped(cfg=None):
    """是否在胡桃启动时跳过本软件打开 BetterGI（胡桃已开启「联动启动 BetterGI」时）。"""
    cfg = cfg if isinstance(cfg, dict) else load_config()
    return bool((cfg.get("settings") or {}).get("skip_bettergi_launch", False))


def _keep_genshin_foreground_enabled(cfg=None):
    """设置页「执行任务时保持游戏前台」：关闭后不再为 BetterGI 挂前台守护线程。

    默认 True（与旧行为一致：执行调度组/配置组期间守住原神前台焦点，否则
    BetterGI 会刷「当前获取焦点的窗口不是原神，暂停」把组卡死）。
    """
    cfg = cfg if isinstance(cfg, dict) else load_config()
    return bool((cfg.get("settings") or {}).get("keep_genshin_foreground", True))


def _keep_genshin_foreground_force(cfg=None):
    """设置页「强制锁定游戏前台」：无视一切让位理由，任何失焦 5 秒内必拉回。

    默认 False。仅在「执行任务时保持游戏前台」开启（即挂了守护线程）时才有意义：
    守护线程会读本开关，走强制分支——不区分"自己人窗口/桌面让渡/用户主动切走"，
    发现游戏不在前台就按 _FG_FORCE_GRACE_SEC 宽限后强拉回前台。
    """
    cfg = cfg if isinstance(cfg, dict) else load_config()
    st = cfg.get("settings") or {}
    # 依赖关系：上一项没开（不挂守护线程）时，强制锁定无处生效，直接视为关闭
    if not bool(st.get("keep_genshin_foreground", True)):
        return False
    return bool(st.get("keep_genshin_foreground_force", False))


def _ws_connect_with_retry(ws_url, log_func=None, tries=3, timeout=15, tag=""):
    """建立 CDP WebSocket 连接，失败自动重连（默认共 3 次尝试）。

    为什么需要：调试端口 9222 刚报就绪时，页面 target 可能还在重建（TeyvatGuide
    启动瞬间会先销毁旧页面再建新页面），首次连接常被拒（Connection refused /
    握手超时）。旧实现一次失败就 return False，整条启动链路白跑一轮，用户看到
    的就是"日志说找到了页面，紧接着连接失败，任务结束"。

    重连策略：每次失败等 2 秒再连，不重新查询 target 列表（ws_url 仍有效）。
    返回连接对象；全部尝试失败返回 None。

    log_func 兼容两种签名：log(level, msg) 与 log(msg)。
    """
    def _log(text, level="warn"):
        if not log_func:
            return
        try:
            log_func(level, text)
        except TypeError:
            try:
                log_func(text)
            except Exception:
                pass
        except Exception:
            pass

    # 本文件其他位置的 websocket 都是函数内局部 import，模块顶层并无该名字，
    # 这里同样局部导入，避免运行时 NameError。
    try:
        import websocket as _ws_mod
    except Exception as e:
        _log(f"{tag or ''}[!] websocket 模块不可用：{e}", "err")
        return None

    prefix = (tag or "")
    tries = max(1, int(tries or 1))
    last_err = None
    for attempt in range(tries):
        try:
            return _ws_mod.create_connection(ws_url, timeout=timeout,
                                             enable_multithread=True)
        except Exception as e:
            last_err = e
            if attempt + 1 < tries:
                _log(f"{prefix}[!] 连接调试页面失败（第 {attempt + 1}/{tries} 次）：{e}，2 秒后重连...")
                time.sleep(2)
    _log(f"{prefix}[!] 连接调试页面失败，已重试 {tries} 次：{last_err}", "err")
    return None


def _wait_bettergi_appear(stop_event=None, timeout_sec=None):
    """等 BetterGI 进程出现（胡桃联动启动场景用）。"""
    timeout_sec = _SKIP_BG_WAIT if timeout_sec is None else timeout_sec
    deadline = _time.time() + max(0.0, float(timeout_sec))
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if find_proc("BetterGI.exe"):
            return True
        _time.sleep(0.25)
    return bool(find_proc("BetterGI.exe"))


def start_bettergi_on_white(log_prefix, gi_exe, log_func=None, stop_event=None, cfg=None):
    """白屏（游戏窗口刚出现）阶段启动 BetterGI，受 settings.skip_bettergi_launch 控制。

    返回 True  = BetterGI 已就绪（本软件跳过打开 / 由本软件启动成功）；
         False = 本软件启动失败。
    """
    log = log_func or (lambda *_: None)
    prefix = (log_prefix or "") + " "
    # 全程用"日志增量"确认实例真的起来了
    _date_str = time.strftime("%Y-%m-%d")
    _ldir = _bettergi_log_dir(cfg)
    _base = _log_snapshot(_ldir, _date_str) if _ldir else {}
    if _bettergi_launch_skipped(cfg):
        log(f"{prefix}已开启「胡桃启动时跳过本软件打开 BetterGI」，等待胡桃联动拉起 BetterGI...")
        # 日志里有近期启动行 = 实例已就绪（含单实例复用的场景），不必干等进程探测
        # 日志近期启动行 + 进程存在 双确认才算"实例已就绪"。
        # 只凭日志会误判：胡桃流程末尾会 kill BetterGI，3 分钟内再起一轮时日志里仍有
        # 启动行，却已无进程 → 误判"已就绪"直接返回，整轮 BetterGI 根本没起来。
        if find_proc("BetterGI.exe"):
            if _ldir and _bettergi_started_recently(_ldir, _date_str, within_sec=180):
                log(f"{prefix}日志显示 BetterGI 近期已启动且进程在运行（实例复用），无需等待联动启动")
            else:
                log(f"{prefix}BetterGI 已在运行（实例复用，无需等待联动启动）")
            return True
        if _ldir:
            # 只给联动启动 3 秒窗口：首屏白屏仅 1~3 秒，等待过久会让本软件自己的启动
            # 拖到白屏之后（只能等第一次彩色兜底），反而更慢进入游戏。
            _ok = _bettergi_start_confirmed(_ldir, _date_str, _base,
                                            stop_event=stop_event, log_func=log,
                                            prefix=log_prefix,
                                            timeout_sec=3.0)
        else:
            _ok = _wait_bettergi_appear(stop_event=stop_event)
        if _ok:
            log(f"{prefix}BetterGI 已由胡桃联动启动，本软件不再自己打开")
            return True
        log(f"{prefix}{int(_SKIP_BG_WAIT)} 秒内未检测到 BetterGI 启动日志，"
            f"兜底由本软件启动一次（请确认胡桃已开启「联动启动 BetterGI」）")
        _base = _log_snapshot(_ldir, _date_str) if _ldir else {}
    else:
        log(f"{prefix}检测到白屏，启动 BetterGI 自动登录（带 start 参数）...")
    # 启动前采日志字节基线，启动后用增量日志确认"本次实例真的起来了"，
    # 避免只看进程在不在导致误判（进程起来了但崩了/秒退仍算成功）。
    # 启动阶段窗口策略与一条龙保持一致（_LAUNCH_TOUCH_GENSHIN_WINDOW）。
    # 旧实现此处未传 keep_foreground，默认 True → 拉起 30 秒前台守护线程，
    # 每 1.2 秒对刚创建的游戏窗口做 SW_RESTORE + 快照矩形写回。而原神窗口
    # 刚出现时是 1125x750（3:2 启动过渡态），被反复还原打断后尺寸多次跳变，
    # 用户看到的就是"游戏窗口从小慢慢变大"（同时本流程自己采样到
    # 「窗口尺寸未在限定时间内稳定」，正是被守护线程搅动的证据）。
    # BetterGI 自己启动游戏时窗口本就能一步到位（实测 1536x864 全屏），
    # 因此默认不再挂守护线程，焦点/尺寸全部交给 BetterGI 和游戏处理。
    pid = start_bettergi_with_args(gi_exe, ["start"],
                                   keep_foreground=_LAUNCH_TOUCH_GENSHIN_WINDOW)
    if not pid:
        log(f"{prefix}BetterGI 启动失败")
        return False
    if _ldir:
        log(f"{prefix}BetterGI 进程号：{pid}，等待启动日志确认...")
        if not _bettergi_start_confirmed(_ldir, _date_str, _base, pid=pid,
                                         stop_event=stop_event, log_func=log,
                                         prefix=log_prefix, timeout_sec=30.0):
            log(f"{prefix}BetterGI 启动未被日志确认（可能起不来/秒退）")
            return False
        return True
    log(f"{prefix}BetterGI 进程号：{pid}（未找到日志目录，仅以进程存在为准）")
    return True


def _launch_bettergi_background(gi_exe, args, keep_foreground=True,
                                foreground_until=None, foreground_max=None,
                                log_func=None):
    """后台启动 BetterGI：窗口最小化显示但不激活，避免切走游戏画面导致识别失败。

    - STARTUPINFO.wShowWindow=SW_SHOWMINNOACTIVE(7)：启动时最小化且不抢前台焦点
    - keep_foreground=True：拉起窗口守护线程，把前台焦点保持在原神游戏窗口

    foreground_until: 可选 threading.Event。守护线程一直存活到该事件被 set（由调用方
        在"整组/识别流程结束"时 set）。旧实现固定只守 30 秒，而 BetterGI 执行调度组
        期间会持续校验前台窗口，30 秒后一旦焦点被 BetterGI 自己抢走，日志就开始无限
        刷「当前获取焦点的窗口为: BetterGI，不是原神，暂停」，脚本一行不推进、整组
        卡死到超时。故改为按任务生命周期常驻。
    foreground_max: 守护线程最长存活秒数（兜底，防止调用方忘记 set 事件）。
    返回 PID 或 False。
    """
    log = log_func or _guard_log
    if not gi_exe or not os.path.isfile(gi_exe):
        log("err", f"[BetterGI] 启动失败：BetterGI 程序不存在或路径不可用（{gi_exe or '未配置'}）")
        return False
    # ---- 设置页「BetterGI 启动方式」的两项配置在这里统一生效 ----
    # 本函数是所有启动路径的唯一汇聚点（普通启动 / --start / --startGroups /
    # --startOneDragon 全经此处），故无需在每个调用点各写一套口径。
    base_args = [str(a) for a in (args or [])]
    extra_args = _bgi_user_launch_args()
    args = _merge_launch_args(base_args, extra_args)
    if extra_args:
        added = args[len(base_args):]
        if added:
            log("info", f"[BetterGI] 已追加自定义启动参数：{' '.join(added)}")
        else:
            log("warn", "[BetterGI] 自定义启动参数与内置参数重复，本次已全部忽略")
    # 自定义启动命令只在「无内置参数的普通启动」时接管：否则 --startGroups /
    # --startOneDragon 这类决定干什么的参数会被整条命令顶掉，表现为"配了命令之后
    # 调度组一条都不跑"，且没有任何报错。
    raw_cmd = _bgi_custom_command()
    custom_cmd = raw_cmd if not args else ""
    if raw_cmd and base_args:
        log("warn", "[BetterGI] 本次启动带有内置参数（{}），"
                    "自定义启动命令不生效".format(" ".join(base_args)))
    log("info", f"[BetterGI] 正在启动 BetterGI：{gi_exe}")
    if args:
        log("info", f"[BetterGI] 启动参数：{' '.join(args)}")
    elif custom_cmd:
        log("info", f"[BetterGI] 使用自定义启动命令：{custom_cmd}")
    else:
        log("info", "[BetterGI] 本次不带启动参数（普通启动）")
    # 存活时长：显式给了 foreground_max 就用它；否则"传了事件"按生命周期常驻（7200s
    # 兜底），"没传事件"沿用旧的 30s 短守护，避免普通启动也长期置顶游戏窗口。
    if foreground_max:
        max_sec = int(foreground_max)
    else:
        max_sec = 7200 if foreground_until is not None else 30
    try:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 7  # SW_SHOWMINNOACTIVE
        # 与 GMT 自身生命周期彻底解耦：新进程不继承本进程的控制台/进程组。
        # 否则关闭 GMT（或关掉它所在的控制台窗口）时，Windows 会向同一控制台
        # 附加的所有进程派发 CTRL_CLOSE_EVENT，把 BetterGI 一起带走——
        # 这正是"我只退了工具，BetterGI 也跟着没了"的成因之一。
        detach_flags = 0
        for _fn in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP"):
            try:
                detach_flags |= int(getattr(subprocess, _fn, 0) or 0)
            except Exception:
                pass
        if custom_cmd:
            # 自定义启动命令接管：工作目录锁定 BetterGI 所在目录（命令里可写相对
            # 路径），进程口径与常规启动完全一致（不抢焦点、不随本工具退出而终止）。
            p = _subprocess.Popen(custom_cmd, shell=True, cwd=os.path.dirname(gi_exe),
                                   startupinfo=startupinfo,
                                   creationflags=detach_flags,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            p = _subprocess.Popen([gi_exe] + list(args), cwd=os.path.dirname(gi_exe),
                                   startupinfo=startupinfo,
                                   creationflags=detach_flags,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def _hold_genshin_foreground():
            """把原神窗口保持在前台，直到 foreground_until 被 set 或超过最大时长。

            策略（既保证 BetterGI 截图/推进，又不打断用户）：
            - 游戏已在前台：只维持置顶，不动作；
            - 失焦且前台是用户自己的程序（_foreground_info.foreign，浏览器/聊天/
              资源管理器等）：判定用户主动切走，立刻取消置顶且不抢回，等其回到
              游戏后自动恢复维护；连续让位超过 _FG_YIELD_MAX_SEC 秒才强制抢回一次，
              避免 BetterGI 无限暂停；
            - 失焦但前台是 BetterGI/胡桃等"自己人"或窗口异常：立即抢回。
            - 开关「强制锁定游戏前台」打开时：以上让位规则全部失效，任何失焦都
              按 _FG_FORCE_GRACE_SEC 宽限后强制拉回（当前 10 秒宽限，约 11 秒内必回前台）。
            """
            started = time.time()
            end = started + max(30, max_sec)
            pinned = False
            human_since = 0.0
            _yield_log_ts = [0.0]
            _yield_restore_ts = [0.0]
            _last_fg_sig = [None]
            _force_cache = [0.0, False]   # [上次读配置时刻, 强制锁定开关]
            _force_lost = [0.0]           # 强制模式下本次失焦的起始时刻
            _restore_ts = [0.0]           # 上次抢回前台尝试时刻
            _restore_gap = [1.2]          # 抢回间隔（出现"抢回即被抢走"时指数退避）
            _restore_log_ts = [0.0]       # 抢回日志限频时间戳
            _flap_hits = [0]              # 连续「抢回后仍不在游戏前台」次数
            while not (foreground_until is not None and foreground_until.is_set()):
                if time.time() >= end:
                    break
                try:
                    _fg_now = _foreground_info()
                    # 强制锁定开关每 3 秒刷新一次：中途改设置也能在不重启任务的情况下生效
                    _t_now = time.time()
                    if _t_now - _force_cache[0] >= 3:
                        _force_cache[0] = _t_now
                        try:
                            _force_cache[1] = _keep_genshin_foreground_force()
                        except Exception:
                            _force_cache[1] = False
                    _force = _force_cache[1]
                    _sig = (_fg_now.get("exe") or "").lower()
                    if _sig != _last_fg_sig[0]:
                        _last_fg_sig[0] = _sig
                        log("info", f"[窗口守护] 前台切换：{_sig or '?'}"
                                    f"（游戏在前台={bool(_fg_now.get('is_genshin'))}）")
                    if _is_genshin_foreground():
                        human_since = 0.0
                        _force_lost[0] = 0.0
                        if not pinned:
                            pinned = _pin_genshin_window_topmost(True)
                    elif _force:
                        # 强制锁定：不区分自己人窗口 / 桌面让渡 / 用户主动切走，
                        # 一律宽限 _FG_FORCE_GRACE_SEC 秒后把游戏拉回前台（当前 10 秒宽限）。
                        # 宽限期内先撤销置顶，让用户至少能看着自己要用的窗口操作两下。
                        if not _force_lost[0]:
                            _force_lost[0] = time.time()
                            log("info", "[窗口守护] 强制锁定：游戏已不在前台（前台 "
                                        f"{_fg_now.get('exe') or '?'}），"
                                        f"{_FG_FORCE_GRACE_SEC:.0f} 秒内拉回")
                        if pinned:
                            _pin_genshin_window_topmost(False)
                            pinned = False
                        # 游戏已不在（退出/被关）就别死守：连续 20 秒找不到窗口即退出守护，
                        # 免得任务结束后线程还在按宽限节奏刷"拉回失败"
                        if not _genshin_hwnds() and time.time() - _force_lost[0] >= 20:
                            log("info", "[窗口守护] 强制锁定：连续 20 秒找不到游戏窗口，守护退出")
                            break
                        if time.time() - _force_lost[0] >= _FG_FORCE_GRACE_SEC:
                            _unminimize_genshin_window()
                            if _restore_genshin_window():
                                _force_lost[0] = 0.0
                                pinned = _pin_genshin_window_topmost(True)
                                log("info", "[窗口守护] 强制锁定：已把游戏拉回前台")
                            elif time.time() - _yield_log_ts[0] >= 3:
                                _yield_log_ts[0] = time.time()
                                log("warn", "[窗口守护] 强制锁定：拉回前台未成功，下一轮重试")
                    elif _fg_is_shell_desktop(_fg_now):
                        # 窗口让渡：BetterGI 受理一条龙参数、绑定游戏运行环境期间，
                        # 桌面/任务栏会短暂拿到前台（explorer.exe 的 Progman/WorkerW 等）。
                        # 这不是用户切走，只是窗口交接；但旧实现只"置顶 + 不激活"，
                        # 桌面仍停留在前台，用户看到的就是"切到桌面了"（实测闪现 1~2 秒）。
                        # 这里改为还原窗口并真正抢回前台。
                        human_since = 0.0
                        _unminimize_genshin_window()
                        if not pinned:
                            pinned = _pin_genshin_window_topmost(True)
                        _ok = None
                        _ts_now = time.time()
                        if _ts_now - _yield_restore_ts[0] >= 5:
                            _yield_restore_ts[0] = _ts_now
                            _ok = _restore_genshin_window()
                        if _ok is not None and _ts_now - _yield_log_ts[0] >= 3:
                            _yield_log_ts[0] = _ts_now
                            log("info", "[窗口守护] 桌面让渡（前台 "
                                        f"{(_fg_now.get('exe') or '?')}）："
                                        + ("已抢回原神前台" if _ok else "抢回前台未成功，仅保持置顶"))
                    elif _fg_now.get("human"):
                        # 用户主动切走：立刻取消置顶，否则 TOPMOST 的游戏窗口会盖住
                        # 用户正在用的浏览器/聊天窗口，形成"无法切窗口"的错觉
                        if pinned:
                            _pin_genshin_window_topmost(False)
                            pinned = False
                        if not human_since:
                            human_since = time.time()
                        elif _FG_YIELD_MAX_SEC > 0 and time.time() - human_since >= _FG_YIELD_MAX_SEC:
                            human_since = time.time()
                            log("info", f"[游戏窗口] 用户已离开游戏 {int(_FG_YIELD_MAX_SEC)} 秒"
                                        "（BetterGI 会暂停推进），强制抢回前台一次")
                            _unminimize_genshin_window()
                            _restore_genshin_window()
                    else:
                        human_since = 0.0
                        _unminimize_genshin_window()
                        # 抢回节奏：平时每轮都抢；一旦发现"刚抢回又被抢走"就指数退避，
                        # 避免和 BetterGI 每 1.2 秒对抢一次。对抢会打断它的遮罩初始化，
                        # 实测 12:13:36–12:13:58 连抢 17 次，BetterGI 一行脚本都没跑。
                        _tr = time.time()
                        if _tr - _restore_ts[0] >= _restore_gap[0]:
                            _restore_ts[0] = _tr
                            _ok_restore = _restore_genshin_window()
                            if _ok_restore:
                                # 真实性复核：0.25 秒后游戏仍在前台才算真抢回。旧实现只要
                                # ShowWindow/SetForegroundWindow 那一瞬命中就返回 True，
                                # 被 BetterGI 立刻抢走时日志照写"已抢回"，误导排障。
                                time.sleep(0.25)
                                _ok_restore = _is_genshin_foreground()
                            if _ok_restore:
                                if _flap_hits[0] >= 3:
                                    log("info", "[游戏窗口] 前台已稳定回到原神"
                                                f"（此前连续 {_flap_hits[0]} 次抢回后被抢走）")
                                _flap_hits[0] = 0
                                _restore_gap[0] = 1.2
                                if _tr - _restore_log_ts[0] >= 3:
                                    _restore_log_ts[0] = _tr
                                    log("info", "[游戏窗口] 已把原神窗口抢回前台，继续执行")
                            else:
                                _flap_hits[0] += 1
                                _restore_gap[0] = min(6.0, _restore_gap[0] * 2)
                                if _tr - _restore_log_ts[0] >= 3:
                                    _restore_log_ts[0] = _tr
                                    _cur_fg = (_foreground_info().get("exe") or "?").lower()
                                    log("warn", "[游戏窗口] 抢回前台未成功（前台仍是 "
                                                f"{_cur_fg}，连续第 {_flap_hits[0]} 次），"
                                                f"{_restore_gap[0]:.1f} 秒后重试")
                        if not pinned:
                            pinned = _pin_genshin_window_topmost(True)
                except Exception:
                    pass
                time.sleep(1.2)
            try:
                _pin_genshin_window_topmost(False)
            except Exception:
                pass

        # keep_foreground=False（一条龙场景）：不拉起窗口守护线程。
        # 一条龙跑起来后用户很可能切走去干别的事，任何"拉回前台/置顶/还原"都会干扰用户。
        # 若一条龙因窗口最小化/被遮挡没能启动，由 monitor_bettergi_log 的"未启动单次救援"兜底。
        log("ok", f"[BetterGI] 启动成功，进程号：{p.pid}")
        if keep_foreground:
            log("info", f"[游戏窗口] 已开始看住游戏窗口的前台状态（最多 {max_sec} 秒）")
            threading.Thread(target=_hold_genshin_foreground, daemon=True).start()
        else:
            log("info", "[游戏窗口] 本次不看前台（一条龙场景，避免打断用户操作）")
        return p.pid
    except Exception as e:
        log("err", f"[BetterGI] 启动过程出错：{e}")
        return False


def start_bettergi(gi_exe):
    """普通启动 BetterGI（无参数）。返回 PID 或 False。"""
    if not gi_exe or not os.path.isfile(gi_exe):
        return False
    if not ensure_bettergi_closed():
        return False
    return _launch_bettergi_background(gi_exe, [])


def start_bettergi_with_args(gi_exe, args, keep_foreground=None,
                             foreground_until=None, foreground_max=None,
                             log_func=None):
    """带参启动 BetterGI：args 如 ["--startGroups", g1, g2] / ["--startOneDragon", name]。返回 PID 或 False。

    foreground_until / foreground_max 见 _launch_bettergi_background：
    执行调度组时传入一个 Event，可在整组执行期间持续守住原神窗口前台焦点。

    keep_foreground 传 None（默认）= 跟随全局启动窗口策略
    _LAUNCH_TOUCH_GENSHIN_WINDOW。该常量现行值为 False，即所有"启动游戏
    （自动登录）"调用点都不再挂前台守护线程。旧实现默认 True，导致工具在
    游戏窗口刚创建（1125x750 启动过渡态）时以 1.2 秒周期反复 SW_RESTORE +
    写回快照矩形，窗口尺寸被反复打断，表现为"游戏窗口从小慢慢变大"。
    """
    if keep_foreground is None:
        keep_foreground = _LAUNCH_TOUCH_GENSHIN_WINDOW
    if not gi_exe or not os.path.isfile(gi_exe):
        return False
    if not ensure_bettergi_closed():
        return False
    return _launch_bettergi_background(gi_exe, list(args), keep_foreground=keep_foreground,
                                       foreground_until=foreground_until,
                                       foreground_max=foreground_max,
                                       log_func=log_func)


# 一条龙启动阶段的窗口守护时长（秒）：覆盖 BetterGI 受理参数到绑定游戏运行环境
_OD_START_GUARD_SEC = 30

# 启动链路窗口策略：直接让 BetterGI 启动游戏，工具不对游戏窗口做任何事。
# False = 启动/救援/UID识别阶段完全不碰游戏窗口（不置顶、不还原、不改尺寸、
#         不挂前台守护线程），窗口大小与显隐一律交给 BetterGI 和游戏自己处理；
# True  = 恢复旧行为（工具自行把游戏窗口摆到"可截图"状态后再启动）。
_LAUNCH_TOUCH_GENSHIN_WINDOW = False


def start_bettergi_onedragon(gi_exe, cfg_name="", log_func=None, retry_times=1):
    """一条龙启动 BetterGI（--startOneDragon 指定配置，空则普通启动）。返回 PID 或 False。

    启动失败自动重试（默认 1 次，即最多 2 次尝试）：
      首次失败几乎都是"单实例互斥 / 上一个实例尚未完全退出 / 参数受理被打断"，
      这类失败重试一次即可恢复；重试前先 kill 残留 BetterGI 进程，避免第二次又
      撞在同一把互斥锁上（start_bettergi_with_args 内部 ensure_bettergi_closed
      对刚崩的进程有时判不出存活）。
      仍失败才返回 False，由调用方决定整轮是否继续。
    """
    def _log(text, level="warn"):
        """兼容 log(level, msg) 与 log(msg) 两种回调签名。"""
        if not log_func:
            return
        try:
            log_func(level, text)
        except TypeError:
            try:
                log_func(text)
            except Exception:
                pass
        except Exception:
            pass

    def _once():
        if not cfg_name:
            return start_bettergi(gi_exe)
        # 旧行为（_LAUNCH_TOUCH_GENSHIN_WINDOW=True）：启动前先置顶游戏窗口 +
        # 挂 30 秒前台守护线程，防止参数受理到绑定运行环境期间桌面露头。
        # 现行策略（False）：启动游戏阶段完全不碰游戏窗口——不置顶、不还原、
        # 不改尺寸、不挂守护线程，窗口大小/显隐/焦点全部交给 BetterGI 和游戏。
        try:
            if _LAUNCH_TOUCH_GENSHIN_WINDOW:
                _pin_genshin_window_topmost(True)
            else:
                log_func and log_func("info", "[BetterGI] 启动游戏：不干预游戏窗口，交给 BetterGI 自己拉起")
        except Exception:
            pass
        _pid = start_bettergi_with_args(gi_exe, ["--startOneDragon", cfg_name],
                                        keep_foreground=_LAUNCH_TOUCH_GENSHIN_WINDOW,
                                        foreground_max=(_OD_START_GUARD_SEC
                                                        if _LAUNCH_TOUCH_GENSHIN_WINDOW else None),
                                        log_func=log_func)
        if not _pid and _LAUNCH_TOUCH_GENSHIN_WINDOW:
            try:
                _pin_genshin_window_topmost(False)
            except Exception:
                pass
        return _pid

    retry_times = max(0, int(retry_times or 0))
    total = retry_times + 1
    for attempt in range(total):
        _pid = _once()
        if _pid:
            if attempt:
                _log(f"[BetterGI] 一条龙启动重试成功（第 {attempt + 1}/{total} 次）", "info")
            return _pid
        if attempt + 1 < total:
            _log(f"[BetterGI] 一条龙启动失败（第 {attempt + 1}/{total} 次），清理残留进程后重试...")
            try:
                kill_proc("BetterGI.exe")
            except Exception:
                pass
            time.sleep(2)
    _log(f"[BetterGI] 一条龙启动失败，已重试 {retry_times} 次仍未起来", "err")
    return False


def _parse_bettergi_log_time(line, date_str):
    """从 BetterGI 日志行解析 (datetime, 分钟) ；无法解析返回 None。"""
    m = _re.search(r"(\d{2}):(\d{2}):(\d{2})", line)
    if not m:
        return None
    try:
        dt = datetime.strptime(date_str + " " + m.group(0), "%Y-%m-%d %H:%M:%S")
        return dt, dt.hour * 60 + dt.minute
    except Exception:
        return None


def _log_file_paths(log_dir, date_str, include_next_day=False):
    """按日期拼出 BetterGI 日志文件清单。

    include_next_day：跨零点任务用。任务 23:50 起、00:10 结束，BetterGI 会把后半段
    写进次日新建的日志文件，只按开始日期找文件就永远扫不到那段（焦点异常漏判）。
    只加「次日」不加「前一日」：前一天的日志里早有历史焦点异常，读进来会误判。
    """
    if not log_dir:
        return []
    keys = {str(date_str or "").replace("-", ""), str(date_str or "")}
    if include_next_day:
        try:
            _d = datetime.strptime(str(date_str), "%Y-%m-%d")
            _nxt = datetime.fromordinal(_d.toordinal() + 1).strftime("%Y-%m-%d")
            keys.add(_nxt)
            keys.add(_nxt.replace("-", ""))
        except Exception:
            pass
    keys = {k for k in keys if k}
    files = []
    for k in keys:
        files += _glob.glob(os.path.join(log_dir, "*" + k + "*"))
        files += _glob.glob(os.path.join(log_dir, "**", "*" + k + "*"), recursive=True)
    seen = set()
    out = []
    for p in files:
        if p in seen:
            continue
        seen.add(p)
        if p.lower().endswith((".log", ".txt")):
            out.append(p)
    return out


def _fmt_dur(sec):
    """把秒数格式化为「1小时23分45秒」，用于耗时日志（统一口径）。"""
    try:
        _s = int(round(float(sec)))
    except Exception:
        return "0秒"
    if _s < 0:
        _s = 0
    _h, _rem = divmod(_s, 3600)
    _m, _s2 = divmod(_rem, 60)
    if _h:
        return f"{_h}小时{_m}分{_s2}秒"
    if _m:
        return f"{_m}分{_s2}秒"
    return f"{_s2}秒"


def _fmt_stop_summary(tag, unit, idx, total, done_ok, done_fail, pending,
                      extra=""):
    """把「手动停止」出口归拢成单行概览。

    统一格式：{tag} 已手动停止：第 3/8 个账号，已完成 2 个（a、b），
    未完成 1 个（c），剩余 5 个未执行｜附加信息
    """
    done_ok = list(done_ok or [])
    done_fail = list(done_fail or [])
    pending = list(pending or [])
    tail = f"｜{extra}" if extra else ""
    if not done_ok and not done_fail:
        return f"{tag} 已手动停止：尚未开始执行（共 {total} 个{unit}）{tail}"
    segs = [f"已完成 {len(done_ok)} 个"]
    if done_ok:
        segs[0] += f"（{'、'.join(done_ok)}）"
    if done_fail:
        segs.append(f"未完成 {len(done_fail)} 个（{'、'.join(done_fail)}）")
    if pending:
        segs.append(f"剩余 {len(pending)} 个未执行")
    return (f"{tag} 已手动停止：第 {idx}/{total} 个{unit}，"
            + "，".join(segs) + tail)


# 失焦归因（一条龙监控用）：按「前台窗口归属」判，不看键鼠输入。
# GetLastInputInfo 是系统全局输入计时，BetterGI 自己执行任务时一直在模拟点击/按键，
# 会把它不停刷新，导致"1.5 秒内有输入"恒成立——据此判"人为切屏"必然误报
# （实测 2026-12-30：日志写"人为切屏 3 次"，用户实际一次都没切）。
# 归属口径：
#   owner   = 本工具 / BetterGI 自己在跑，游戏被压到后面（最常见）
#   desktop = 桌面或系统壳界面（BetterGI 切桌面、Win 键、搜索框等）
#   app     = 其它应用（浏览器/微信/文件管理器…），这时才可能是用户自己在用电脑
_FG_OWNER_EXES = (
    "autopilotkit.exe", "python.exe", "pythonw.exe",
    "bettergi.exe", "genshinimpacttool.exe",
    "snap.hutao.remastered.exe", "snap.hutao.remastered.fulltrust.exe",
    "teyvatguide.exe",
)
_FG_DESKTOP_EXES = (
    "explorer.exe", "searchapp.exe",
    "startmenuexperiencehost.exe", "shellexperiencehost.exe",
    "textinputhost.exe", "applicationframehost.exe",
)


def _fg_owner_kind(info):
    """按前台窗口归属归类失焦原因，返回 owner / desktop / app。

    info: _foreground_info() 的返回（含 exe / hwnd）。exe 为空时按 app 处理，
    宁可少报"程序性"，也不把真正的外部应用吞掉。
    """
    try:
        exe = (info or {}).get("exe") or ""
        exe_l = exe.lower()
        if exe_l in _FG_OWNER_EXES:
            return "owner"
        if exe_l in _FG_DESKTOP_EXES:
            return "desktop"
        return "app"
    except Exception:
        return "app"



# ── 焦点异常判无效重跑：所有任务执行入口共用 ──────────────────────────────
# BetterGI 每个任务开跑前校验前台窗口：不是原神就每秒刷「不是原神，暂停」原地空等，
# 等不到就抛「当前获取焦点的窗口不是原神」把该任务判成「任务结束」后跳到下一项——
# 任务一行没跑，属于静默跳过。事后把窗口拉回前台补不了，只能重新下发同一任务。
# 2026-12-30 不高兴账号实测：焦点丢失 133 秒，邮件任务被这样跳过。
#
# 判定放在执行结束后独立扫日志：一条龙 / 调度组整体「完成」了也可能夹着被跳过的
# 任务，只看 monitor 返回值（ok=True）会把这种"成功但缺项"漏掉。
# BetterGI 实际写出的是「当前获取焦点的窗口为: explorer，不是原神，暂停」，
# 中间夹着窗口进程名，整句硬匹配永远对不上。只按不含变量的尾巴「不是原神」判，
# 早期版本的「当前获取焦点的窗口不是原神」写法同样被它覆盖。
_FOCUS_ERR_MARK = "不是原神"
_USER_CANCEL_MARKS = ("停止快捷键", "任务被取消", "任务中断")


def _scan_log_focus(log_dir, date_str, baseline=None, max_bytes=262144):
    """扫描本次任务新增日志，统计焦点异常行数与用户主动取消。

    返回 {"focus_lines": 异常行数, "user_cancel": 是否人工取消, "why": 首条异常原文}
    baseline: {日志路径: 起始字节}（_log_snapshot 的返回值）。不给则读文件尾部。
    """
    out = {"focus_lines": 0, "user_cancel": False, "why": ""}
    try:
        paths = _log_file_paths(log_dir, date_str, include_next_day=True)
    except Exception:
        return out
    for _p in paths:
        try:
            _base = int((baseline or {}).get(_p, 0) or 0)
            _size = os.path.getsize(_p)
            if _size <= _base:
                continue
            _start = _base if _base > 0 else max(0, _size - max_bytes)
            if _size - _start > max_bytes:
                _start = _size - max_bytes
            with open(_p, "r", encoding="utf-8", errors="ignore") as _f:
                _f.seek(_start)
                _text = _f.read(max_bytes * 4)
        except Exception:
            continue
        for _line in _text.splitlines():
            if _FOCUS_ERR_MARK in _line:
                out["focus_lines"] += 1
                if not out["why"]:
                    out["why"] = _line.strip()[:160]
            elif any(_m in _line for _m in _USER_CANCEL_MARKS):
                out["user_cancel"] = True
    return out


def _focus_retry_prep(log_func, stop_event, wait_sec=30):
    """焦点异常重跑前的准备：关掉 BetterGI 并等它退出，再把游戏还原切回前台。

    只做这一次，不做持续守护——任务跑着的时候用户可能在这台电脑上做别的事，
    持续抢焦点会打断人。不先把焦点摆回游戏，重跑会以同样方式再失败一次。
    """
    try:
        kill_proc("BetterGI.exe")
    except Exception as _e:
        log_func("warn", f"[焦点] 关闭 BetterGI 异常：{_e}")
    for _ in range(max(0, int(wait_sec))):
        if (stop_event is not None and stop_event.is_set()) or not find_proc("BetterGI.exe"):
            break
        time.sleep(1)
    _refocus_before_retry(log_func)


def _refocus_before_retry(log_func):
    """重跑 / 重试前把游戏摆回前台——焦点异常的直接成因就是前台不在游戏。"""
    try:
        _unminimize_genshin_window()
        if not _restore_genshin_window():
            log_func("warn", "[焦点] 重试前切回游戏前台未成功，仍继续重试（可能再次失败）")
    except Exception as _e:
        log_func("warn", f"[焦点] 重试前切回游戏前台出错：{_e}")


def _group_run_ok(date_str, group_name, timeout_sec, log_func, stop_event=None,
                  log_dir=None, baseline=None, refocus="passive"):
    """等调度组完成，并把「任务被焦点异常跳过」一并判为未完成。

    调度组里是多个任务，其中某个在拿不到焦点时会被 BetterGI 判「任务结束」直接跳过，
    而组照样写出「执行结束」——只看完成标志会把这种缺项当成功。
    这里在做完完成判定后独立扫本次日志，命中焦点异常即返回 False，交调用方重试。
    """
    _ok = monitor_config_group(date_str, group_name, timeout_sec, log_func, stop_event,
                               log_dir=log_dir, baseline=baseline, refocus=refocus)
    _d = log_dir or _bettergi_log_dir()
    _f = _scan_log_focus(_d, date_str, baseline)
    if _f["focus_lines"] > 0 and not _f["user_cancel"]:
        log_func("warn", f"[焦点] 调度组「{group_name}」出现 {_f['focus_lines']} 行焦点异常"
                         f"（{_f['why']}）：有任务是在拿不到焦点时被结束的，实际没执行")
        return False
    return bool(_ok)


def _focus_retry_loop(log_func, stop_event, cfg, kind, start_fn, monitor_fn,
                      date_str, log_dir=None, max_retry=None):
    """通用「执行任务 + 焦点异常重跑」闭环，覆盖一条龙与调度组。

    start_fn()     -> 启动任务，返回假值表示启动失败
    monitor_fn(base) -> 监控任务，返回 True 表示监控视角下已完成；
                        base 是本轮启动前的日志基线，传给监控函数可覆盖
                        「启动到开始监控」之间的日志（如一条龙开始标志）
    kind         -> 日志里的任务名（如「一条龙」「调度组「晶蝶」」）

    每轮在启动前采集日志基线，执行完独立扫日志：命中焦点异常且用户没主动取消，
    就判本次有任务被跳过 → 关 BetterGI、把游戏切回前台、重新下发同一任务。
    次数上限沿用 onedragon_hang_restart_max（默认 2）；到顶仍命中则返回 False。

    返回 (ok, state)。state 含 focus_lines / user_cancel / why / retries。
    """
    if max_retry is None:
        max_retry = max(0, int((cfg or {}).get("onedragon_hang_restart_max", 2) or 0))
    _dir = log_dir if log_dir is not None else _bettergi_log_dir(cfg)
    state = {"focus_lines": 0, "user_cancel": False, "why": "", "retries": 0}
    ok = False
    for _idx in range(0, max_retry + 1):
        if stop_event is not None and stop_event.is_set():
            if _idx:
                log_func("warn", f"[焦点] {kind}：已手动停止，不再重跑")
            break
        if _idx:
            log_func("warn", f"[焦点] 第 {_idx}/{max_retry} 次重跑 {kind}："
                             f"上一轮命中 {state['focus_lines']} 行焦点异常日志，"
                             "先关闭 BetterGI、把游戏切回前台，再重新下发同一任务")
            _focus_retry_prep(log_func, stop_event)
            if stop_event is not None and stop_event.is_set():
                break
        _base = _log_snapshot(_dir, date_str)
        if not start_fn():
            ok = False
            break
        ok = bool(monitor_fn(_base))
        _v = _scan_log_focus(_dir, date_str, _base)
        state.update(_v)
        state["retries"] = _idx
        _hole = _v["focus_lines"] > 0 and not _v["user_cancel"]
        if not _hole:
            break
        log_func("warn", f"[焦点] {kind} 出现 {_v['focus_lines']} 行焦点异常"
                         f"（{_v['why']}）：有任务是在拿不到焦点时被结束的，实际没执行")
        if _idx >= max_retry:
            log_func("err", f"[焦点] {kind} 已重跑 {max_retry} 次，仍有任务因焦点丢失被跳过，"
                            "放弃自动重跑（不再循环）")
            ok = False
            break
    return ok, state



def monitor_bettergi_log(date_str, timeout_sec, log_func, stop_event=None,
                         log_dir=None, keywords=(), baseline=None,
                         stall_sec=120, expect_od_config="",
                         hang_sec=0, hang_restart_sec=180, hang_sample_sec=15,
                         pause_event=None, hang_state=None, hang_cpu_min=0.2,
                         hang_story_sec=1800, hang_freeze_sec=90, hang_freeze_frames=4,
                         hang_start_grace=120, hang_frame=True,
                         hang_act_sim=0.80, hang_free_sim=0.95,
                         focus_retry=False):
    """监控 BetterGI 运行日志：在超时内出现全部 keywords 即返回 True。

    支持"配置组 xxx 执行结束"（keyword="执行结束"）、"进入主界面"（keyword="进入主界面"）
    等关键行。keywords 为空 = 等待进程结束（BetterGI 退出）。

    baseline: 可选，{日志路径: 文件大小} 起点快照。调用方应在**启动 BetterGI
    （--startOneDragon）之前**采集并传入，使「等原神进程/等进游戏」这段间隙里写出的
    一条龙开始标志（参数指定的一条龙配置、一条龙任务执行 i/N）仍算在增量内。
    不传则以本函数开始时刻的文件大小为起点（旧行为）。

    stall_sec: 一条龙场景（keywords 含「一条龙和配置组任务结束」）的启动判定容忍秒数。

    一条龙监控的职责边界（重要，勿扩大）：
      **只判定"一条龙有没有启动执行"，执行过程中零干预。**
      一条龙跑起来后用户可能在这台电脑上做别的事，因此已启动后一律不做任何窗口
      动作（不还原、不前置、不置顶、不激活原神窗口），也不反复告警——只安静等到
      「一条龙和配置组任务结束」+「任务结束」的完成标志。
      判定轴：「参数指定的一条龙配置」（参数被受理）或「一条龙任务执行 i/N」（已开跑）
      任一出现即视为已启动，此后不再参与任何判断，仅等待完成。
      未启动时（启动 stall_sec 静默 / 超过 max(stall_sec*2,180)s 仍无启动标志）先做**一次**
      启动救援（还原并前置原神窗口），再静默则判「参数未被接受」提前返回。
      注意：救援只在"还没确认启动"阶段允许；一旦确认启动，救援逻辑永久失效，
      绝不会去碰用户正在用的窗口。
      （1.0.03 起唯一例外：hang_sec>0 时增加"执行期卡死判定"，只读日志、不碰窗口，
      命中后交调用方重启任务，详见下方 hang_sec 说明。）
    其它 keywords 场景（如"进入主界面"）不受影响。

    人为因素检测：一条龙确认启动后，每 2s 采样一次前台窗口进程，识别并记录用户
    切屏与切回，并区分"人为切屏（近 1.5s 内有键鼠输入）"与"无输入、疑似程序抢前台"
    （BetterGI 自身窗口盖上来不计为用户切走）；完成或超时时汇总失焦次数与累计时长。
    这一路**只观测记录**：不改变完成判定、不做任何窗口动作、不刷屏告警。

    expect_od_config: 可选，期望的一条龙配置名。见到「参数指定的一条龙配置：X」且
    X 与期望不一致时打 warn（只告警不判失败，避免中文匹配误差误杀）。

    hang_sec: 执行期卡死「开始观测」门槛（默认 0 = 关闭，仅一条龙完成判定场景生效）。
    一条龙确认启动后，日志静默满 hang_sec 秒即进入三轴观测（默认 30 秒）。
    三轴取"或"，任一项有活动即视为在跑、无活动计时清零：
      · 日志：有新行；
      · CPU：采样窗口内 BetterGI+游戏进程增量 >= hang_cpu_min；
      · 画面：原神窗口画面相似度 < hang_act_sim（<80% 说明画面确在变）。
    hang_restart_sec: 三轴无活动累计到该秒数才判死（默认 180 秒）。
      取值依据（实测 12-08~12-28 一条龙段 64 段 / 15 小时）：段内最长"正常"静默是
      战斗类恰好 120 秒（BetterGI 自己会报「中间态等待超过 120000 ms」），180 秒留
      60 秒余量；而最长的脚本跑 17 分钟却每 30~60 秒写一次「交互或拾取」，所以判据
      看的是"有没有新日志"，与脚本总时长无关。
    hang_story_sec: 剧情上下文阈值（默认 1800 秒）。实测段内「自动剧情」静默最长
      1230 秒，日志层面无法区分"一条龙跑到剧情"与"用户在手动看剧情"，故一旦最近
      日志是自动剧情/点击黑屏，阈值整体放宽。
    hang_sample_sec: 三轴采样窗口（默认 15 秒）。
    hang_freeze_sec / hang_freeze_frames: 画面连续 N 次采样相似度 >= hang_free_sim
      且累计达 hang_freeze_sec → 提前判死（快速通道，默认 4 次 / 90 秒）。
    hang_start_grace: 确认开跑后的豁免期（默认 120 秒），覆盖 ONNX 模型加载
      （实测最长 181 秒），期间只观察不重启。
    hang_frame: 是否启用画面轴（默认 True）。抓不到帧连续 3 次自动退场，退回日志+CPU。
    hang_cpu_min: 单窗口 CPU 增量下限（秒，默认 0.2）。psutil 不可用时该轴缺席。
    命中时写 hang_state["hang"]=True（含 silent_sec / dead_sec / freeze），由调用方
    关闭 BetterGI 后重新下发同一任务。
    pause_event: 可选，本软件暂停信号（threading.Event）。未置位视为用户人为暂停，
    期间不计卡死时长，满足用户「暂停/停止不算卡死」的要求。
    hang_state: 可选，dict。命中执行期卡死时写入 {"hang": True, "silent_sec": N}，
    供调用方区分「卡死」与其它失败，避免误触发重启。

    focus_retry: 焦点异常重跑判据（默认 False，仅一条龙直连路径显式开启）。
    BetterGI 每个任务开跑前校验前台窗口，不是原神就每秒刷「不是原神，暂停」并原地
    空等；等不到焦点时任务直接抛「当前获取焦点的窗口不是原神」异常，被 BetterGI
    判成「任务结束」后进入下一个任务——任务其实一行没跑，属于静默跳过（实测
    2026-12-30 不高兴账号：焦点丢失 133 秒，邮件任务因此被跳过）。
    开启后：日志出现该焦点异常行，即视为本次一条龙有任务未真正执行，写
    hang_state["focus_lost"]=True 并返回 False，由调用方关闭 BetterGI、把游戏
    切回前台后重新下发同一任务。用户主动取消（停止快捷键/任务被取消）不计入，
    避免把人的操作误判成故障反复重跑。
    """
    log_func = log_func or (lambda *_: None)
    log_dir = log_dir or _bettergi_log_dir()
    if keywords:
        log_func("info", f"[BetterGI] 监控日志等待关键词：{'、'.join(keywords)}（{timeout_sec} 秒内）")
    else:
        log_func("info", f"[BetterGI] 等待 BetterGI 进程退出（最多 {timeout_sec} 秒）")
    deadline = _time.time() + timeout_sec
    seen = set()
    last_size = {}
    _heartbeat = 0
    # —— 对齐旧版 5ed4d06 完成判定 ——
    # 旧版注释：一条龙含多个子任务（邮件→脚本→追踪），每个子任务都会写"任务结束"；
    # 只有检测到「一条龙和配置组任务结束」标志后再出现「任务结束」，才算整条龙真正完成。
    # 因此当 keywords 含该标志时启用顺序判定：任务结束在标志之后出现才计入，
    # 避免只匹配到配置组完成标志就过早判定（识别过快）。
    ordered_done = "一条龙和配置组任务结束" in keywords
    onedragon_done_line = False
    # —— 一条龙启动/卡死观测（对齐 monitor_config_group 的 stall 思路）——
    saw_od_param = False    # 见到「参数指定的一条龙配置」，证明 --startOneDragon 被接受
    saw_od_progress = False  # 见到「一条龙任务执行: i/N」，证明真的开跑
    od_progress = ""        # 最近一次进度原文（仅用于提示）
    od_cur_i = 0            # 一条龙 i/N 的 i（当前执行项序号）
    od_cur_n = 0            # 一条龙 i/N 的 N（阶段总数）
    od_cg_i = 0             # 内嵌配置组 i/N 的 i（一条龙跑完后接着执行的那段）
    od_cg_n = 0             # 内嵌配置组 i/N 的 N
    od_done_groups = []     # 已完成的内嵌配置组名（静默收集，停止时汇总用）
    saw_secondary = False   # 见到「实例 IPC v2 已启动：Secondary」，参数不会被转发
    last_progress = _time.time()  # 最近一次读到新增日志的时间戳
    od_started_at = _time.time()  # 一条龙监控起点（判"启动久无开始标志"用）
    od_started = False      # 一条龙是否已确认启动（参数受理或出现 i/N 进度）
    od_t0 = _time.time()    # 一条龙总耗时起点（含启动等待，直到完成/失败/超时）
    od_run_at = 0.0         # 首次确认"真正开跑"的时刻，用于把启动等待与执行拆开

    def _log_od_cost(ok):
        """打印本次一条龙总耗时（仅一条龙监控场景生效，配置组/其他关键词不打印）。"""
        if not ordered_done:
            return
        _end = _time.time()
        _total = _end - od_t0
        if od_run_at:
            _wait = od_run_at - od_t0
            _run = _end - od_run_at
            _detail = (f"（启动等待 {_fmt_dur(_wait)} + 一条龙执行 {_fmt_dur(_run)}）")
        else:
            _detail = "（全程未确认一条龙开跑，耗时均为启动等待）"
        _head = f"[BetterGI] 一条龙执行总耗时 {_fmt_dur(_total)}{_detail}"
        log_func("ok" if ok else "warn", _head)

    def _stop_brief(_why):
        """中途停止只打一行概览：做到哪一步、哪些已完成、还剩多少没做。"""
        if not ordered_done:
            log_func("warn", f"[BetterGI] {_why}")
            return
        if od_cur_n:
            _txt = f"[BetterGI] {_why}：一条龙执行到第 {od_cur_i}/{od_cur_n} 项"
        elif od_started:
            _txt = f"[BetterGI] {_why}：一条龙已启动，尚未写出阶段进度"
        else:
            _txt = f"[BetterGI] {_why}：一条龙尚未开跑"
        if od_done_groups:
            _names = "、".join(od_done_groups[:5]) + ("…" if len(od_done_groups) > 5 else "")
            _done_n = len(od_done_groups)
            _txt += f"，已完成 {_done_n} 项（{_names}）"
        elif od_cur_i > 1:
            _done_n = od_cur_i - 1
            _txt += f"，已完成 {_done_n} 项（第 {od_cur_i} 项执行中被中断）"
        else:
            _done_n = 0
            if od_cur_n:
                _txt += "，暂无完成项"
        if od_cur_n:
            _left = max(0, od_cur_n - _done_n)
            _txt += f"，剩余 {_left} 项未完成" if _left else "，全部阶段已完成"
        _txt += f"｜已耗时 {_fmt_dur(_time.time() - od_t0)}"
        log_func("warn", _txt)
    recovered = False       # 是否已做过一次启动救援（还原并前置原神窗口）
    hang_pending_at = 0.0   # 上次三轴采样时刻（0 = 尚未采样）
    hang_cpu_base = None    # 上次采样到的 CPU 秒数（None = 尚未采样，psutil 不可用则一直 None）
    hang_recheck = 0        # 已因「仍在跑」被放行的次数（用于把重复提示降为 info）
    dead_sec = 0.0          # 三轴均无活动的累计秒数（卡死判定主指标）
    hang_stage = 0          # 已打过的告警档位（1=标记观察 2=即将重启），防刷屏
    hang_gray = None        # 上一次画面小图（画面轴基线）
    hang_freeze_cnt = 0     # 连续"画面冻结"的采样次数（快通道用）
    hang_frame_ok = True    # 画面轴是否可用（抓不到帧满 3 次自动退场）
    hang_frame_miss = 0     # 连续抓帧失败次数
    hang_notice_at = 0.0    # 已提示过"卡死观测就绪"的时刻（只提示一次）
    last_line = ""          # 最近一行日志正文（判剧情上下文/豁免用）
    # —— 人为因素观测（一条龙启动后启用；只统计，不干预）——
    _fg_sample_at = 0.0     # 上次前台采样时间（2s 节流）
    _blur_since = 0.0       # 当前这轮失焦的起点（0 表示游戏在前台）
    blur_count = 0          # 失焦次数
    blur_owner = 0          # 其中前台是本工具 / BetterGI 自身
    blur_desktop = 0        # 其中前台是桌面 / 系统壳界面
    blur_app = 0            # 其中前台是其它应用（才可能是用户自己在用电脑）
    focus_err_lines = 0     # 焦点异常行数（命中 _FOCUS_ERR_MARK，即「不是原神」）
    focus_err_why = ""      # 最近一条焦点异常原文（重跑提示用）
    user_cancel = False     # 用户按 BetterGI 停止热键 / 取消任务：不算故障，不重跑
    blur_total = 0          # 累计失焦秒数
    # 只读新增日志：起点优先用调用方启动前采集的 baseline（防止启动后到监控开始之间
    # 写出的开始标志被跳过，进而误判"参数未生效"），
    # 无 baseline 时退回监控开始时的文件大小，避免读历史旧"执行结束"造成误判
    for _p in _log_file_paths(log_dir, date_str, include_next_day=True):
        try:
            if baseline and _p in baseline:
                last_size[_p] = int(baseline.get(_p) or 0)
            else:
                last_size[_p] = os.path.getsize(_p)
        except Exception:
            last_size[_p] = 0
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            _stop_brief("已手动停止")
            return False
        if keywords:
            if not find_proc("BetterGI.exe"):
                log_func("warn", "[BetterGI] BetterGI 进程已提前退出，完成标志未出现，判定失败")
                _log_od_cost(False)
                return False
            for p in _log_file_paths(log_dir, date_str, include_next_day=True):
                try:
                    sz = os.path.getsize(p)
                    pos = last_size.get(p, 0)
                    if sz > pos:
                        with open(p, "r", encoding="utf-8", errors="ignore") as f:
                            f.seek(max(0, pos))
                            for line in f:
                                for kw in keywords:
                                    if kw in line:
                                        seen.add(kw)
                                        if ordered_done and kw == "一条龙和配置组任务结束":
                                            if not onedragon_done_line:
                                                log_func("info", "[BetterGI] 已见到「一条龙和配置组任务结束」标志，"
                                                                 "等待后续「任务结束」")
                                            onedragon_done_line = True
                                if ordered_done and onedragon_done_line and "任务结束" in line:
                                    seen.add("任务结束")
                                if ordered_done:
                                    # 焦点异常自证：BetterGI 明确写出「当前获取焦点的窗口
                                    # 不是原神」，说明该任务是拿不到焦点时被结束的，任务一行
                                    # 没跑（BetterGI 会判「任务结束」后直接跳到下一项）。
                                    # 由调用方按 focus_retry 判本次无效并重跑。
                                    if _FOCUS_ERR_MARK in line:
                                        focus_err_lines += 1
                                        if not focus_err_why:
                                            focus_err_why = line.strip()[:160]
                                    # 用户主动取消：BetterGI 停止热键 / 任务被取消 / 任务中断。
                                    # 这是人的操作，不能算焦点故障，否则会替用户反复重跑。
                                    if ("停止快捷键" in line or "任务被取消" in line
                                            or "任务中断" in line):
                                        user_cancel = True
                                    # 静默记录内嵌配置组完成情况：只在停止时做汇总，不逐条打印
                                    if "执行结束" in line and len(od_done_groups) < 50:
                                        _m_g = _re.search(r'配置组\s*"([^"]+)"\s*执行结束', line)
                                        if _m_g:
                                            od_done_groups.append(_m_g.group(1))
                                    # 一条龙启动观测：只关注"有没有启动执行"，
                                    # 启动确认后不再干预、不再反复提示（见函数 docstring）
                                    if "参数指定的一条龙配置" in line:
                                        if not saw_od_param:
                                            log_func("info", f"[BetterGI] {line.strip()[:120]}")
                                        saw_od_param = True
                                        if expect_od_config and expect_od_config not in line:
                                            log_func("warn", f"[BetterGI] 一条龙配置与预期不一致（预期 {expect_od_config}）："
                                                             f"{line.strip()[:120]}")
                                    if "一条龙任务执行" in line or "配置组任务执行" in line:
                                        # 阶段进度逐个打印（1/8、2/8 …）：只打首个会让人
                                        # 以为卡在第一步。按 i/N 去重，同一行因增量读取被半行
                                        # 截断后重读到也只算一次，不重复刷屏。
                                        # 「一条龙任务执行 i/N」与「配置组任务执行 i/N」是两段
                                        # 独立计数。进度分母以「一条龙」任务总数为准，分子取
                                        # 一条龙已做项 + 配置组已做项的累计值（如 4/8 与 3/4
                                        # -> 一条龙+配置组进度 7/8），配置组明细只作附注。
                                        _od_line = line.strip()[:120]
                                        _is_cg = "配置组任务执行" in _od_line
                                        _m_od = _re.search(r"(\d+)\s*/\s*(\d+)", _od_line)
                                        if _m_od:
                                            _cur_i = int(_m_od.group(1))
                                            _cur_n = int(_m_od.group(2))
                                            # 去重键带类型前缀，避免一条龙与配置组同号 i/N 互顶
                                            _od_key = f"{'cg' if _is_cg else 'od'}:{_cur_i}/{_cur_n}"
                                            if _is_cg:
                                                od_cg_i, od_cg_n = _cur_i, _cur_n
                                            else:
                                                od_cur_i, od_cur_n = _cur_i, _cur_n
                                                if _cur_i <= 1:
                                                    # 新一轮开跑（1/N）：上一轮的配置组计数作废
                                                    od_cg_i, od_cg_n = 0, 0
                                        elif (not _re.search(r"\d+\s*/\s*\d+", _od_line)
                                              and (_re.search(r"[\d/:：\s]\s*$", _od_line)
                                                   or ":" not in _od_line)):
                                            _od_key = ""   # 半行截断（尾数字/斜杠/无冒号），等完整行再打
                                        else:
                                            _od_key = _od_line
                                        if _od_key and _od_key != od_progress:
                                            od_progress = _od_key
                                            if od_cur_n:
                                                _sum_i = od_cur_i + od_cg_i
                                                _sum_n = od_cur_n
                                                _tail = (f"（一条龙 {od_cur_i}/{od_cur_n}，"
                                                         f"配置组 {od_cg_i}/{od_cg_n}）"
                                                         if od_cg_n else "")
                                                log_func("info",
                                                         f"[BetterGI] 一条龙+配置组进度 {_sum_i}/{_sum_n}"
                                                         f"{_tail}｜{_od_line}")
                                            elif od_cg_n:
                                                log_func("info",
                                                         f"[BetterGI] 配置组进度 {od_cg_i}/{od_cg_n}"
                                                         f"｜{_od_line}")
                                            else:
                                                log_func("info", f"[BetterGI] {_od_line}")
                                        saw_od_progress = True
                                    if (saw_od_param or saw_od_progress) and not od_started:
                                        od_started = True
                                        if not od_run_at:
                                            od_run_at = _time.time()
                                        log_func("ok", "[BetterGI] 已确认一条龙启动执行，后续仅静默等待完成，"
                                                       "不再做任何窗口/画面干预")
                                    if "实例 IPC v2 已启动" in line and "Secondary" in line:
                                        if not saw_secondary:
                                            log_func("warn", "[BetterGI] 本次启动的 BetterGI 被识别为非主实例"
                                                             "（参数不会转给已在运行的主实例）")
                                        saw_secondary = True
                        last_size[p] = sz
                        last_line = line.strip()[-200:]
                        last_progress = _time.time()
                except Exception:
                    pass
            # —— 人为因素观测（一条龙已启动后启用）：只"看"，不"动" ——
            # 用户在一条龙跑的时候常切去干别的事。这里每隔 2s 采样一次前台窗口进程，
            # 记录失焦事件、持续时间与成因（人为切屏 / 无输入疑似程序抢前台）。
            # 硬约束：绝不还原、前置、置顶、激活原神窗口，不告警刷屏，也不改变完成判定。
            if ordered_done and od_started:
                _now_fg = _time.time()
                if _now_fg - _fg_sample_at >= 2.0:
                    _fg_sample_at = _now_fg
                    try:
                        _fg = _foreground_info()
                    except Exception:
                        _fg = None
                    if _fg is not None:
                        _fg_exe = _fg.get("exe") or ""
                        if _fg_exe in GAME_EXE_NAMES:
                            if _blur_since:
                                _dur = int(_now_fg - _blur_since)
                                blur_total += _dur
                                _blur_since = 0.0
                                log_func("info", f"[BetterGI] 已切回原神前台，本次失焦 {_dur} 秒"
                                                 "（一条龙监控未中断）")
                        elif not _blur_since:
                            _blur_since = _now_fg
                            blur_count += 1
                            # 归因按「前台归属」判，不再用 GetLastInputInfo：
                            # BetterGI 执行任务时一直在模拟键鼠，会刷新全局输入计时，
                            # 「1.5 秒内有输入」恒成立，据此判人为切屏必然误报。
                            _kind = _fg_owner_kind(_fg)
                            if _kind == "owner":
                                blur_owner += 1
                                _why = "原神失焦：前台是本工具 / BetterGI 自身进程"
                            elif _kind == "desktop":
                                blur_desktop += 1
                                _why = "原神失焦：前台是桌面 / 系统界面（多为 BetterGI 自行切屏）"
                            else:
                                blur_app += 1
                                _why = "原神失焦：前台是其它应用"
                            log_func("info", f"[BetterGI] {_why}：{_fg_exe or '未知'}，"
                                             "一条龙继续监控，不做任何窗口干预")
            # —— 静默应对（一条龙）：只看启动，不干预执行过程 ——
            # 一条龙的唯一关注点：有没有启动执行。未启动（参数没被受理）会静默空转，
            # 不能干等到 timeout_sec（常为 7200s）。因此：
            #   ㆍ未见到启动标志且已静默/超过启动容忍 → 先做一次启动救援（还原+前置窗口），
            #     再静默则判「参数未被接受」提前返回；
            #   ㆍ已启动后（od_started=True）→ 不判失败、不提示刷屏、不做任何窗口动作，
            #     静默等到完成标志（用户可能在一条龙跑的时候用这台电脑做别的事）。
            # 失败前先回看日志尾部，防止监控起点晚于标志写出造成误判。
            if ordered_done and not od_started:
                _now = _time.time()
                _silent = _now - last_progress
                _elapsed = _now - od_started_at
                _grace = max(stall_sec * 2, 180)
                if _silent >= stall_sec or _elapsed >= _grace:
                    if _bettergi_log_tail_contains(log_dir, date_str, "参数指定的一条龙配置"):
                        saw_od_param = True
                        od_started = True
                        if not od_run_at:
                            od_run_at = _time.time()
                        last_progress = _now
                        log_func("ok", "[BetterGI] 日志尾部已存在「参数指定的一条龙配置」，判定一条龙已启动执行")
                    elif saw_secondary:
                        log_func("err", "[BetterGI] 本次启动的 BetterGI 被识别为非主实例，一条龙启动参数 "
                                        "不会转给已在运行的主实例，提前判失败")
                        _log_od_cost(False)
                        return False
                    elif not recovered:
                        # 启动救援（仅限"还没确认启动"阶段）：一条龙没起来时原神窗口可能被
                        # 最小化/遮挡导致参数受理后也走不动，这里还原并前置一次再观察。
                        # 已确认启动后（od_started=True）绝不进入本分支，不干扰用户。
                        recovered = True
                        if _LAUNCH_TOUCH_GENSHIN_WINDOW:
                            log_func("warn", f"[BetterGI] 启动后已过 {int(_elapsed)} 秒，仍没见到「参数指定的一条龙配置」/"
                                             "「一条龙任务执行」进度，先还原并前置原神窗口后继续观察")
                            try:
                                _ensure_genshin_window_ready(log_func)
                            except Exception:
                                pass
                        else:
                            log_func("warn", f"[BetterGI] 启动后已过 {int(_elapsed)} 秒，仍没见到「参数指定的一条龙配置」/"
                                             "「一条龙任务执行」进度，继续观察（不干预游戏窗口）")
                        # 救援后重新计时：给恢复动作一个观察期，避免刚救援就判死
                        last_progress = _time.time()
                        od_started_at = _time.time()
                    else:
                        log_func("err", f"[BetterGI] 启动后已过 {int(_elapsed)} 秒，仍没见到「参数指定的一条龙配置」/"
                                        "「一条龙任务执行」进度，判定一条龙启动参数没有被接受"
                                        "（单实例拦截/参数未生效），一条龙未启动，提前判失败，不再干等")
                        _log_od_cost(False)
                        return False
            # —— 执行期卡死检测（三轴：日志 + 进程 CPU + 画面，hang_sec>0 时启用）——
            # 现场问题：一条龙跑着跑着卡住，日志停更、不写报错，旧逻辑只能干等到
            # timeout_sec（常 7200s），用户只能手动重跑。实测（12-08~12-28，一条龙段
            # 64 段 / 15 小时，只统计「一条龙任务执行:」到「一条龙和配置组任务结束」）：
            #   · 段内 >=120s 静默 19 次：人为暂停 3、自动剧情 7（最长 1230s）、
            #     杂项 3、ONNX 加载 1、战斗 4（恰好 120s，BetterGI 会自己报
            #     「中间态等待超过 120000 ms」）；
            #   · 长脚本不影响判定：最长脚本跑 17 分钟，但每 30~60 秒写一次
            #     「交互或拾取」。判据看"有没有新日志"，不看"任务跑了多久"。
            # 三轴取"或"：任一项有活动即视为在跑，累计清零。
            #   日志有新行 / CPU 窗口增量 >= hang_cpu_min / 画面相似度 < hang_act_sim。
            # 无活动累计分档（默认）：60s 标记 → 150s 告警 → 180s 判死返 False；
            # 剧情上下文（最近日志是自动剧情/点击黑屏）整体放宽到 1800s；
            # 画面连续 4 次相似度 >=95% 且累计 90s → 提前判死（快通道）。
            # 人为因素一律不计：本软件暂停、用户点停止、原神在前台且近 1.5s 有键鼠输入。
            if ordered_done and od_started and hang_sec and hang_sec > 0 \
                    and not (hang_state is not None and hang_state.get("hang")):
                _now_h = _time.time()
                _story_h = ("自动剧情" in last_line) or ("点击黑屏" in last_line) \
                           or ("点击底部三角形" in last_line)
                _restart_h = hang_story_sec if _story_h else hang_restart_sec
                _mark_h = max(60, int(_restart_h * 0.35))
                _alert_h = max(90, int(_restart_h * 0.8))
                _human_why = ""
                if pause_event is not None and not pause_event.is_set():
                    _human_why = "本软件处于暂停状态（人为操作）"
                else:
                    try:
                        _fg_h = _foreground_info()
                    except Exception:
                        _fg_h = None
                    if _fg_h is not None and (_fg_h.get("exe") or "") in GAME_EXE_NAMES \
                            and _fg_h.get("human"):
                        _human_why = "原神在前台且有键鼠输入（人为操作）"
                _silent_h = _now_h - last_progress
                if _human_why:
                    if dead_sec:
                        log_func("info", f"[BetterGI] 检测到{_human_why}，取消本次卡死判定")
                    dead_sec = 0.0
                    hang_stage = 0
                    hang_freeze_cnt = 0
                    hang_cpu_base = None
                    hang_gray = None
                    last_progress = _now_h
                elif _silent_h < hang_sec:
                    if dead_sec:
                        log_func("info", "[BetterGI] 日志已恢复更新，解除卡死标记")
                    dead_sec = 0.0
                    hang_stage = 0
                    hang_freeze_cnt = 0
                    hang_cpu_base = None
                    hang_gray = None
                elif od_run_at and _now_h - od_run_at < hang_start_grace:
                    # 开跑后的豁免期：ONNX 模型加载实测最长 181s，此间只观察不重启
                    if not hang_notice_at:
                        hang_notice_at = _now_h
                        log_func("info", f"[BetterGI] 卡死观测已就绪（三轴：日志/CPU/画面），"
                                        f"开跑 {hang_start_grace} 秒内只观察不重启")
                    dead_sec = 0.0
                    hang_stage = 0
                    hang_freeze_cnt = 0
                    hang_cpu_base = None
                    hang_gray = None
                else:
                    if hang_pending_at == 0.0 or _now_h - hang_pending_at >= hang_sample_sec:
                        # 采样 1/2：进程 CPU 增量
                        _cpu_now = _proc_cpu_seconds(_HANG_PROC_NAMES)
                        _delta = None
                        if _cpu_now is not None and hang_cpu_base is not None:
                            _delta = _cpu_now - hang_cpu_base
                        hang_cpu_base = _cpu_now
                        # 采样 2/2：画面相似度（抓不到帧就让画面轴退场，不刷屏）
                        _sim = None
                        if hang_frame and hang_frame_ok:
                            try:
                                _hwnd_h = _hang_genshin_hwnd()
                                _small_h = _hang_frame_small(_hwnd_h) if _hwnd_h else None
                            except Exception:
                                _small_h = None
                            if _small_h is None:
                                hang_frame_miss += 1
                                if hang_frame_miss >= 3:
                                    hang_frame_ok = False
                                    log_func("info", "[BetterGI] 抓不到游戏画面"
                                                     "（独占全屏或窗口最小化），"
                                                     "本次卡死判定退回日志+CPU 双轴")
                            else:
                                hang_frame_miss = 0
                                if hang_gray is not None:
                                    _sim = _hang_frame_sim(hang_gray, _small_h)
                                hang_gray = _small_h
                        hang_pending_at = _now_h
                        # 画面轴只在"完全冻结"（相似度 >= hang_free_sim）时才算无活动；
                        # 轻微变化（待机呼吸/粒子/渲染抖动，相似度 0.80~0.95）一律按
                        # "还在跑"处理——宁可漏判也不误判，误重启比多等更伤。
                        _cpu_live = (_delta is not None and _delta >= hang_cpu_min)
                        _screen_live = (_sim is not None and _sim < hang_free_sim)
                        if _cpu_live or _screen_live:
                            if dead_sec >= _mark_h:
                                if _cpu_live:
                                    _why_live = "进程仍在运行"
                                elif _sim is not None and _sim < hang_act_sim:
                                    _why_live = f"画面仍在变化（相似度 {int(_sim * 100)}%）"
                                else:
                                    _why_live = f"画面仍有轻微变化（相似度 {int(_sim * 100)}%）"
                                log_func("info", f"[BetterGI] 日志已静默 {int(_silent_h)} 秒，"
                                                 f"但{_why_live}，判定为正常等待"
                                                 "（剧情/加载/战斗），继续观察")
                                hang_recheck += 1
                            dead_sec = 0.0
                            hang_stage = 0
                            hang_freeze_cnt = 0
                        else:
                            # 走到这里 = 日志静默 + CPU 不动 + 画面冻结（画面轴缺席时只看前两项）
                            dead_sec += hang_sample_sec
                            if _sim is not None:
                                hang_freeze_cnt += 1
                            else:
                                hang_freeze_cnt = 0
                    _freeze_hit = (hang_freeze_cnt >= hang_freeze_frames
                                   and dead_sec >= hang_freeze_sec)
                    if dead_sec >= _restart_h or _freeze_hit:
                        if _freeze_hit and dead_sec < _restart_h:
                            _why_hang = (f"画面连续 {hang_freeze_cnt} 次采样相似度 ≥"
                                         f"{int(hang_free_sim * 100)}%，进程与日志均无活动")
                        else:
                            _why_hang = "日志无更新、进程无 CPU 活动、画面无变化"
                        log_func("err", f"[BetterGI] 判定执行卡死：{_why_hang}，已累计 "
                                        f"{int(dead_sec)} 秒（日志静默 {int(_silent_h)} 秒），"
                                        "准备关闭 BetterGI 并重新下发本次任务")
                        if hang_state is not None:
                            hang_state["hang"] = True
                            hang_state["silent_sec"] = int(_silent_h)
                            hang_state["dead_sec"] = int(dead_sec)
                            hang_state["freeze"] = bool(_freeze_hit)
                        _log_od_cost(False)
                        return False
                    if dead_sec >= _alert_h and hang_stage < 2:
                        hang_stage = 2
                        _ctx_h = "（当前处于自动剧情场景，阈值已放宽）" if _story_h else ""
                        log_func("warn", f"[BetterGI] 三轴均无活动 {int(dead_sec)} 秒{_ctx_h}，"
                                        f"疑似卡住，再观察 "
                                        f"{int(max(1, _restart_h - dead_sec))} 秒即自动重启"
                                        "（按停止/暂停或日志恢复即取消）")
                    elif dead_sec >= _mark_h and hang_stage < 1:
                        hang_stage = 1
                        log_func("warn", f"[BetterGI] 日志已 {int(_silent_h)} 秒无更新，"
                                        "进程与画面也无活动，开始标记观察（未到重启阈值）")
            # od_started 为 True 时：进入"只看完成"状态，这里刻意不做任何事。
            if all(kw in seen for kw in keywords):
                if ordered_done:
                    # 对齐旧版：整条龙真正完成后等待 10 秒再收尾（可被停止中断）
                    log_func("info", "[BetterGI] 已满足完成条件，等待 10 秒确认收尾...")
                    for _ in range(10):
                        if stop_event is not None and stop_event.is_set():
                            _stop_brief("完成收尾等待中被停止")
                            return False
                        _time.sleep(1)
                    log_func("ok", "[BetterGI] 已确认一条龙任务真正结束（配置组完成 + 任务结束）")
                    if blur_count:
                        _tail = int(_time.time() - _blur_since) if _blur_since else 0
                        log_func("info", f"[BetterGI] 一条龙期间原神失焦 {blur_count} 次、累计 "
                                         f"{blur_total + _tail} 秒（自身进程 {blur_owner} 次、"
                                         f"桌面/系统界面 {blur_desktop} 次、其它应用 {blur_app} 次）"
                                         + ("，结束时仍处于失焦状态" if _blur_since else ""))
                    # —— 焦点异常：本次有任务没真正执行，判无效交由调用方重跑 ——
                    # 日志出现了「当前获取焦点的窗口不是原神」= BetterGI 拿不到焦点就把
                    # 该任务判成「任务结束」，任务一行没跑。这种缺口靠事后拉回前台补不了，
                    # 只能重新下发同一任务（2026-12-30 不高兴账号实测：邮件任务被这样跳过）。
                    # 用户主动取消（停止热键/取消任务）不计入，避免替人反复重跑。
                    if focus_retry and focus_err_lines > 0 and not user_cancel:
                        log_func("warn", f"[BetterGI] 检测到焦点异常 {focus_err_lines} 次"
                                         f"（{focus_err_why}），该任务是在拿不到焦点时被结束的，"
                                         "本项实际未执行；判定本次一条龙有缺口，交由上层重跑")
                        if hang_state is not None:
                            hang_state["focus_lost"] = True
                            hang_state["focus_lines"] = int(focus_err_lines)
                            hang_state["focus_why"] = focus_err_why
                        _log_od_cost(False)
                        return False
                else:
                    log_func("ok", f"[BetterGI] 已确认关键词：{'、'.join(seen)}")
                _log_od_cost(True)
                return True
        else:
            if not find_proc("BetterGI.exe") and not find_proc("BetterGI"):
                log_func("ok", "[BetterGI] 进程已退出")
                return True
        _heartbeat += 1
        # 一条龙场景降低心跳频率：执行期间用户可能在用电脑，日志不刷屏
        _hb_every = 300 if ordered_done else 60
        if keywords and _heartbeat % _hb_every == 0:
            log_func("info", f"[BetterGI] 仍在等待（已过 {int(_time.time() - (deadline - timeout_sec))} 秒）："
                             f"已见 {'、'.join(sorted(seen)) if seen else '无'}，"
                             f"缺 {'、'.join(sorted(set(keywords) - seen))}")
        _time.sleep(1)
    if blur_count:
        _tail = int(_time.time() - _blur_since) if _blur_since else 0
        log_func("warn", f"[BetterGI] 一条龙期间原神失焦 {blur_count} 次、累计 {blur_total + _tail} 秒"
                         f"（自身进程 {blur_owner} 次、桌面/系统界面 {blur_desktop} 次、"
                         f"其它应用 {blur_app} 次）"
                         + ("，当前仍处于失焦状态" if _blur_since else ""))
    # 超时退出时也把焦点缺口交出去：任务没执行完，重跑一次可能就补上了
    if focus_retry and focus_err_lines > 0 and not user_cancel and hang_state is not None:
        hang_state["focus_lost"] = True
        hang_state["focus_lines"] = int(focus_err_lines)
        hang_state["focus_why"] = focus_err_why
    log_func("warn", f"[BetterGI] 等待超时（最多 {timeout_sec} 秒），条件仍未满足"
                     f"{'：' + '、'.join(set(keywords) - seen) if keywords else '（进程未退出）'}")
    _log_od_cost(False)
    return False


# BetterGI 在调度组执行期间持续校验前台窗口：一旦焦点被 BetterGI 自身窗口/弹窗抢走，
# 截图与脚本就会"暂停"，日志只刷下面这些行（实测可连刷 100 行、脚本一行不跑）。
# 这类行属于"卡死证据"，不能当作进展刷新 last_progress。
_FOCUS_LOST_KWS = ("不是原神", "截图失败", "当前获取焦点的窗口为")


def monitor_config_group(date_str, group_name, timeout_sec, log_func, stop_event=None,
                         log_dir=None, baseline=None, stall_sec=90, start_grace=180,
                         refocus="passive", max_grab=10):
    """等待指定调度组在 BetterGI 日志中写出"执行结束"。

    baseline: 可选，{日志路径: 文件大小} 起点快照。调用方应在**启动 BetterGI
    （--startGroups）之前**采集并传入，使 gate 等待/启动耗时期间写出的"执行结束"
    仍能被读到；不传则以本函数开始时刻的文件大小为起点（旧行为）。
    stall_sec: 连续无任何新增日志的容忍秒数。超时先自救一次（还原并前置游戏窗口），
    再次超时则按"是否出现开始执行/遮罩窗口启动"给出精确失败原因并提前返回，
    避免出现 BetterGI 静默空转、工具干等 600s 的情况。
    start_grace: 启动看门狗（秒），从监控开始计。超过该时长仍未见"开始连续执行
    选中配置组"，直接判 --startGroups 未生效并提前失败。必要性：BetterGI 启动阶段
    会持续刷 DBG 日志（ONNX 加载等），last_progress 一直刷新，stall 分支永远等不到
    静默，只能干等到 timeout；实测启动到写出开始标志最长约 94s（含实例自重启一次），
    故默认 180s。传 0 关闭。
    refocus: 焦点异常时的处理策略。
    - "onpaused"（识别uid 组使用）：默认零干预，**只在 BetterGI 日志明确写出**
      「不是原神，暂停 / 截图失败」时才切回游戏一次（限频 3.5s），且不碰 BetterGI
      自己的窗口。启动阶段绝不巡检/抢焦点——那才是 2026-11-09「开 BetterGI 卡桌面」
      的原因（BetterGI 主窗口/遮罩被打断，它自己回不到游戏）。连续切回 max_grab
      次仍无效则停手并告警，避免与 BetterGI 形成拉锯。
    - "passive"（默认，一条龙/切换组等长任务）：尊重用户操作，判定为人工切走时不抢，
      限频 3.5s。
    - "off"：完全不动窗口，只记日志。
    """
    log_func = log_func or (lambda *_: None)
    # BetterGI 日志实际输出为 `配置组 "切换大号" 执行结束`（组名带引号），
    # 兼容两种写法避免关键词失配导致误判超时
    kw = f'"{group_name}" 执行结束'
    kw2 = f"{group_name} 执行结束"
    log_dir = log_dir or _bettergi_log_dir()
    log_func("info", f"[BetterGI] 开始等待调度组「{group_name}」完成信号（最长 {timeout_sec} 秒，等待的关键词：{kw}）")
    deadline = _time.time() + timeout_sec
    last_size = {}
    last_activate = 0.0  # 最近一次主动激活原神窗口的时间戳（限频用）
    last_progress = _time.time()  # 最近一次读到"真实进展"日志的时间戳（判"卡死"用）
    saw_start = False   # 是否见到"开始连续执行选中配置组"（证明 --startGroups 生效）
    saw_mask = False    # 是否见到遮罩窗口启动/脚本执行日志（证明画面可截取）
    saw_task_start = False  # 是否见到「任务启动！/开始执行JS脚本」（证明任务真的开跑）
    start_seen_at = 0.0     # 首次见到「开始连续执行」的时间戳（握手计时基准）
    handshake_sec = 25.0    # 见到开始标志后，必须在此时限内见到任务真正启动
    recovered = False   # 是否已做过一次画面自救
    mon_started = _time.time()  # 监控起点（启动看门狗基准）
    pause_hits = 0      # 「不是原神，暂停 / 截图失败」命中行数（焦点被抢的自证）
    last_pause_log = 0.0  # 暂停提示的打印限频（按时间，避免一秒命中多次时刷屏）
    last_fail_log = 0.0   # 抢前台失败提示的打印限频
    grab_tries = 0      # 「日志报暂停→切回游戏」的累计次数（onpaused 拉锯保护）
    grab_gave_up = False  # 已超过 max_grab 次仍无效，停止再抢
    yield_since = 0.0   # 用户在前台干别的事的起始时间戳（0 = 未让位）
    last_yield_log = 0.0  # "用户在别处、按让位策略不抢"提示的打印限频
    # 只读新增日志：起点优先用调用方启动前采集的 baseline（防止 gate 空等期间
    # 组已执行完毕、起始偏移被推到结束标志之后导致永远收不到信号），
    # 无 baseline 时退回监控开始时的文件大小，避免读历史旧"执行结束"造成误判
    for _p in _log_file_paths(log_dir, date_str, include_next_day=True):
        try:
            if baseline and _p in baseline:
                last_size[_p] = int(baseline.get(_p) or 0)
            else:
                last_size[_p] = os.path.getsize(_p)
        except Exception:
            last_size[_p] = 0
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            log_func("warn", f"[BetterGI] 监控调度组「{group_name}」已手动停止")
            return False
        if not find_proc("BetterGI.exe"):
            log_func("warn", f"[BetterGI] BetterGI 进程已提前退出，调度组「{group_name}」完成标志未出现，判定失败")
            return False
        # 维护"用户在前台干别的事"的连续时长：游戏回到前台、或前台变成自己人即清零。
        # 让位期内 BetterGI 暂停属预期行为，既不该抢窗口，也不该据此判任务失败。
        if _is_genshin_foreground():
            yield_since = 0.0
        elif _foreground_info().get("foreign"):
            if not yield_since:
                yield_since = _time.time()
        else:
            yield_since = 0.0
        yield_sec = (_time.time() - yield_since) if yield_since else 0.0
        yield_budget = (_FG_YIELD_MAX_SEC <= 0) or (yield_sec < _FG_YIELD_MAX_SEC)
        for p in _log_file_paths(log_dir, date_str, include_next_day=True):
            try:
                sz = os.path.getsize(p)
                pos = last_size.get(p, 0)
                if sz > pos:
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        f.seek(max(0, pos))
                        chunk = f.read()
                    real_progress = False   # 本批增量里是否含"真实进展"行
                    for line in chunk.splitlines():
                        if kw in line or kw2 in line:
                            log_func("ok", f"[BetterGI] 调度组「{group_name}」执行结束")
                            return True
                        if any(k in line for k in _FOCUS_LOST_KWS):
                            # BetterGI 明确暂停推进：焦点被 BetterGI/其它窗口抢走或截图失败。
                            # 这类行会让日志持续增长，但脚本一行没跑，绝不能算进展，
                            # 否则 last_progress 被无限刷新、stall 看门狗永远不触发。
                            pause_hits += 1
                            now_p = _time.time()
                            if now_p - last_pause_log >= 10:
                                last_pause_log = now_p
                                log_func("warn", f"[BetterGI] {line.strip()[:120]}"
                                                 f"（同类行累计 {pause_hits} 次）")
                            if now_p - last_activate >= 3.5:
                                last_activate = now_p
                                if refocus == "off":
                                    # 全程不碰窗口/焦点，只留痕
                                    if now_p - last_pause_log >= 1:
                                        log_func("warn", "[BetterGI] 焦点不在原神，按配置不做"
                                                          "抢焦点动作（避免打断 BetterGI 启动）")
                                elif refocus == "onpaused":
                                    # BetterGI 自己已经写出「不是原神，暂停 / 截图失败」=
                                    # 它确实没在推进，此时才切回游戏兜底。不碰 BetterGI
                                    # 自己的窗口，避免打断它的遮罩/截图器（那正是卡桌面根因）。
                                    if grab_gave_up:
                                        pass
                                    elif yield_budget and yield_sec > 0:
                                        # 用户正在别的程序里（看攻略/看视频/回消息）：
                                        # BetterGI 暂停是失焦的必然结果，此时抢回前台
                                        # 就是在打断用户，按让位策略先不抢。
                                        if now_p - last_yield_log >= 15:
                                            last_yield_log = now_p
                                            log_func("info", f"[BetterGI] 你在别的程序里已"
                                                             f" {int(yield_sec)} 秒，暂不切回游戏，"
                                                             "回到游戏后自动继续")
                                    elif grab_tries >= max_grab:
                                        grab_gave_up = True
                                        log_func("warn", f"[BetterGI] 已切回游戏 {grab_tries} 次仍未"
                                                          "恢复推进，停止抢焦点，请检查游戏画面是否"
                                                          "可截取（最小化/黑屏/分辨率异常）")
                                    else:
                                        grab_tries += 1
                                        _unminimize_genshin_window()
                                        if _restore_genshin_window():
                                            log_func("info", f"[BetterGI] 检测到「不是原神/截图失败」，"
                                                             f"已切回游戏前台（第 {grab_tries} 次）")
                                        elif now_p - last_fail_log >= 10:
                                            last_fail_log = now_p
                                            log_func("warn", "[BetterGI] 切回游戏前台失败"
                                                             "（系统不允许别的程序抢焦点），稍后重试")
                                elif _foreground_info().get("human"):
                                    log_func("info", "[BetterGI] 检测到人工切走游戏窗口，暂不抢焦点；"
                                                     "回到游戏后自动继续")
                                else:
                                    _unminimize_genshin_window()
                                    if _restore_genshin_window():
                                        log_func("info", "[BetterGI] 已把原神窗口抢回前台"
                                                         "（BetterGI 将自动恢复推进）")
                                    else:
                                        if now_p - last_fail_log >= 30:
                                            last_fail_log = now_p
                                            log_func("warn", "[BetterGI] 抢回原神窗口前台失败"
                                                             "（系统不允许别的程序抢焦点），继续重试")
                            continue
                        if "当前不在游戏主界面" in line or "等待进入主界面" in line:
                            log_func("info", f"[BetterGI] {line.strip()[:120]}")
                            # BetterGI 自身要等 30s 后才自动恢复焦点；工具侧立即激活原神窗口，
                            # 让截图器尽快抓到主界面帧，避免切换组长时间空等。
                            # refocus="off"（识别uid）时同样不碰窗口，交给 BetterGI 自己恢复。
                            now = _time.time()
                            if refocus != "off" and now - last_activate >= 15:
                                last_activate = now
                                if _restore_genshin_window():
                                    log_func("info", "[BetterGI] 已激活原神窗口，等待主界面判定...")
                        # 仅转发真正涉及本调度组的日志行（形如 配置组:"a" / 配置组 "a"），
                        # 避免配置组名为单字母（如 a）时命中几乎每一行，把 BetterGI 的
                        # 模块名 header 行（DBG/INF）全量搬进调度器日志刷屏。ERR 行始终保留。
                        _grp_pat = r'配置组\s*[:：]?\s*"' + re.escape(str(group_name)) + r'"'
                        if re.search(_grp_pat, line) or "[ERR]" in line:
                            log_func("info", f"[BetterGI] {line.strip()[:120]}")
                        if "开始连续执行" in line or "开始执行配置组" in line:
                            if not saw_start:
                                start_seen_at = _time.time()
                            saw_start = True
                        if ("任务启动！" in line or "开始执行JS脚本" in line
                                or "加载完成，共" in line):
                            if not saw_task_start:
                                saw_task_start = True
                                if start_seen_at:
                                    log_func("info", "[BetterGI] 调度组「%s」已进入任务执行"
                                                     "（启动握手 %.1f 秒）"
                                                     % (group_name, _time.time() - start_seen_at))
                        if "实例 IPC v2 已启动：Secondary" in line:
                            log_func("err", "[BetterGI] 本次启动的 BetterGI 被识别为非主实例，调度组启动参数"
                                            "不会转给已在运行的主实例，调度组不会执行，立即判失败")
                            return False
                        if ("遮罩窗口已启动" in line or "脚本执行结束" in line) and not saw_mask:
                            saw_mask = True
                            log_func("info", f"[BetterGI] {line.strip()[:120]}")
                        real_progress = True
                    last_size[p] = sz
                    if real_progress:
                        last_progress = _time.time()
            except Exception:
                pass
        now2 = _time.time()
        # 注意：识别uid 组（refocus="off"）在此阶段同样不做任何前台巡检/抢焦点。
        # BetterGI 主窗口与遮罩窗口启动本身就会激活自己，工具若在此抢回原神，
        # 会打断它的初始化，用户看到的就是"开了 BetterGI 就卡在桌面"。
        # 启动看门狗：BetterGI 启动阶段会持续刷 DBG 日志（ONNX 加载、IPC、WebView2 等），
        # last_progress 一直被刷新，stall 分支永远等不到"静默"，遇到实例占位/参数没传
        # 就只能干等到 timeout。故单独按"监控起点 + start_grace"判断开始标志是否出现。
        # 任务启动握手门：见到「开始连续执行」只证明 --startGroups 生效，不等于任务真的开跑。
        # 实测 BetterGI 会停在"遮罩没起来/画面截不到"阶段持续刷 DBG 噪音，日志一直在涨，
        # stall 判据被噪音保活，只能干等 90 秒以上。故以「任务启动！」为硬握手点，
        # 超时即判本次启动失败，交给上层重启重试。
        if saw_start and not saw_task_start and start_seen_at:
            if (now2 - start_seen_at) >= handshake_sec:
                log_func("warn", "[BetterGI] 失败诊断：游戏窗口 %s" % _describe_genshin_window())
                log_func("err", "调度组「%s」已接受启动参数 %.0f 秒，仍未出现「任务启动！」，"
                                "判定本次启动失败（遮罩未起/画面不可截取），准备重启 BetterGI 重试"
                                % (group_name, now2 - start_seen_at))
                return False

        if start_grace and not saw_start and (now2 - mon_started) >= start_grace:
            log_func("warn", f"[BetterGI] 失败诊断：游戏窗口 {_describe_genshin_window()}")
            log_func("err", f"[BetterGI] 已等 {int(now2 - mon_started)} 秒，仍没见到「开始连续执行选中配置组」，"
                            "判定调度组启动参数没有生效（残留实例占位/参数未传递/实例降级），"
                            "调度组未启动，提前判失败")
            return False
        # 焦点被抢导致的"假进展"：日志一直在刷「不是原神，暂停/截图失败」，但脚本
        # 一行不跑。上面命中时已限频抢回前台；若持续抢不回来，则提前失败并给出精确
        # 原因，不再干等到 timeout（实测可连刷 100 行、刷满 100s 后照样超时）。
        if pause_hits and (now2 - last_progress) >= max(45, int(stall_sec)):
            if yield_budget:
                # 用户正在别的程序里：BetterGI 暂停是预期行为，据此判失败等于惩罚
                # 用户切屏。让位期内只留痕，超过 _FG_YIELD_MAX_SEC 才回到原判定。
                if now2 - last_yield_log >= 15:
                    last_yield_log = now2
                    log_func("info", f"[BetterGI] 你在别的程序里已 {int(yield_sec)} 秒，"
                                     "BetterGI 暂停属正常，按让位策略暂不抢回，回到游戏后自动继续")
            else:
                log_func("warn", f"[BetterGI] 失败诊断：游戏窗口 {_describe_genshin_window()}")
                log_func("err", f"[BetterGI] 调度组「{group_name}」已经 {int(now2 - last_progress)} 秒停在"
                                f"「不是原神，暂停/截图失败」（已命中 {pause_hits} 次），"
                                "焦点无法回到游戏窗口，判定执行失败")
                return False
        # 静默（stall）应对：BetterGI 启动后若出现"开始连续执行"却一行不出（遮罩窗口
        # 没起来 / 游戏画面截不到），或连"开始连续执行"都没有（--startGroups 未生效），
        # 先自救一次（还原并前置游戏窗口），再静默则按阶段给出精确原因并提前返回
        if now2 - last_progress >= stall_sec:
            if not recovered:
                recovered = True
                log_func("warn", f"[BetterGI] 调度组「{group_name}」已 {int(now2 - last_progress)} 秒"
                                 "无任何新增日志")
                if yield_budget and yield_sec > 0:
                    # 用户正在别的程序里看攻略/看视频：BetterGI 因失焦静默属正常，
                    # 此时恢复游戏画面就是抢焦点打断用户，先让位，等其回到游戏。
                    log_func("info", f"[BetterGI] 你在别的程序里已 {int(yield_sec)} 秒，"
                                     "按让位策略暂不恢复游戏画面，回到游戏后自动继续")
                    recovered = False
                elif refocus == "off" or not _LAUNCH_TOUCH_GENSHIN_WINDOW:
                    # 识别uid 组 / 已关闭启动链路窗口干预：自救也不碰窗口
                    # （还原/前置同样会抢焦点、打断 BetterGI）
                    log_func("info", "[BetterGI] 按配置不干预窗口，继续等待 BetterGI 自身恢复")
                else:
                    log_func("warn", "[BetterGI] 尝试恢复游戏画面")
                    ok_r, info_r = _ensure_genshin_window_ready(log_func)
                    log_func("info" if ok_r else "warn", f"[BetterGI] 画面恢复：{info_r}")
                last_progress = _time.time()
            else:
                quiet = int(stall_sec) * 2
                log_func("warn", f"[BetterGI] 失败诊断：游戏窗口 {_describe_genshin_window()}")
                if not saw_start:
                    log_func("err", f"[BetterGI] {quiet} 秒内没见到「开始连续执行选中配置组」，"
                                    "判定调度组启动参数没有生效（残留实例占位或参数未传递），调度组未启动")
                elif not saw_mask:
                    log_func("err", f"[BetterGI] 调度组「{group_name}」已开始但遮罩窗口未启动、"
                                    "无脚本执行日志，游戏画面不可截取，判定执行失败")
                else:
                    log_func("err", f"[BetterGI] 调度组「{group_name}」长时间无进展日志，判定执行失败")
                return False
        _time.sleep(1)
    log_func("warn", f"[BetterGI] 等待调度组「{group_name}」执行结束超时（最多 {timeout_sec} 秒）")
    return False


def monitor_main_world_entered(date_str, timeout_sec, log_func, stop_event=None,
                               log_dir=None, keywords=None, progress_sec=15):
    """等待"游戏已进入主界面"日志（游戏进入检测）。

    keywords: 进入判定关键词（任一命中即算已进入）。不同 BetterGI 版本/场景写出的
    提示文案不一致（"进入主界面" / "当前在游戏主界面" / "进入游戏世界"），旧版只认
    "进入主界面"，当 BetterGI 早已停在主界面时该文案不再写出，gate 必然空等满超时。
    progress_sec: 等待期间进度打印间隔（秒），避免界面长时间无输出像卡死。
    """
    log_func = log_func or (lambda *_: None)
    log_dir = log_dir or _bettergi_log_dir()
    kws = tuple(keywords) if keywords else ("进入主界面", "当前在游戏主界面",
                                            "进入游戏世界")
    deadline = _time.time() + timeout_sec
    _start_ts = _time.time()
    _next_progress = _start_ts + max(1, int(progress_sec or 15))
    last_size = {}
    # 只读新增日志：以监控开始时文件大小为起点，避免读到历史日志中的旧"进入主界面"造成误判
    for _p in _log_file_paths(log_dir, date_str, include_next_day=True):
        try:
            last_size[_p] = os.path.getsize(_p)
        except Exception:
            last_size[_p] = 0
    while _time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        for p in _log_file_paths(log_dir, date_str, include_next_day=True):
            try:
                sz = os.path.getsize(p)
                pos = last_size.get(p, 0)
                if sz > pos:
                    with open(p, "r", encoding="utf-8", errors="ignore") as f:
                        f.seek(max(0, pos))
                        for line in f:
                            if any(k in line for k in kws):
                                log_func("ok", "[BetterGI] 已检测到游戏进入主界面")
                                return True
                    last_size[p] = sz
            except Exception:
                pass
        if _time.time() >= _next_progress:
            _next_progress = _time.time() + max(1, int(progress_sec or 15))
            log_func("info", f"[BetterGI] 仍在等待游戏进入主界面（已等 "
                             f"{int(_time.time() - _start_ts)} 秒 / 最多 {timeout_sec} 秒）")
        _time.sleep(1)
    log_func("warn", f"[BetterGI] 等待进入主界面超时（最多 {timeout_sec} 秒）")
    return False


def _bettergi_log_tail_contains(log_dir, date_str, needle, tail_bytes=65536):
    """检查当天 BetterGI 日志**尾部**是否含指定关键字（只读，用于失败前回看）。"""
    try:
        for p in _log_file_paths(log_dir, date_str, include_next_day=True):
            try:
                size = os.path.getsize(p)
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    if size > tail_bytes:
                        f.seek(size - tail_bytes)
                    if needle in f.read():
                        return True
            except Exception:
                continue
    except Exception:
        return False
    return False


def _log_snapshot(log_dir, date_str):
    """采集 BetterGI 日志当前大小快照 {路径: 字节数}。

    供 monitor_config_group 的 baseline 使用：在启动 BetterGI（--startGroups）
    **之前**采集，使启动/gate 等待期间写出的"执行结束"仍属于增量范围。
    """
    snap = {}
    try:
        for p in _log_file_paths(log_dir, date_str, include_next_day=True):
            try:
                snap[p] = os.path.getsize(p)
            except Exception:
                snap[p] = 0
    except Exception:
        pass
    return snap


def _bettergi_log_growth(log_dir, date_str, baseline, max_bytes=262144):
    """返回 baseline 之后各日志文件**新增**的文本（只读）。

    BetterGI 日志按天一个文件（better-genshin-impactYYYYMMDD.log）追加写，
    启动前用 _log_snapshot 采字节基线，启动后读增量即可确认"本次实例真的起来了"。
    """
    if not log_dir:
        return ""
    chunks = []
    for p in _log_file_paths(log_dir, date_str, include_next_day=True):
        base = int((baseline or {}).get(p, 0) or 0)
        try:
            size = os.path.getsize(p)
            if size <= base:
                continue
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                f.seek(base)
                chunks.append(f.read(min(max_bytes, size - base)))
        except Exception:
            continue
    return "\n".join(chunks)


# ---------------------------------------------------------------- 通知明细
def onedragon_enabled_task_names(config_name, cfg=None):
    """按 TaskOrder 顺序返回该一条龙配置里已启用的任务名（供通知逐项汇报）。"""
    names = []
    nm = str(config_name or "").strip()
    if not nm:
        return names
    try:
        path = os.path.join(bettergi_onedragon_dir(cfg), "%s.json" % nm)
        if not os.path.isfile(path):
            return names
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return names
        defs = data.get("TaskDefinitions") or {}
        enabled = data.get("TaskEnabledList") or {}
        order = [str(u) for u in (data.get("TaskOrder") or [])]
        uids = order + [u for u in defs.keys() if u not in order]
        for u in uids:
            name = defs.get(u)
            if not isinstance(name, str) or not name.strip():
                continue
            if isinstance(enabled, dict) and enabled and not enabled.get(u):
                continue
            names.append(name.strip())
    except Exception:
        return []
    return names


_RE_OD_PROG = re.compile(u"一条龙任务执行[:：]\\s*(\\d+)\\s*/\\s*(\\d+)")
_RE_CG_PROG = re.compile(u"配置组任务执行[:：]\\s*(\\d+)\\s*/\\s*(\\d+)")
_RE_CG_LOAD = re.compile(u'配置组\\s*"([^"]{1,40})"\\s*加载完成')
_RE_CG_DONE = re.compile(u'配置组\\s*"([^"]{1,40})"\\s*执行结束')
_RE_LOG_HEAD = re.compile(u"^\\[\\d{2}:\\d{2}:\\d{2}")
_RE_ERR_TAIL = re.compile(u"异常|失败|超时|错误|无响应|不存在|未找到")


def _flow_short(text, limit=12):
    s = u" ".join(str(text or "").replace(u"\u3000", " ").split())
    s = s.strip(u"，,。;； ")
    if len(s) > limit:
        s = s[:limit] + u"…"
    return s


class FlowLogReport(object):
    u"""一轮账号执行的日志明细（只读解析，任何异常都不影响执行链路）。

    账号开始时建一份（采 BetterGI 日志字节基线），账号结束时 finish(ok) 解析增量，
    summary_lines() 得到「一条龙(N)：A✓ B✗ / 调度组：C✓ / 签到：…」这类文本，
    由 main 拼进 task.end 通知，替代原来只有「完成」两字的空壳汇报。
    """

    MAX_ERR = 3

    def __init__(self, log_dir=None, date_str="", baseline=None,
                 od_cfg="", cfg=None, groups=None,
                 account="", account_key=None, notify_errors=True):
        self.log_dir = str(log_dir or "")
        self.date_str = str(date_str or datetime.now().strftime("%Y%m%d"))
        try:
            self.base = (_log_snapshot(self.log_dir, self.date_str)
                         if baseline is None else baseline)
        except Exception:
            self.base = {}
        try:
            self.od_names = onedragon_enabled_task_names(od_cfg, cfg)
        except Exception:
            self.od_names = []
        self.want_groups = [str(g).strip() for g in (groups or []) if str(g).strip()]
        # ---- 执行期异常上报（不再是「只有桌面分身监视模式才报 BetterGI 异常」）
        # account：展示名，进通知文案；account_key：绑定键，用于路由到对应配置
        self.account = str(account or "")
        self.account_key = account_key
        self.notify_errors = bool(notify_errors)
        self._seen_errs = set()     # 已推送过的异常正文，防同一条重复刷屏
        self._push_n = 0            # 本账号已即时推送条数
        self._push_max = 6
        self._step_n = 0            # 本账号已上报的执行过程节点数
        self._steps_seen = set()    # 已上报过的过程节点正文，防日志重复行多推
        self._step_max = 30
        self._lock = threading.RLock()
        self._watch_stop = None
        self._watch_thr = None
        self.od_total = 0
        self.od_seq = 0
        self.od_steps = []
        self.od_done_all = False
        self.cg_steps = []
        self.cg_total = 0
        self.checkins = []
        self.errs = []
        self.collected = False
        self.done_ok = None
        self._err_pending = False

    # ---- 采集
    def _drain(self):
        """增量读一次 BetterGI 日志（可重复调用：每次都从上次基线往后读）。

        一次读满 256KB 上限时说明还有积压，就地再追一轮，避免异常密集时漏行。
        """
        if not self.log_dir:
            return self
        for _ in range(6):
            try:
                txt = _bettergi_log_growth(self.log_dir, self.date_str, self.base)
                self.base = _log_snapshot(self.log_dir, self.date_str)
            except Exception:
                return self
            body = str(txt or "")
            if not body.strip():
                return self
            for raw in body.split("\n"):
                line = raw.strip()
                if line:
                    try:
                        self._feed(line)
                    except Exception:
                        continue
            if len(body) < 262144:
                return self
        return self

    def collect(self):
        with self._lock:
            if self.collected:
                return self
            self.collected = True
            return self._drain()

    def poll(self):
        """执行期轮询：不吃 collected 标志，边跑边把新异常即时推出去。"""
        if self.collected:
            return self
        with self._lock:
            return self._drain()

    def start_watch(self, stop_event=None, interval=5.0):
        """任务执行期间的后台日志监视：每 interval 秒 poll 一次。

        背景：BetterGI 异常原先只在桌面分身「监视模式」里报（bg.fail/bg.retry），
        跑任务时的异常只被攒进 task.end 明细，任务没结束就没人知道。
        这里让执行任务同样能即时报 BetterGI 异常。
        """
        if not self.log_dir or not self.notify_errors:
            return self
        try:
            if self._watch_thr is not None and self._watch_thr.is_alive():
                return self
            evt = stop_event if isinstance(stop_event, threading.Event) else None
            self._watch_stop = threading.Event()
            inner = self._watch_stop
            gap = max(1.0, float(interval or 5.0))
            hard_end = time.time() + 6 * 3600.0   # 兜底：最长监视 6 小时

            def _loop():
                while True:
                    if inner.is_set() or time.time() > hard_end:
                        return
                    if evt is not None and evt.is_set():
                        return
                    try:
                        self.poll()
                    except Exception:
                        pass
                    if self.collected:
                        return
                    if inner.wait(gap):
                        return

            th = threading.Thread(target=_loop, name="bgi-log-watch", daemon=True)
            self._watch_thr = th
            th.start()
        except Exception:
            pass
        return self

    def stop_watch(self):
        try:
            if self._watch_stop is not None:
                self._watch_stop.set()
            th = self._watch_thr
            if th is not None and th.is_alive() and th is not threading.current_thread():
                th.join(1.0)
        except Exception:
            pass
        return self

    def _step(self, idx):
        for it in self.od_steps:
            if it["idx"] == idx:
                return it
        name = ""
        if 0 < idx <= len(self.od_names):
            name = self.od_names[idx - 1]
        it = {"idx": idx, "name": name or (u"第 %d 项" % idx), "done": False}
        self.od_steps.append(it)
        self.od_steps.sort(key=lambda x: x["idx"])
        return it

    def _cg(self, name, ok=None):
        raw = " ".join(str(name or "").split()).strip()
        nm = _flow_short(raw, 20)
        if self.want_groups:
            hit = False
            for g in self.want_groups:
                if g == raw or raw.startswith(g) or g.startswith(raw):
                    hit = True
                    break
            if not hit:
                return {"name": nm, "ok": bool(ok)}
        for it in self.cg_steps:
            if it["name"] == nm:
                if ok:
                    it["ok"] = True
                return it
        it = {"name": nm, "ok": bool(ok)}
        self.cg_steps.append(it)
        return it

    def _feed(self, line):
        raw = str(line or "")
        # BetterGI 的 [ERR] 行常常只有命名空间，真正原因写在下一行（不以时间戳开头），
        # 这里把下一行接上，否则通知里只会出现一串线程/类名
        if self._err_pending:
            self._err_pending = False
            if not _RE_LOG_HEAD.match(raw):
                self._note_err(raw)
                return
        m = _RE_OD_PROG.search(line)
        if m:
            idx, total = int(m.group(1)), int(m.group(2))
            if self.od_seq and idx > self.od_seq:
                _it = self._step(self.od_seq)
                _it["done"] = True
                self._push_step(self._od_text(self.od_seq, total, _it))
            self.od_seq, self.od_total = idx, total
            if idx > 0:
                self._step(idx)
            return
        if u"一条龙和配置组任务结束" in line or u"一条龙任务结束" in line:
            if self.od_seq:
                _it = self._step(self.od_seq)
                _it["done"] = True
                self._push_step(self._od_text(self.od_seq, self.od_total or len(self.od_steps), _it))
            self.od_done_all = True
            return
        m = _RE_CG_PROG.search(line)
        if m:
            self.cg_total = int(m.group(2))
            return
        m = _RE_CG_LOAD.search(line)
        if m:
            self._cg(m.group(1), None)
            return
        m = _RE_CG_DONE.search(line)
        if m:
            _it = self._cg(m.group(1), True)
            if _it.get("ok") and any(x["name"] == _it.get("name") for x in self.cg_steps):
                self._push_step(u"配置组 %s \u2713" % _it.get("name"))
            return
        if self.od_seq and u"任务结束" in line:
            _it = self._step(self.od_seq)
            _it["done"] = True
            self._push_step(u"%s \u2713" % _it.get("name"))
            return
        if (u"[ERR]" in line or u"执行失败" in line or u"任务失败" in line):
            # 剥掉「[时间][级别][Primary:S1:Pxxx:Txxx]」头部，只留人看得懂的正文；
            # 只剩命名空间的行先挂着，等下一行正文再记（见 _feed 开头）
            s = re.sub(u"^(\\[[^\\]]{0,80}\\]\\s*)+", u"", raw)
            s = re.sub(u"\\[Primary:[^\\]]*\\]", u"", s).strip()
            if re.match(u"^[A-Za-z][\\w.]{6,}$", s or ""):
                self._err_pending = True
            else:
                self._note_err(s)

    def _push_err(self, text):
        """执行期把 BetterGI 异常即时推出去（bg.fail 在 dispatcher 里属即时单发）。"""
        if not self.notify_errors:
            return
        try:
            s = " ".join(str(text or "").split())
            if not s:
                return
            # 去重按「去掉日期时间戳后的正文」算：同一条异常反复报只推一次
            tag = re.sub(r"^\[?\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2}"
                         r"(?:[.,]\d{1,6})?\]?\s*", "", s)[:120]
            if tag in self._seen_errs or self._push_n >= self._push_max:
                return
            self._seen_errs.add(tag)
            self._push_n += 1
            from notify import emit as _emit
            _emit("bg.fail", account=self.account or "任务执行", result="异常",
                  detail="执行任务 · " + _flow_short(s, 80),
                  account_key=self.account_key)
        except Exception:
            pass

    def _od_text(self, idx, total, it):
        """一条龙单项的过程文案：日志里有真实任务名就带上，没有就只报进度。"""
        nm = str((it or {}).get("name") or "")
        if re.match(u"^第 ?\\d+ ?项$", nm):
            nm = u""
        head = (u"一条龙 %d/%d" % (idx, total)) if total else u"一条龙"
        return (u"%s %s \u2713" % (head, nm)).replace(u"  ", u" ")

    def _push_step(self, text):
        """执行过程节点：只进通知汇总，不单独推送（dispatcher 会攒到任务收尾合并成一条）。"""
        if not self.notify_errors:
            return
        try:
            s = " ".join(str(text or "").split())
            if not s or s in self._steps_seen or self._step_n >= self._step_max:
                return
            self._steps_seen.add(s)
            self._step_n += 1
            from notify import emit as _emit
            _emit("task.step", account=self.account or "任务执行", result="",
                  detail=_flow_short(s, 60), account_key=self.account_key)
        except Exception:
            pass

    def _note_err(self, text):
        """记一条异常摘要：只收「异常 / 失败 / 超时」这类有信息量的行。"""
        try:
            s = re.sub(u"\\[Primary:[^\\]]*\\]", u"", str(text or ""))
            s = re.sub(u"^[►>\\s]+", u"", s).strip()
            if not s or not _RE_ERR_TAIL.search(s):
                return
            # 即时推送先于「明细只留 3 条」的上限，异常多时通知也不漏报
            self._push_err(s)
            if len(self.errs) >= self.MAX_ERR:
                return
            t = _flow_short(s, 50)
            if t and t not in self.errs:
                self.errs.append(t)
        except Exception:
            pass

    # ---- 写入与输出
    def add_checkin(self, label, ok, detail=""):
        try:
            s = _flow_short(label or u"签到", 10)
            if ok:
                self.checkins.append(s + u"✓")
            else:
                tail = _flow_short(detail, 20)
                self.checkins.append(s + u"✗" + ((u"（%s）" % tail) if tail else ""))
        except Exception:
            pass

    def finish(self, ok=None):
        self.done_ok = ok
        self.collect()
        self.stop_watch()
        return self

    def summary_lines(self):
        """通知里的执行明细：一条龙逐项 + 调度组 + 执行前签到 + 异常。

        只报「哪一步成了、哪一步没成、停在哪」，不报账号数量——收通知的人
        关心的是跑成什么样，不是签了几个号。
        """
        if not self.collected:
            self.collect()
        out = []
        steps = self.od_steps
        if steps:
            total = self.od_total or len(steps)
            seg = []
            for it in steps[:16]:
                done = bool(it.get("done")) or self.od_done_all
                seg.append(u"%s%s" % (_flow_short(it.get("name"), 10),
                                      u"✓" if done else u"✗"))
            line = u"一条龙：" + " ".join(seg)
            rest = total - min(len(steps), 16)
            if rest > 0:
                line += u" …（另 %d 项无记录）" % rest
            out.append(line)
            miss = [it for it in steps
                    if not (it.get("done") or self.od_done_all)]
            if miss:
                out.append(u"停在：%s" % _flow_short(miss[-1].get("name"), 16))
        elif self.od_done_all:
            out.append(u"一条龙：已完成")
        if self.cg_steps:
            seg = [u"%s%s" % (_flow_short(c.get("name"), 10),
                              u"✓" if c.get("ok") else u"✗")
                   for c in self.cg_steps[:16]]
            line = u"调度组：" + " ".join(seg)
            rest = len(self.cg_steps) - 16
            if rest > 0:
                line += u" …另 %d 个" % rest
            out.append(line)
        if self.checkins:
            out.append(u"签到：" + " ".join(self.checkins))
        if self.errs:
            out.append(u"异常：" + u"；".join(self.errs))
        return out


def _bettergi_start_confirmed(log_dir, date_str, baseline, pid=None,
                              stop_event=None, timeout_sec=20.0,
                              log_func=None, prefix=""):
    """用 BetterGI 日志确认本次启动真的完成（而不是只看进程在不在）。

    日志形态（实测 2026-11）：
        [10:49:35.209] [INF] [Primary:S1:P26524:T...] ...InstanceService
        实例 IPC v2 已启动：Primary，进程 26524，Session 1，根管道 "..."
        [10:49:37.453] [INF] [Primary:S1:P26524:T...] ...HomePageViewModel
        遮罩窗口已启动，游戏大小1920x1080，素材缩放"1.00"，DPI缩放1.25

    判定：baseline 之后的增量里出现 `实例 IPC v2 已启动：…进程 {pid}`（或 header 里的
    `P{pid}`）→ 本次实例初始化完成。期间进程消失 → 启动失败（起不来/秒退）。
    日志目录缺失时退化为"进程存在"判定，不阻塞。

    返回 True=已确认启动。
    """
    log = log_func or (lambda *_: None)
    pre = (prefix or "") + " "
    end = time.time() + max(5.0, float(timeout_sec))
    _ipc_seen = False
    _ipc_seen_t = 0.0
    while time.time() < end:
        if stop_event is not None and stop_event.is_set():
            return False
        grew = _bettergi_log_growth(log_dir, date_str, baseline)
        if grew:
            if "实例 IPC v2 已启动" in grew or "遮罩窗口已启动" in grew:
                if pid and (f"进程 {pid}" in grew or f"P{pid}" in grew):
                    log(f"{pre}BetterGI 启动已确认（日志命中本进程 {pid}）")
                    return True
                if not _ipc_seen:
                    _ipc_seen = True
                    _ipc_seen_t = time.time()
                    log(f"{pre}BetterGI 日志出现启动行，等待本进程 {pid or '-'} 标识...")
                elif not pid:
                    return True
                elif time.time() - _ipc_seen_t >= 8.0:
                    # 启动行已出现但 PID 没比对到（实例复用 / 日志串行化），
                    # 最多等 8 秒就不再纠结局，避免白屏窗口内空耗
                    log(f"{pre}BetterGI 日志已出现启动行（未比对到 PID {pid}），按已启动处理")
                    return True
        if not find_proc("BetterGI.exe"):
            log(f"{pre}BetterGI 进程已消失，判定启动失败")
            return False
        time.sleep(0.5)
    if _ipc_seen:
        # 日志确实有新实例启动行，只是 PID 没比对到（实例复用/日志串行化），按已启动处理
        log(f"{pre}BetterGI 日志已出现启动行（未比对到 PID {pid or '-'}），按已启动处理")
        return True
    log(f"{pre}等待 BetterGI 启动日志超时（{int(timeout_sec)} 秒）")
    return bool(find_proc("BetterGI.exe"))


def _bettergi_started_recently(log_dir, date_str, within_sec=180):
    """日志最近 within_sec 秒内是否出现过实例启动行（header 时间戳毫秒级，可精确解析）。

    用于"第一次彩色兜底"前的判断：已经启动过就别再重启，避免把正在启动的实例杀掉。
    解析不到时间戳时按"已启动"处理（宁可不动，也不重复启动）。
    """
    now = time.time()
    for p in _log_file_paths(log_dir, date_str, include_next_day=True):
        try:
            size = os.path.getsize(p)
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                f.seek(max(0, size - 262144))
                lines = f.read().splitlines()
        except Exception:
            continue
        for i, line in enumerate(lines):
            if "实例 IPC v2 已启动" not in line and "遮罩窗口已启动" not in line:
                continue
            # 时间戳在上一行 header："[HH:MM:SS.mmm] [INF] [...]"
            ts_line = lines[i - 1] if i > 0 else ""
            m = re.match(r"\[(\d{2}):(\d{2}):(\d{2})", (ts_line or "").strip())
            if not m:
                return True
            try:
                hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
                today = time.localtime(now)
                t_line = time.mktime((today.tm_year, today.tm_mon, today.tm_mday,
                                      hh, mm, ss, 0, 0, -1))
            except Exception:
                return True
            if 0 <= (now - t_line) <= within_sec:
                return True
    return False


def _world_entered_recently(log_dir, date_str, within_sec=300):
    """判断日志最近 within_sec 秒内是否已出现"进入主界面"。

    BetterGI 日志行以 `[HH:MM:SS.mmm]` 开头，只认该时间戳，避免把当天早先运行
    留下的"进入主界面"误当成刚进入；解析不到时间戳时按已进入处理。
    """
    now = time.time()
    for p in _log_file_paths(log_dir, date_str, include_next_day=True):
        try:
            size = os.path.getsize(p)
            with open(p, "rb") as f:
                f.seek(max(0, size - 131072))
                tail = f.read().decode("utf-8", "ignore")
        except Exception:
            continue
        for line in reversed(tail.splitlines()):
            if "进入主界面" not in line:
                continue
            m = re.match(r"\[(\d{2}):(\d{2}):(\d{2})", line.strip())
            if not m:
                return True
            try:
                lt = time.localtime(now)
                cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                    int(m.group(1)), int(m.group(2)),
                                    int(m.group(3)), 0, 0, -1))
                if abs(now - cand) <= within_sec:
                    return True
            except Exception:
                return True
    return False


def _uid_similarity(rec, exp):
    """计算两个 UID 字符串的模糊匹配率（0~1，完全相同为 1.0）。

    逐位对齐比较，匹配字符数 / 较长长度；空串视为 0。
    """
    if not rec or not exp:
        return 0.0
    if rec == exp:
        return 1.0
    n = max(len(rec), len(exp))
    if n == 0:
        return 0.0
    same = sum(1 for i in range(min(len(rec), len(exp))) if rec[i] == exp[i])
    return same / n


# ---------------------------------------------------------------- UID 截图 OCR（迁移自老版 v5.6）
def _monitor_rect_for_window(user32, hwnd):
    """取窗口归属显示器的屏幕矩形（多屏下不再默认主屏）。

    返回 (left, top, width, height)；取不到时退回主屏。
    """
    import ctypes
    from ctypes import wintypes
    MONITOR_DEFAULTTONEAREST = 2

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD)]

    try:
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.MonitorFromWindow.restype = wintypes.HANDLE
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if hmon:
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcMonitor
                mw, mh = r.right - r.left, r.bottom - r.top
                if mw > 0 and mh > 0:
                    return r.left, r.top, mw, mh
    except Exception:
        pass
    try:
        return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    except Exception:
        return 0, 0, 0, 0


def _restore_window_for_uid(user32, hwnd):
    """最小化或被挪到屏幕外的原神窗口先还原回来，再量窗口尺寸。

    返回 True 表示已做过还原动作（调用方需重新读窗口矩形）。
    无标题栏的弹出窗口视为真独占全屏（全屏游玩），一律不碰。
    """
    import ctypes
    from ctypes import wintypes
    GWL_STYLE = -16
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    SWP_NOZORDER_NOACTIVATE = 0x0014   # SWP_NOZORDER | SWP_NOACTIVATE
    try:
        style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    except Exception:
        style = 0
    iconic = bool(user32.IsIconic(hwnd))
    if not iconic and not (style & (WS_CAPTION | WS_THICKFRAME)):
        return False
    acted = False
    try:
        if iconic:
            user32.ShowWindow(hwnd, 9)   # SW_RESTORE
            time.sleep(0.8)
            acted = True
        rc = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            if rc.left <= -10000 or rc.top <= -10000:   # 兜底方案挪到 (-32000,-32000)，还原不会自动挪回
                cw = max(640, rc.right - rc.left)
                ch = max(360, rc.bottom - rc.top)
                user32.SetWindowPos(hwnd, 0, 80, 80, cw, ch, SWP_NOZORDER_NOACTIVATE)
                time.sleep(0.5)
                acted = True
        return acted
    except Exception:
        return False


def _pick_monitor_for_rect(sct, left, top, right, bottom):
    """挑出与给定矩形重叠面积最大的显示器（多屏下按游戏所在屏截图）。

    无重叠时退回 sct.monitors[0]（全部屏幕合并的虚拟桌面），保证不漏画面。
    """
    try:
        mons = list(sct.monitors[1:]) or [sct.monitors[0]]
    except Exception:
        return sct.monitors[0]
    best, best_area = None, 0
    for mon in mons:
        ml, mt = mon["left"], mon["top"]
        mr, mb = ml + mon["width"], mt + mon["height"]
        w = min(right, mr) - max(left, ml)
        h = min(bottom, mb) - max(top, mt)
        if w > 0 and h > 0 and w * h > best_area:
            best, best_area = mon, w * h
    return best if best is not None else sct.monitors[0]


def _virtual_screen_rect():
    """返回虚拟桌面 (left, top, right, bottom)；取不到返回 None。"""
    try:
        import ctypes
        u = ctypes.windll.user32
        l, t = u.GetSystemMetrics(76), u.GetSystemMetrics(77)   # SM_XVIRTUALSCREEN/Y
        w, h = u.GetSystemMetrics(78), u.GetSystemMetrics(79)   # SM_CXVIRTUALSCREEN/CY
        if w > 0 and h > 0:
            return (l, t, l + w, t + h)
    except Exception:
        pass
    return None


def _clip_region(region):
    """把 (left, top, w, h) 裁到虚拟桌面内，返回 (left, top, w, h)；完全越界返回 None。"""
    try:
        l, t, w, h = [int(v) for v in region]
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    vr = _virtual_screen_rect()
    if not vr:
        return (l, t, w, h)
    r, b = l + w, t + h
    nl, nt = max(l, vr[0]), max(t, vr[1])
    nr, nb = min(r, vr[2]), min(b, vr[3])
    if nr - nl <= 0 or nb - nt <= 0:
        return None
    return (nl, nt, nr - nl, nb - nt)


def _grab_region_safe(region, retries=3, delay=0.06):
    """抓取屏幕区域，返回 PIL Image；失败返回 None（不抛异常、不刷日志）。

    游戏刚起来/切独占全屏时，Pillow 底层 BitBlt 会偶发失败并抛 "screen grab failed"，
    属于单帧瞬态，直接在抓屏层吞掉并降级，避免污染上层"截图异常"日志。
    降级链：pyautogui(3 次短重试) → ImageGrab.grab → mss。
    """
    reg = _clip_region(region)
    if reg is None:
        return None
    l, t, w, h = reg

    if HAS_PA:
        for i in range(max(1, retries)):
            try:
                return pyautogui.screenshot(region=(l, t, w, h))
            except Exception:
                if i + 1 < retries:
                    time.sleep(delay)

    try:
        from PIL import ImageGrab
        try:
            return ImageGrab.grab(bbox=(l, t, l + w, t + h), all_screens=True)
        except TypeError:
            # 老版本 Pillow 不支持 all_screens 参数
            return ImageGrab.grab(bbox=(l, t, l + w, t + h))
    except Exception:
        pass

    if HAS_MSS:
        try:
            import mss as _mss
            from PIL import Image as _Img
            with _mss.mss() as sct:
                shot = sct.grab({"left": l, "top": t, "width": w, "height": h})
                return _Img.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        except Exception:
            pass
    return None


def _find_genshin_window_for_uid():
    """查找原神游戏窗口，兼容独占全屏与窗口化（对齐老版 v5.6）。

    返回 (left, top, right, bottom, width, height, title, is_exclusive)；未找到返回 None。
    最小化或被兜底挪到屏幕外的窗口先还原再量尺寸（旧实现会把这时的坐标误判成独占全屏）。
    独占全屏下 GetWindowRect 会落在屏幕外（left <= -1000 或尺寸异常），此时返回游戏所在
    显示器的屏幕矩形并置 is_exclusive=True，交由 _find_game_rect_in_monitor 从黑边里抠出画面。
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    found = {"hwnd": 0, "title": ""}
    _PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        try:
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            t = buf.value or ""
        except Exception:
            return True
        tl = t.lower()
        if (("原神" in t) or ("yuanshen" in tl) or ("genshin impact" in tl)) \
                and ("bettergi" not in tl) and ("更好的原神" not in t):
            found["hwnd"], found["title"] = int(hwnd), t
            return False
        return True

    try:
        user32.EnumWindows(_PROC(_cb), 0)
    except Exception:
        return None
    hwnd = found["hwnd"]
    title = found["title"]
    if not hwnd:
        return None
    try:
        rc = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return None
        left, top, right, bottom = rc.left, rc.top, rc.right, rc.bottom
        ww, wh = right - left, bottom - top
        # 最小化 / 被兜底挪到屏幕外：这是"窗口还没恢复"，不是独占全屏。
        # 旧实现直接按独占全屏返回主屏全尺寸，截出来是空桌面，首轮必然白跑一次。
        if user32.IsIconic(hwnd) or left <= -10000 or top <= -10000:
            if _restore_window_for_uid(user32, hwnd):
                if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    return None
                left, top, right, bottom = rc.left, rc.top, rc.right, rc.bottom
                ww, wh = right - left, bottom - top
        # 独占全屏：窗口被移到屏幕外，或尺寸明显不是正常窗口
        if left <= -1000 or ww < 300 or wh < 200:
            # 多屏：按窗口归属的显示器取屏幕矩形，不再默认主屏
            ml, mt, mw, mh = _monitor_rect_for_window(user32, hwnd)
            if not mw or not mh:
                return None
            return ml, mt, ml + mw, mt + mh, mw, mh, title, True
        # 窗口化：用客户区坐标（排除标题栏和边框）
        cr = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(cr))
        pt_tl = wintypes.POINT(cr.left, cr.top)
        pt_br = wintypes.POINT(cr.right, cr.bottom)
        user32.ClientToScreen(hwnd, ctypes.byref(pt_tl))
        user32.ClientToScreen(hwnd, ctypes.byref(pt_br))
        cw, ch = pt_br.x - pt_tl.x, pt_br.y - pt_tl.y
        if cw < 100 or ch < 100:
            return None
        return pt_tl.x, pt_tl.y, pt_br.x, pt_br.y, cw, ch, title, False
    except Exception:
        return None


def _find_game_rect_in_monitor(full_img, is_exclusive):
    """在全屏截图中定位实际游戏画面区域（处理非原生分辨率独占全屏的左右/上下黑边）。

    返回 (left, top, right, bottom, width, height)。
    """
    if not is_exclusive:
        return 0, 0, full_img.width, full_img.height, full_img.width, full_img.height
    try:
        import numpy as np
        arr = np.array(full_img.convert("L"))
    except Exception:
        return 0, 0, full_img.width, full_img.height, full_img.width, full_img.height
    h, w = arr.shape
    row_means = arr.mean(axis=1)
    col_means = arr.mean(axis=0)
    top = next((y for y in range(h) if row_means[y] > 15), 0)
    bottom = next((y + 1 for y in range(h - 1, -1, -1) if row_means[y] > 15), h)
    left = next((x for x in range(w) if col_means[x] > 15), 0)
    right = next((x + 1 for x in range(w - 1, -1, -1) if col_means[x] > 15), w)
    gw, gh = right - left, bottom - top
    if gw <= 0 or gh <= 0:
        return 0, 0, w, h, w, h
    return left, top, right, bottom, gw, gh


_TESS_PROBE_CACHE = {}


def _tesseract_works(exe):
    """探测 tesseract.exe 能否真实运行。

    便携版打包常缺 MSVC 运行库，直接以 0xC0000135（DLL not found）崩溃，
    此时 os.path.isfile 仍为真，必须跑一次 --version 才能分辨。
    """
    key = str(exe or "")
    if not key:
        return False
    if key in _TESS_PROBE_CACHE:
        return _TESS_PROBE_CACHE[key]
    ok = False
    if os.path.isfile(key):
        try:
            flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW
            p = _subprocess.run([key, "--version"], capture_output=True,
                                timeout=8, creationflags=flags)
            ok = (p.returncode == 0)
        except Exception:
            ok = False
    _TESS_PROBE_CACHE[key] = ok
    return ok


def _init_tesseract(cfg=None):
    """统一解析 tesseract.exe 路径（对齐老版 v5.6 优先级）。

    优先级：便携版（源码目录/上级目录/解释器目录下的 tesseract-ocr）>
    config.json 的 tesseract.path（目录或完整 exe）> 系统安装路径。
    返回 exe 绝对路径，全部未命中返回 ""。
    """
    cfg = cfg if isinstance(cfg, dict) else load_config()
    src = globals().get("_SRC_DIR") or os.path.dirname(os.path.abspath(__file__))
    bases = [str(src), os.path.dirname(str(src)),
             os.path.dirname(os.path.abspath(sys.executable))]
    cands = [os.path.join(b, "tesseract-ocr", "tesseract.exe") for b in bases if b]
    t_path = str((cfg.get("tesseract") or {}).get("path") or "").strip()
    if t_path:
        cands.append(t_path)
        cands.append(os.path.join(t_path, "tesseract.exe"))
    cands += [r"C:\Program Files\Tesseract-OCR\tesseract.exe",
              r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"]
    seen = set()
    for c in cands:
        if not c or c in seen:
            continue
        seen.add(c)
        if not os.path.isfile(c):
            continue
        # 便携版可能缺 DLL 直接崩溃，逐个探测可运行性后再采用
        if not _tesseract_works(c):
            continue
        td = os.path.join(os.path.dirname(c), "tessdata")
        if os.path.isdir(td):
            # TESSDATA_PREFIX 必须指向 tessdata 目录本身；指向父目录会导致
            # tesseract 找不到语言包，退出码 1 且 stdout/stderr 全空。
            os.environ.setdefault("TESSDATA_PREFIX", td)
        return c
    return ""


def _ocr_uid_digits(img_pil, exe):
    """把预处理后的 UID 图片交给 tesseract 识别：PSM 7 单行 + 数字白名单，返回纯数字串。"""
    if img_pil is None or not exe:
        return ""
    tmpdir = os.path.join(_DATA_DIR, "ocr_tmp")
    fp = ""
    try:
        os.makedirs(tmpdir, exist_ok=True)
        fp = os.path.join(tmpdir, "uid_%d_%d.png" % (os.getpid(), int(time.time() * 1000) % 1000000))
        img_pil.save(fp)
        cmd = [exe, fp, "stdout", "-l", "eng", "--psm", "7",
               "-c", "tessedit_char_whitelist=0123456789"]
        td = os.path.join(os.path.dirname(exe), "tessdata")
        if os.path.isdir(td):
            cmd += ["--tessdata-dir", td]
        flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW
        p = _subprocess.run(cmd, capture_output=True, timeout=25, creationflags=flags)
        out = (p.stdout or b"").decode("utf-8", "ignore")
        return "".join(c for c in out if c.isdigit())
    except Exception:
        return ""
    finally:
        if fp and os.path.isfile(fp):
            try:
                os.remove(fp)
            except Exception:
                pass


def ocr_genshin_uid_raw(log_func=None, stop_event=None, max_retries=5, cfg=None):
    """截图原神右下角 UID 区域后 OCR 出数字（老版 v5.6 方案，「Tesseract」识别方式用）。

    流程：按游戏所在显示器截图（多屏正确；独占全屏用 mss；无 mss 退回 pyautogui allScreens）
    → 定位原神窗口 → 独占全屏时从黑边提取实际游戏画面
    → 裁切右下角 UID 区域（宽 72%~100%、高 96.2%~100%）
    → 动态阈值二值化（最亮 5% 像素均值 × 0.8，下限 120）→ 2 倍 LANCZOS 放大
    → tesseract --psm 7 + 数字白名单 → 取 >= 5 位纯数字。

    返回识别到的数字串，失败返回 ""。
    """
    log_func = log_func or (lambda *_: None)
    cfg = cfg if isinstance(cfg, dict) else load_config()
    if stop_event is None:
        stop_event = threading.Event()
    try:
        import numpy as np
        from PIL import Image
    except ImportError as _e:
        log_func("err", f"[UID识别] 缺少图像依赖（numpy/Pillow）：{_e}")
        return ""
    exe = _init_tesseract(cfg)
    if not exe:
        log_func("err", "[UID识别] 未找到 tesseract.exe（便携版 / config.json / 系统安装均未命中）")
        return ""
    sct = None
    if HAS_MSS:
        try:
            sct = _MSS_FACTORY()
        except Exception as _e:
            log_func("warn", f"[UID识别] mss 初始化失败：{_e}（退回 pyautogui 截图，独占全屏不可用）")
            sct = None
    if sct is None and not HAS_PA:
        log_func("err", "[UID识别] mss / pyautogui 均不可用，无法截图识别 UID")
        return ""

    for attempt in range(1, max_retries + 1):
        if stop_event.is_set():
            return ""
        win = _find_genshin_window_for_uid()
        if not win:
            log_func("warn", f"[UID识别] 未找到原神窗口（第 {attempt}/{max_retries} 次）")
            time.sleep(3)
            continue
        gl, gt, gr, gb, gw, gh, title, is_exclusive = win

        # 切前台并等渲染（窗口化截图前必要；独占全屏下无效但无害）
        try:
            import ctypes
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, str(title))
            if hwnd:
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 9)   # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
                time.sleep(1.5)
        except Exception:
            pass

        # 截屏：mss 优先（独占全屏只有 mss 能截到画面）
        try:
            if sct is not None:
                # 多屏：按游戏窗口所在显示器截图。旧实现固定 monitors[1]（主屏），
                # 游戏在副屏时截出来的图里没有游戏画面，永远识别不到。
                mon = _pick_monitor_for_rect(sct, gl, gt, gr, gb)
                frame = sct.grab(mon)
                full_img = Image.frombytes("RGB", frame.size, frame.bgra, "raw", "BGRX")
                mo_left, mo_top = mon["left"], mon["top"]
            else:
                # pyautogui 后备：allScreens 覆盖全部屏幕，偏移取虚拟桌面左上角
                try:
                    full_img = pyautogui.screenshot(allScreens=True).convert("RGB")
                except TypeError:
                    full_img = pyautogui.screenshot().convert("RGB")
                try:
                    import ctypes as _ct
                    _u32 = _ct.windll.user32
                    mo_left = _u32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
                    mo_top = _u32.GetSystemMetrics(77)    # SM_YVIRTUALSCREEN
                except Exception:
                    mo_left = mo_top = 0
        except Exception as e:
            log_func("warn", f"[UID识别] 截屏失败：{e}")
            time.sleep(1)
            continue

        if is_exclusive:
            gx1, gy1, gx2, gy2, gw, gh = _find_game_rect_in_monitor(full_img, True)
        else:
            gx1, gy1 = gl - mo_left, gt - mo_top
            gx2, gy2 = gr - mo_left, gb - mo_top
            gw, gh = gx2 - gx1, gy2 - gy1
        if gw < 100 or gh < 100:
            log_func("warn", f"[UID识别] 游戏画面过小（{gw}x{gh}），第 {attempt}/{max_retries} 次重试")
            time.sleep(3)
            continue

        try:
            game = full_img.crop((gx1, gy1, gx2, gy2))
            # 裁切 UID 区域（右下角）
            uid_x = int(gw * 0.72)
            uid_y = int(gh * 0.962)
            uid_w = int(gw * 0.28)
            uid_h = max(20, int(gh * 0.038))
            uid_img = game.crop((uid_x, uid_y, uid_x + uid_w, uid_y + uid_h))
            # 动态阈值：取最亮 5% 像素均值 × 0.8，下限 120（浅色 UID 文字在亮背景上分离）
            gray = np.array(uid_img.convert("L"), dtype=np.uint8)
            flat = np.sort(gray.ravel())
            top_5pct = flat[int(flat.size * 0.95):]
            if top_5pct.size == 0:
                top_5pct = flat[-1:]
            threshold = max(120.0, float(top_5pct.mean()) * 0.8)
            binary = ((gray > threshold) * 255).astype(np.uint8)
            _resample = getattr(Image, "LANCZOS", Image.BICUBIC)
            scaled = Image.fromarray(binary).resize(
                (max(1, uid_w * 2), max(1, uid_h * 2)), _resample)
        except Exception as e:
            log_func("warn", f"[UID识别] 图像预处理失败：{e}")
            time.sleep(1)
            continue

        digits = _ocr_uid_digits(scaled, exe)
        if digits and len(digits) >= 5:
            log_func("ok", f"[UID识别] 截图 OCR 识别到：{digits}（阈值 {threshold:.0f}）")
            return digits
        log_func("info", f"[UID识别] 第 {attempt}/{max_retries} 次未识别到有效数字"
                         f"（裁切 {uid_w}x{uid_h}，阈值 {threshold:.0f}）")
        time.sleep(1)

    log_func("err", f"[UID识别] 连续 {max_retries} 次截图 OCR 均未识别到 UID")
    return ""


def ocr_genshin_uid_bettergi(group_name, log_func, stop_event=None, max_retries=3,
                             timeout_per=600, cfg=None):
    """通过 BetterGI 调度组识别当前游戏 UID（对齐老版）。

    流程：改 BetterGI config.json 的 uid 识别组为 group_name → 启动 BetterGI
    --startGroups group_name → 监控该组执行结束 → 从日志提取 UID。
    """
    log_func = log_func or (lambda *_: None)
    cfg = cfg if cfg is not None else load_config()
    gi_exe = (cfg.get("bettergi") or {}).get("exe") or ""
    config_path = (cfg.get("bettergi") or {}).get("config") or ""
    date_str = datetime.now().strftime("%Y-%m-%d")
    # 重要（对齐老版 5.6）：识别组**不挂前台守护线程**。
    # 识别uid 组只跑几秒，靠 BetterGI 自己截图；一旦挂上"每 1.2s 抢回原神前台"的
    # 守护，BetterGI 启动阶段（遮罩窗口/截图器初始化）会被反复夺焦，日志停在
    # ScriptControlViewModel 之后一行不出，识别组空转到超时。2026-11-07 现场日志：
    # 14:03:51 启动后 70s 内 BetterGI 零输出，只剩工具侧 47 条"已把原神窗口抢回前台"。
    # 焦点异常改由 monitor_config_group 内「不是原神/截图失败」被动检测兜底（限频 3.5s）。
    for attempt in range(1, max_retries + 1):
        if stop_event is not None and stop_event.is_set():
            return ""
        log_func("info", f"[UID识别] 第 {attempt}/{max_retries} 次尝试，调度组「{group_name}」")
        # 前置校验：游戏进程不存在时 BetterGI 组必然空转直到超时，直接给出明确原因
        _gp = (cfg.get("genshin") or {}).get("process_name") or "YuanShen.exe"
        if not (find_proc(_gp) or find_proc("YuanShen.exe") or find_proc("GenshinImpact.exe")):
            log_func("err", "[UID识别] 未检测到原神进程，BetterGI 无法截图识别 UID，终止识别")
            return ""
        cleanup_bettergi(log_func, stop_event)
        log_dir = _bettergi_log_dir(cfg)
        # 记录本次识别起点：只读本次调度组运行后新增的日志，避免读到历史残留 UID 造成误判
        last_size = {}
        for _p in _log_file_paths(log_dir, date_str, include_next_day=True):
            try:
                last_size[_p] = os.path.getsize(_p)
            except Exception:
                last_size[_p] = 0
        # 启动前把游戏窗口恢复到可截图状态（非最小化、尺寸正常、前置）：遮罩窗口
        # 起不来时识别组会静默空转，日志停在"开始连续执行"之后一行不出。
        # 启动链路关闭窗口干预时跳过（改由 BetterGI 自己处理窗口），不再因窗口
        # 尺寸/显隐未就绪直接终止识别。
        if _LAUNCH_TOUCH_GENSHIN_WINDOW:
            _win_ok, _win_info = _ensure_genshin_window_ready(log_func)
            if not _win_ok:
                log_func("err", f"[UID识别] {_win_info}，无法截图识别 UID，终止识别")
                return ""
            log_func("info", f"[UID识别] 游戏窗口就绪：{_win_info}（{_describe_genshin_window()}）")
        else:
            log_func("info", "[UID识别] 不干预游戏窗口，直接由 BetterGI 拉起识别组")
        # bettergi/config 可能是文件也可能是 User 目录，modify_bettergi_config 内部
        # 只认 isfile；按目录口径填写时这里必须先解析成 User/config.json，
        # 否则「按调度组名改配置」这一步被静默跳过（识别组照跑，但目标组没切过去）。
        _cfg_json = config_path if (config_path and os.path.isfile(config_path)) \
            else bettergi_config_path(cfg)
        if _cfg_json:
            modify_bettergi_config(_cfg_json, group_name)
        if not start_bettergi_with_args(gi_exe, ["--startGroups", group_name],
                                        keep_foreground=False, log_func=log_func):
            log_func("err", "[UID识别] BetterGI 启动失败，请检查 BetterGI 程序路径")
            return ""
        # 关键（2026-11-09 现场定性）：识别组启动后**绝不抢任何焦点**。
        # 抢回原神前台会把 BetterGI 主窗口/遮罩窗口压到后台，直接打断它的截图器
        # 与 WebView 初始化，BetterGI 反而起不来、屏幕停在桌面，日志里就是
        # 20:39:52 起「截图失败 / 不是原神，暂停」与工具侧同时刷的「已把原神窗口
        # 抢回前台」两端拉锯，直到 20:40:24 用户手动切回游戏组才加载完成。
        # 所以这里只等 BetterGI 自己起，窗口/焦点一律不碰；焦点异常仅由
        # monitor_config_group(refocus="off") 记日志，不做任何窗口操作。
        _time.sleep(3)
        # 监控组执行结束；未确认执行（超时/未运行）直接判失败，不读残留日志
        # baseline 用启动前采集的 last_size：启动后等待期间写出的 "执行结束" 仍属
        # 增量，避免起点被推到结束标志之后导致漏判超时
        # refocus="onpaused"：平时零干预，只在 BetterGI 日志自己写出「不是原神，暂停 /
        # 截图失败」时才切回游戏兜底（限频 3.5s、上限 10 次），不碰 BetterGI 窗口。
        _mon_ok = monitor_config_group(date_str, group_name, timeout_per, log_func, stop_event,
                                       baseline=last_size, stall_sec=45,
                                       refocus="onpaused")
        if not _mon_ok:
            log_func("warn", f"[UID识别] 调度组「{group_name}」未确认执行结束，视为识别失败")
            return ""
        for p in _log_file_paths(log_dir, date_str, include_next_day=True):
            try:
                pos = last_size.get(p, 0)
                with open(p, "r", encoding="utf-8", errors="ignore") as f:
                    f.seek(max(0, pos))
                    text = f.read()
                uid = ""
                # 对齐老版 5.6：先定位「UID 识别成功」行，再扫描本行及后续 6 行找 9 位数字
                # （识别脚本 main.js 输出为 "UID 识别成功" 换行后跟纯数字，无 "UID:" 前缀）
                lines = text.splitlines()
                for line_no, line in enumerate(lines):
                    if "UID 识别成功" in line or "UID识别成功" in line:
                        for j in range(line_no, min(line_no + 6, len(lines))):
                            # 只取"整行就是纯数字"的 UID 行；跳过日志框架行（含时间戳/线程ID等）
                            m2 = _re.match(r"^\s*(\d{9,10})\s*$", lines[j])
                            if m2:
                                uid = m2.group(1)
                                break
                        if uid:
                            break
                if not uid:
                    # 兜底：兼容 "UID: 123456789" 连续格式
                    m = _re.search(r"(?:UID|uid)\s*[:：]?\s*(\d{9,10})", text)
                    if m:
                        uid = m.group(1)
                if uid:
                    log_func("ok", f"[UID识别] 识别到 UID：{uid}")
                    return uid
            except Exception:
                pass
        _time.sleep(1)
    log_func("warn", "[UID识别] 多次尝试未识别到 UID")
    return ""


def verify_genshin_uid(expected_uid, log_func, stop_event=None, max_retries=3, cfg=None):
    """核验当前游戏 UID 是否与账号期望 UID 一致。

    识别手段按 uid.method 分流：bettergi → BetterGI 识别调度组；其他（tesseract）
    → 截图 OCR（ocr_genshin_uid_raw）。重试口径统一为 3 次：仅「未识别到 UID」才继续
    下一次；一旦识别到 UID，完全匹配或模糊匹配率 >= 90% 判通过，< 90% 立即判失败。
    """
    log_func = log_func or (lambda *_: None)
    cfg = cfg if cfg is not None else load_config()
    uid_cfg = cfg.get("uid") or {}
    if not str(expected_uid or "").strip():
        log_func("warn", "[UID核验] 账号未配置期望 UID，跳过核验")
        return True
    method = str(uid_cfg.get("method") or "tesseract")
    group = str(uid_cfg.get("bettergi_group") or "").strip()
    if method == "bettergi" and not group:
        log_func("warn", "[UID核验] 未配置 BetterGI UID 识别调度组，跳过核验")
        return True
    for attempt in range(1, max_retries + 1):
        if stop_event is not None and stop_event.is_set():
            return False
        log_func("info", f"[UID核验] 第 {attempt}/{max_retries} 次识别 UID（方式：{method}）...")
        if method == "bettergi":
            uid = ocr_genshin_uid_bettergi(group, log_func, stop_event,
                                           max_retries=1, cfg=cfg)
        else:
            uid = ocr_genshin_uid_raw(log_func, stop_event, max_retries=1, cfg=cfg)
        if not uid:
            log_func("warn", "[UID核验] 暂未识别到 UID，重试...")
            _time.sleep(2)
            continue
        if uid == str(expected_uid).strip() or uid in str(expected_uid).strip():
            log_func("ok", f"[UID核验] UID {uid} 与期望一致")
            return True
        # 识别到但未完全匹配：走模糊匹配，匹配率 >= 90% 视为同一账号
        ratio = _uid_similarity(uid, str(expected_uid).strip())
        log_func("warn", f"[UID核验] UID {uid} 与期望 {expected_uid} 不完全一致，"
                         f"模糊匹配率 {ratio * 100:.1f}%")
        if ratio >= 0.9:
            log_func("ok", f"[UID核验] 模糊匹配率 {ratio * 100:.1f}% >= 90%，核验通过")
            return True
        # 匹配率低于 90%：直接判定不通过，不再重试浪费时间
        log_func("err", f"[UID核验] 模糊匹配率 {ratio * 100:.1f}% < 90%，核验不通过")
        return False
    log_func("err", f"[UID核验] 连续 {max_retries} 次未识别到 UID，核验不通过")
    return False


def _split_launch_args(raw):
    """把 config 里 bettergi/args 的字符串切成参数列表。

    旧实现直接 args.split() 裸切，配置 `--startGroups "配置1,配置2"` 会被切成
    ['--startGroups', '"配置1,配置2"']——引号留在参数里，BetterGI 受理后匹配不到
    任何调度组（日志无报错、脚本不推进）；带空格的路径同样被拆成两段。
    这里按 Windows 口径用 shlex 切分并剥掉包裹引号，解析失败退回裸切，
    保证最差情况不比旧行为更差。
    """
    s = str(raw or "").strip()
    if not s:
        return []
    try:
        parts = _shlex.split(s, posix=False)
    except Exception:
        parts = s.split()
    out = []
    for p in parts:
        p = str(p)
        if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
            p = p[1:-1]
        if p:
            out.append(p)
    return out


def _bgi_user_launch_args():
    """读 config 里 bettergi/args，返回用户自定义启动参数列表（未配置返回 []）。"""
    try:
        cfg = load_config()
    except Exception:
        return []
    try:
        raw = ((cfg.get("bettergi") or {}).get("args")) or ""
    except Exception:
        return []
    return _split_launch_args(raw)


def _bgi_custom_command():
    """读 config 里 bettergi/command，返回自定义启动命令（未配置返回 ""）。"""
    try:
        cfg = load_config()
    except Exception:
        return ""
    try:
        return str(((cfg.get("bettergi") or {}).get("command")) or "").strip()
    except Exception:
        return ""


def _merge_launch_args(base, extra):
    """把用户自定义参数并到内置参数之后，同名 flag 一律以内置为准。

    内置参数（--startGroups / --startOneDragon 等）决定本次要干什么，绝不能被
    配置里的附加参数顶掉；附加参数只补内置没给的那部分。同名 flag 连同它的
    取值一起跳过，避免 --startGroups 出现两次、BetterGI 只认其中一个。
    """
    out = [str(a) for a in (base or [])]
    used = set(a for a in out if a.startswith("-"))
    ex = list(extra or [])
    i = 0
    while i < len(ex):
        a = str(ex[i])
        if a.startswith("-"):
            if a in used:
                i += 1
                while i < len(ex) and not str(ex[i]).startswith("-"):
                    i += 1
                continue
            used.add(a)
        out.append(a)
        i += 1
    return out


class SchedGroupWorker(BaseWorker):
    """自动化任务执行 Worker：逐账号按启动方式执行（对齐老版 WorkerThread 全链路）。

    tasks: list[dict] —— 每项含
        name       显示名（日志用）
        mihoyo     米游社账号
        uid        期望 UID（可选，verify_uid 时核验）
        mode       启动方式：direct / hutao（胡桃启动）/ tg_cdp（TG CDP 启动）
                   / app（本软件启动：米游社票据直登，不依赖胡桃与 TeyvatGuide）
        groups     [调度组名, ...]（direct 时 --startGroups 一次传入）
        onedragon  一条龙配置名（direct 时优先于 groups；hutao/tg/app 进入游戏后重启一条龙）
        checkin_before_task  任务前胡桃签到（hutao_account 指定账号）
        hutao_account        胡桃账号名 / TG 切号账号名
        app_sign_bind        本软件签到/本软件启动的绑定账号 ltuid（app 模式下是登录目标账号）
        close_game/close_bettergi/close_hutao/close_teyvatguide 各模式收尾清理
        verify_uid 是否核验 UID
    执行流程：
        全局 TG 签到（tg_checkin_before_all）→ 全局清理 → 逐账号：
        hutao   = 胡桃签到/切号 → 启动游戏 → BetterGI 自动登录（main_world_detect_group）
                  → 关闭 BetterGI 重启一条龙 → 日志监控
        tg_cdp  = TeyvatGuide CDP 切号 → 启动游戏 → BetterGI 自动登录 → 重启一条龙
        direct  = 清理 BetterGI → 启动一条龙或调度组 →（游戏进入检测）→ 逐组日志监控
        → verify_uid 核验 → 下一账号；
        全部完成按 settings 收尾清理进程（stop 时按 stop_closes_all_processes）。
    """

    def __init__(self, tasks, cfg=None, parent=None, scheduler_mode=False,
                 timeout_sec=None):
        if _HAS_QT:
            super().__init__(parent)
        else:
            super().__init__()
        self.tasks = [dict(t) for t in (tasks or [])]
        self.cfg = cfg if cfg is not None else load_config()
        # 监控超时（秒）：显式传入优先 -> 设置页 monitor.max_wait_seconds -> 7200
        # 必须存在该属性：_sched_verify_switch_uid 调用 monitor_config_group 时会读取
        if timeout_sec:
            self.timeout_sec = int(timeout_sec)
        else:
            self.timeout_sec = int(
                (self.cfg.get("monitor") or {}).get("max_wait_seconds") or 7200)
        self.scheduler_mode = bool(scheduler_mode)
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()  # 初始允许执行，否则 run() 首个 _wait_allow 卡死

    def stop(self):
        self._stop_event.set()
        self._pause_event.set()

    def pause(self):
        self._pause_event.clear()
        self.emit_task_paused(True)

    def resume(self):
        self._pause_event.set()
        self.emit_task_paused(False)

    def _wait_allow(self):
        # 停止优先：一旦按下停止，即便当前处于暂停态也必须立即返回 False，
        # 否则会出现「停止后仍继续跑下一个账号」的串跑问题。
        if self._stop_event.is_set():
            return False
        if self._pause_event.is_set():
            return True
        while not self._pause_event.wait(0.5):
            if self._stop_event.is_set():
                return False
        return not self._stop_event.is_set()

    def _wait_pausable(self, secs):
        """可暂停/可停止的计时等待（与 OnedragonTaskWorker 同语义）。

        调度组流程里所有"等 N 秒"都走这里：暂停时不推进，停止时立刻返回 False。
        """
        end = time.time() + max(0.0, float(secs))
        while time.time() < end:
            if self._stop_event.is_set():
                return False
            if not self._pause_event.wait(0.2):
                while not self._pause_event.wait(0.2):
                    if self._stop_event.is_set():
                        return False
            time.sleep(0.1)
        return not self._stop_event.is_set()

    def run(self):
        # 防串号：与自动化任务/定时引擎串行——已有任务在执行则排队等待，
        # 前一个任务结束后自动接续；排队期间按停止可取消排队
        self.emit_task_changed("排队中 · 调度器任务")
        if not _acquire_run_lock("调度器任务",
                                 lambda *a: self.emit_log(*a),
                                 lambda ok, msg: self.emit_done(ok, msg),
                                 stop_event=self._stop_event):
            return
        try:
            cfg = self.cfg
            gi_exe = (cfg.get("bettergi") or {}).get("exe") or ""
            gi_config = (cfg.get("bettergi") or {}).get("config") or ""
            genshin_proc = (cfg.get("genshin") or {}).get("process_name") or "YuanShen.exe"
            hutao_cfg = cfg.get("snap_hutao") or {}
            sh_exe = str(hutao_cfg.get("exe") or "")
            sh_app_id = str(hutao_cfg.get("app_id") or "")
            timeout = int((cfg.get("monitor") or {}).get("max_wait_seconds") or 7200)
            uid_cfg = cfg.get("uid") or {}
            uid_group = str(uid_cfg.get("bettergi_group") or "").strip()
            gate_group = str(uid_cfg.get("main_world_detect_group") or "").strip()
            # 游戏进入检测方式只认设置页「游戏进入配置」的 main_world_method（显式配置才生效）。
            # 不再回退 uid/method：否则只在「UID识别方式」选了 BetterGI、从未配置游戏进入
            # 检测的账号也会被推断成 BetterGI gate，每次跑调度组前白等主界面日志
            # （旧版最长 300s，表现为「卡在进入主界面」）
            gate_method = str(uid_cfg.get("main_world_method") or "").strip()
            do_gate = bool(gate_group and gate_method == "bettergi")
            settings = cfg.get("settings") or {}
            if not gi_exe or not os.path.isfile(gi_exe):
                self.emit_log("err", "[任务] 未配置有效的 bettergi.exe，请先在设置页配置")
                self.emit_done(False, "BetterGI 未配置")
                return
            tasks = []
            for t in self.tasks:
                # 只跑调度组的入口（调度器任务页 / 定时调用页）都带 skip_onedragon=True
                # 且不传 onedragon；此处是全链唯一一处置空，兜底防新入口漏传。
                # 定时任务页（自动化链路）不带标记，保留 onedragon 跑一条龙 + 智能便签。
                t = dict(t)
                if t.get("skip_onedragon") or self.scheduler_mode:
                    t["onedragon"] = ""
                # 保留"只配一条龙、无调度组"的账号（定时任务页 scheduler_mode=False 场景），
                # 一条龙必须执行；调度器任务（scheduler_mode=True）其上已清空 onedragon，
                # 不会因此误跑一条龙
                if (t.get("groups") or t.get("onedragon")
                        or str(t.get("mode") or "direct") in ("hutao", "tg_cdp", "app")):
                    tasks.append(t)
            if not tasks:
                self.emit_log("warn", "[任务] 没有可执行的任务，请先为账号配置启动方式或调度组")
                self.emit_done(False, "无任务")
                return
            # 任务前收起所有窗口，防遮挡任务窗口操作
            _minimize_all_windows()
            date_str = datetime.now().strftime("%Y-%m-%d")
            # 全局 TeyvatGuide 签到（所有任务开始前一次；开关取自共享配置
            # settings/config 的 tg_checkin_before_all，两条链路同一口径）
            # 调度器任务（scheduler_mode）只跑调度组，不签到、不跑一条龙：
            # 签到属于自动化任务链路的职责，这里直接跳过，不看共享开关。
            # 跳过是既定语义，不额外打印「已跳过」声明，避免运行日志噪音。
            if not self.scheduler_mode and cfg.get("tg_checkin_before_all"):
                self.emit_log("info", "[任务] === TeyvatGuide 全局签到开始 ===")
                # 签到结果不能裸调用丢弃：失败时日志仍写"全局签到完成"，
                # 事后排查会误判签到已成功，故接住返回值按结果分级输出
                _tg_ck_ok = _run_checkin(lambda msg: self.emit_log("info", msg), self._stop_event)
                if _tg_ck_ok:
                    self.emit_log("info", "[任务] === TeyvatGuide 全局签到完成 ===")
                else:
                    self.emit_log("warn", "[任务] === TeyvatGuide 全局签到未完成（结果未确认，继续执行后续任务）===")
            if not self._wait_allow():
                self.emit_log("warn", "[任务] 已手动停止")
                self.emit_done(True, "已停止")
                return
            if not cleanup_all(lambda msg: self.emit_log("info", msg), self._stop_event):
                self.emit_log("warn", "[任务] 全局清理失败，请手动关闭相关进程后重试")
                self.emit_done(False, "清理失败")
                return
            # 反多开防御：与自动化链路同一步骤（全局清理后等待互斥体释放）
            if not wait_for_mutex_release(5, lambda msg: self.emit_log("info", msg),
                                          self._stop_event):
                self.emit_log("warn", "[任务] 已手动停止")
                self.emit_done(True, "已停止")
                return
            # 全局胡桃自动签到（设置页「胡桃启动即自动签到」）：所有任务开始前只打开
            # 一次胡桃工具箱，由它自己把账号签完，后续账号不再逐个走 UIA 签到。
            # 调度器任务只跑调度组、不做签到（既定语义），故仅在非调度器模式生效。
            if not self.scheduler_mode:
                self._hutao_autosign_cover(lambda m: self.emit_log("info", m), cfg)
            self.emit_log("info", f"[任务] 开始执行 {len(tasks)} 个账号任务")
            self.emit_progress(0, len(tasks), "准备执行")
            self.flow_reports = {}   # 账号名 -> 该账号执行明细（通知用）
            ok_cnt = 0
            fail_cnt = 0
            _done_ok = []     # 已完成账号名（确认成功）
            _done_fail = []   # 未能确认完成的账号名
            _t_run = time.time()
            prev_mode = None   # 上一环节实际执行的启动方式，用于任务间衔接判定
            for i, task in enumerate(tasks, start=1):
                if not self._wait_allow():
                    # 停止出口统一成单行概览（不再分条重复告警）
                    self.emit_log("warn", _fmt_stop_summary(
                        "[任务]", "账号", i, len(tasks), _done_ok, _done_fail,
                        [str(_t.get("name") or _t.get("mihoyo") or f"账号{j}")
                         for j, _t in enumerate(tasks[i - 1:], start=i)],
                        f"已耗时 {_fmt_dur(time.time() - _t_run)}"))
                    break
                name = task.get("name") or task.get("mihoyo") or f"账号{i}"
                self.emit_task_changed(("调度器 · " if self.scheduler_mode else "一条龙 · ") + name)
                mode = str(task.get("mode") or "direct")
                groups = [str(g).strip() for g in (task.get("groups") or []) if str(g).strip()]
                onedragon = str(task.get("onedragon") or "").strip()
                # 通知明细：账号开始前取日志基线，结束时解析出调度组/一条龙逐项结果
                _rep = None
                try:
                    _rep = FlowLogReport(_bettergi_log_dir(self.cfg), date_str,
                                         od_cfg=onedragon, cfg=self.cfg,
                                         groups=([] if self.scheduler_mode else groups),
                                         account=name)
                    # 执行任务期间就盯 BetterGI 日志：跑任务时出异常同样即时推送
                    _rep.start_watch(self._stop_event)
                except Exception:
                    _rep = None
                checkin_before = bool(task.get("checkin_before_task")
                                      or task.get("hutao_checkin"))
                # 调度器任务不做任何签到：账号级「任务前胡桃签到」在此强制关闭，
                # 签到只属于自动化任务链路（用户口径：调度器 = 只执行调度组）
                if self.scheduler_mode:
                    checkin_before = False
                # 账号级「执行前本软件签到」：与胡桃签到同口径，
                # 调度器任务（只跑调度组）一律不签到
                app_checkin = bool(task.get("app_checkin"))
                if self.scheduler_mode:
                    app_checkin = False
                # 绑定账号 ltuid：调度器任务不签到，绑定一并置空；否则透传给
                # 执行层按 ltuid 精确匹配已登录账号。
                # 例外：「本软件启动」的绑定值是登录用的，与签不签到无关，
                # 必须原样传下去，否则界面选了绑定账号也会退化成按名称匹配。
                app_sign_bind = (str(task.get("app_sign_bind") or "")
                                 if (app_checkin or mode == "app") else "")
                hutao_account = str(task.get("hutao_account") or "").strip()
                close_game = bool(task.get("close_game", True))
                close_bettergi = bool(task.get("close_bettergi", True))
                close_hutao = bool(task.get("close_hutao", False))
                close_teyvat = bool(task.get("close_teyvatguide",
                                             task.get("close_teyvat", False)))
                # 最后一个账号按设置页全局收尾开关覆盖（与自动化链路口径一致），
                # 避免两条链路对同一份设置读出不同结果
                if i == len(tasks):
                    close_game = bool(settings.get("close_game_after_all", close_game))
                    close_bettergi = bool(settings.get("close_bettergi_after_all",
                                                       close_bettergi))
                    close_hutao = bool(settings.get("close_hutao_after_all", close_hutao))
                    close_teyvat = bool(settings.get("close_teyvatguide_after_all",
                                                     close_teyvat))
                    self.emit_log("info",
                                  f"[任务] 最后一个任务按全局设置收尾："
                                  f"{'关闭' if close_game else '保留'}游戏，"
                                  f"{'关闭' if close_bettergi else '保留'}BetterGI，"
                                  f"{'关闭' if close_hutao else '保留'}胡桃，"
                                  f"{'关闭' if close_teyvat else '保留'}TeyvatGuide")
                self.emit_log("info", f"[任务] ── 账号「{name}」开始（{mode}）──")
                # 调度器任务不跑一条龙、不签到，[计划] 里也不再罗列这两个恒为空的字段
                _plan = (f"[计划] mode={mode} | before={task.get('before') or '无'} | "
                         f"调度组={groups if groups else '无'}")
                if not self.scheduler_mode:
                    _plan += f" | 一条龙={onedragon or '无'} | 胡桃签到={checkin_before}"
                _plan += (f" | close_game={close_game} close_bettergi={close_bettergi} "
                          f"close_hutao={close_hutao} close_teyvatguide={close_teyvat}")
                self.emit_log("info", _plan)
                self.emit_log("info", f"[状态] 原神进程：{'在' if find_proc(genshin_proc) else '不在'} | "
                                      f"BetterGI: {'在' if find_proc('BetterGI.exe') else '不在'} | "
                                      f"胡桃: {'在' if find_proc('Snap.Hutao.Remastered.exe') else '不在'} | "
                                      f"TeyvatGuide: {'在' if find_proc('TeyvatGuide.exe') else '不在'}")
                self.emit_progress(i - 1, len(tasks), f"正在执行 {name}")
                if not self._wait_allow():
                    break
                # 任务前胡桃签到
                hutao_ready = False       # 签到衔接标记：胡桃已停在主页、目标账号已确认
                hutao_confirmed_info = {}  # 签到链路回传的已确认账号/窗口，供启动直接衔接
                # 任务前本软件签到（账号级「执行前本软件签到」，HTTP 直连）
                # 失败只记 warn，绝不阻断后续一条龙/调度组任务
                if app_checkin:
                    _app_ok, _app_detail = False, ""
                    try:
                        self.emit_log("info", f"[任务] === 本软件签到：{name} ===")
                        _app_ok, _app_detail = _run_app_checkin_signin(
                            name, str(hutao_account or "").strip(),
                            log_func=lambda m: self.emit_log("info", m),
                            stop_event=self._stop_event,
                            bind_ltuid=str(app_sign_bind or ""))
                    except Exception as _app_err:
                        _app_ok, _app_detail = False, f"签到异常：{_app_err}"
                    self.emit_log("info" if _app_ok else "warn",
                                  f"[任务][本软件签到] {name} 签到{'完成' if _app_ok else '未完成'}：{_app_detail}")
                # 胡桃签到与本软件签到互斥：本软件签到已执行时不再重复走胡桃签到
                if checkin_before and not app_checkin:
                    if hutao_account:
                        if self._hutao_autosign_cover(lambda m: self.emit_log("info", m), cfg):
                            # 设置页开启「胡桃启动即自动签到」：该账号已在任务开始前的
                            # 那一次胡桃启动中被签完，这里不再走 UIA 切号/点击签到
                            self.emit_log("info",
                                          f"[任务] 账号「{hutao_account}」已由胡桃启动时的"
                                          "自动签到覆盖，跳过 UIA 签到")
                        else:
                            # 先最小化游戏再签到：direct → direct 衔接时游戏是保留运行且可见的，
                            # 不先让位就会在签到期间一直露在胡桃窗口前面（并可能被 Win+M 收起后
                            # 又被 _minimize_all_windows 的兜底还原弹回来，画面来回抖）
                            if find_proc(genshin_proc):
                                self.emit_log("info", "[任务] 最小化游戏窗口，避免遮挡胡桃签到...")
                                _gm_ok = minimize_genshin_window()
                                self.emit_log(
                                    "info", "[任务] 游戏窗口已最小化" if _gm_ok
                                    else "[任务][警告] 游戏窗口未能让位（未找到可操作窗口或无法最小化），"
                                         "胡桃签到可能被游戏遮挡")
                                time.sleep(1)
                            self.emit_log("info", f"[任务] === 胡桃签到：{hutao_account} ===")
                            # keep_genshin_minimized=True：签到全程保持游戏最小化，恢复动作
                            # 统一放到签到结束（与签到页/自动化链路同口径）
                            _ck_ok = _run_hutao_checkin(lambda msg: self.emit_log("info", msg),
                                                        self._stop_event, [hutao_account],
                                                        result_out=hutao_confirmed_info,
                                                        keep_genshin_minimized=True)
                            # 本任务紧接着就是胡桃启动时，签到后保持窗口原样：最小化只会被
                            # 启动链路立刻恢复激活，属多余来回；其余情况维持原逻辑
                            hutao_ready = bool(_ck_ok) and mode == "hutao"
                            if hutao_ready:
                                self.emit_log("info", "[任务] 胡桃签到完成，保持胡桃窗口不最小化（紧接着启动游戏）")
                            else:
                                # 签到完成后最小化胡桃，再恢复游戏：后续一条龙/调度组依赖可见游戏画面
                                ht_hwnd = minimize_hutao_windows(lambda msg: self.emit_log("info", msg))
                                self.emit_log("info", "[任务] 胡桃签到完成，已最小化胡桃窗口"
                                              if ht_hwnd else "[任务] 胡桃签到完成（未找到胡桃窗口，跳过最小化）")
                                if find_proc(genshin_proc):
                                    self.emit_log("info", "[任务] 恢复原神窗口前台...")
                                    _restore_genshin_window()
                                    time.sleep(0.5)
                    else:
                        self.emit_log("warn", "[任务] 跳过胡桃签到：账号未配置胡桃账号名")
                # 智能便签：执行前按「总开关 + 触发方式 + 活动/手动时间」套配置。
                # 活动进行中 → 应用该分区的预设配置；活动结束/未开始 → 恢复默认预设；
                # 判定只读配置字段，不替用户勾选/取消任何一条龙任务开关。
                note_snap = None
                _nflags = _note_flags_of(name)
                if onedragon and any(_nflags.values()):
                    # 活动日历：只有活动类分区开启时才拉，且只影响「本期有没有该活动」的判断；
                    # 拉取失败传 None，note_apply_plan 回退为只看公告正文（不写锁）。
                    _evs = None
                    if _note_any_activity_on(_nflags):
                        try:
                            _ge = gather_account_events(
                                _note_bind_of(name) or name,
                                log_func=lambda m: self.emit_log("info", m))
                            if _ge.get("ok"):
                                _evs = _ge.get("events") or []
                            else:
                                self.emit_log(
                                    "warn", f"[便签] 账号「{name}」活动日历获取失败"
                                            f"（{_ge.get('error') or '未知原因'}），本次按公告回退判定")
                        except Exception as _e:
                            self.emit_log(
                                "warn", f"[便签] 账号「{name}」拉取活动日历异常（{_e}），本次按公告回退判定")
                    note_snap = apply_smart_note_plan(
                        name, onedragon, cfg, events=_evs,
                        log_func=lambda m: self.emit_log("info", m),
                        flags=_nflags, touch_tasks=True, touch_parts=("realm",))
                    if note_snap:
                        self.emit_log(
                            "info", f"[便签] 账号「{name}」的智能便签配置已按触发条件应用到「{onedragon}」")
                elif onedragon:
                    self.emit_log(
                        "info", f"[便签] 账号「{name}」智能便签开关均未开启，本次不改写一条龙配置")
                if mode == "hutao":
                    ok = self._run_task_hutao(gi_exe, gi_config, genshin_proc, sh_exe,
                                              sh_app_id, timeout, date_str, name,
                                              hutao_account, onedragon, groups,
                                              close_game=close_game,
                                              close_bettergi=close_bettergi,
                                              close_hutao=close_hutao,
                                              hutao_handoff=hutao_ready,
                                              hutao_confirmed=hutao_confirmed_info if hutao_ready else None,
                                              task=task)
                elif mode == "tg_cdp":
                    ok = self._run_task_tgcdp(gi_exe, gi_config, genshin_proc, timeout,
                                              date_str, name, task, onedragon,
                                              close_game=close_game,
                                              close_bettergi=close_bettergi,
                                              close_teyvatguide=close_teyvat)
                elif mode == "app":
                    # 本软件启动：完全不依赖胡桃/TeyvatGuide，走米游社票据直登链路
                    # （清场 → 票据 → 启动 → BetterGI 兜底登录 → 重启跑一条龙）+
                    # 该分支自带无前置进程判断，不参与上面 direct 的衔接复用逻辑
                    ok = self._run_task_app(gi_exe, gi_config, genshin_proc, timeout,
                                            date_str, name, task, onedragon, groups,
                                            close_game=close_game,
                                            close_bettergi=close_bettergi)
                else:
                    # 衔接规则（与 _run_smart_direct 同口径）：只有上一环节也是直接启动，
                    # 才允许沿用游戏中已登录的账号；上一环节是胡桃/TG 启动、或本轮第一个
                    # 账号时，残留游戏里未必是目标账号，先关掉再由 BetterGI 重新登录，
                    # 否则一条龙会附着到残留游戏、用错号跑完整个任务。
                    if prev_mode != "direct" and find_proc(genshin_proc):
                        self.emit_log("info",
                                      f"[衔接] 上一环节为 {prev_mode or '启动前残留'}，"
                                      "先关闭残留原神进程，避免沿用非目标账号的游戏登录态")
                        kill_proc(genshin_proc, graceful=True)
                        time.sleep(3)
                    ok = self._run_task_direct(gi_exe, genshin_proc, date_str, name,
                                               groups, onedragon, uid_group, gate_group,
                                               do_gate, task,
                                               scheduler_mode=self.scheduler_mode,
                                               close_game=close_game,
                                               close_bettergi=close_bettergi)
                if ok:
                    ok_cnt += 1
                    _done_ok.append(name)
                else:
                    # 失败必须显式记账：旧实现只在成功时计数，失败账号既不报错也不进
                    # 汇总，最后统一打"账号执行完成 + 任务完成"，把失败藏进成功里
                    fail_cnt += 1
                    _done_fail.append(name)
                    # 手动停止时不再额外告警：monitor 已用一行概览说明完成/未完成
                    if not self._stop_event.is_set():
                        self.emit_log("warn", f"[任务] 账号「{name}」未确认完成（可能被停止/超时/任务未跑通）")
                if mode == "direct" and task.get("verify_uid") and self._wait_allow():
                    verify_genshin_uid(task.get("uid"),
                                       lambda lv, t: self.emit_log(lv, t),
                                       self._stop_event, cfg=self.cfg)
                # 智能便签：执行结束按快照恢复一条龙配置
                if note_snap:
                    restore_smart_note_config(
                        note_snap, log_func=lambda m: self.emit_log("info", m))
                    self.emit_log("info", f"[便签] 账号「{name}」已按快照恢复一条龙配置")
                # 智能便签：一条龙「后」执行（励行修远便签 5/5）。跑完一条龙进度
                # 才 +1，所以必须排在一条龙结束之后；数值不满足会自动跳过。
                # 仅定时任务页（scheduler_mode=False）生效：定时调度器只跑调度组，
                # 不加载任何智能便签配置，这里整段跳过（空串挡不住账号级默认配置）。
                if not self.scheduler_mode:
                    try:
                        run_note_groups(name, onedragon, "after", gi_exe,
                                        genshin_proc=genshin_proc, cfg=cfg,
                                        log_func=self._emit_log2,
                                        timeout_sec=self.timeout_sec,
                                        stop_event=self._stop_event)
                    except Exception as _e:
                        self.emit_log("warn", f"[便签] 一条龙后调度组执行异常（{_e}），已忽略")
                self.emit_log("ok" if ok else "warn",
                              f"[任务] 账号「{name}」{'执行完成' if ok else '未完成'}")
                self.emit_progress(i, len(tasks),
                                   f"{name} {'完成' if ok else '未完成'} ({i}/{len(tasks)})")
                # 通知明细：解析本账号日志增量，得到调度组/一条龙逐项结果交给 main
                if _rep is not None:
                    try:
                        _rep.finish(ok)
                        self.flow_reports[name] = _rep.summary_lines()
                    except Exception:
                        pass
                # 衔接收尾（关闭时机）：下一账号不能沿用本环节登录态时，本环节一结束
                # 就关游戏，不拖到下一账号开头再兜底 kill（旧实现表现为"下一个账号要
                # 启动了才关"，还多一次 3 秒空等）。仅 direct → direct 可复用已登录游戏。
                _next_mode = (str(tasks[i].get("mode") or "direct")
                              if i < len(tasks) else None)
                if (_next_mode is not None
                        and not (mode == "direct" and _next_mode == "direct")
                        and find_proc(genshin_proc)):
                    self.emit_log("info",
                                  f"[衔接] 本环节（{mode}）已结束，下一环节为 {_next_mode}、"
                                  "需重新启动登录：立即关闭原神进程")
                    kill_proc(genshin_proc, graceful=True)
                    time.sleep(2)
                prev_mode = mode   # 记录本环节启动方式，供下一个账号衔接判定
            # 结束清理
            if self._stop_event.is_set():
                if settings.get("stop_closes_all_processes", True):
                    self.emit_log("info", "[任务] 手动停止：关闭所有进程...")
                    kill_proc(genshin_proc, graceful=False)
                    time.sleep(2)
                    # BetterGI/胡桃/TG 带托盘图标，走优雅关闭让它自己摘图标；原神保持强杀
                    kill_tray_proc("BetterGI.exe")
                    time.sleep(2)
                    for pn in ["Snap.Hutao.Remastered.exe",
                               "Snap.Hutao.Remastered.FullTrust.exe"]:
                        if find_proc(pn):
                            kill_tray_proc(pn)
                        time.sleep(1)
                    if find_proc("TeyvatGuide.exe"):
                        kill_tray_proc("TeyvatGuide.exe")
                else:
                    self.emit_log("info", "[任务] 手动停止：设置要求保留进程")
            else:
                if settings.get("close_game_after_all", True) and find_proc(genshin_proc):
                    self.emit_log("info", "[任务] 关闭原神进程...")
                    kill_proc(genshin_proc, graceful=False)
                    time.sleep(2)
                if settings.get("close_bettergi_after_all", True) and find_proc("BetterGI.exe"):
                    self.emit_log("info", "[任务] 关闭 BetterGI...")
                    kill_tray_proc("BetterGI.exe", close_grace=3)
                    time.sleep(2)
                if settings.get("close_hutao_after_all", True):
                    for pn in ["Snap.Hutao.Remastered.exe",
                               "Snap.Hutao.Remastered.FullTrust.exe"]:
                        if not find_proc(pn):
                            continue
                        self.emit_log("info", f"[任务] 关闭胡桃工具箱 ({pn})...")
                        kill_tray_proc(pn, close_grace=3)
                        time.sleep(1)
                if settings.get("close_teyvatguide_after_all", True) and find_proc("TeyvatGuide.exe"):
                    self.emit_log("info", "[任务] 关闭 TeyvatGuide...")
                    kill_tray_proc("TeyvatGuide.exe", close_grace=3)
            # 收尾进程都已关闭完毕，托盘残留（僵尸图标）交给后台清理。
            # 与「自动化任务」页（OnedragonTaskWorker）同口径：本 Worker 同时服务于
            # 定时任务页 / 调度器任务页 / 定时调度器页，改动前这里只做了优雅关闭，
            # 一旦 BetterGI / 胡桃设置了「关闭窗口即最小化到托盘」，WM_CLOSE 不退出、
            # 随后被强杀就会留下僵尸图标且无人清理。
            # 清理范围固定为 BetterGI / TeyvatGuide 两个托盘程序（胡桃工具箱已不在范围内）；
            # 原神没有托盘图标，传进来只会扩大匹配面，故不传 exe。
            # 手动停止与正常收尾都不重启资源管理器（静默层已能摘掉僵尸按钮）。
            try:
                async_clean_tray_residue(self.emit_log, restart_explorer=False)
            except Exception:
                pass
            self.emit_progress(len(tasks), len(tasks),
                               "全部完成" if not fail_cnt else f"结束·成功 {ok_cnt}/未完成 {fail_cnt}")
            if fail_cnt:
                self.emit_done(False, f"任务结束：成功 {ok_cnt}/{len(tasks)}，未完成 {fail_cnt} 个")
            else:
                self.emit_done(True, f"任务完成：成功 {ok_cnt}/{len(tasks)}")
        except Exception as e:
            self.emit_log("err", f"[任务] 任务异常：{e}")
            try:
                import traceback as _tb
                self.emit_log("err", "[任务] 异常堆栈：" +
                              _tb.format_exc().replace("\n", " | ")[-2000:])
            except Exception:
                pass
            # 异常兜底：任务抛异常时正常收尾段根本没走到，此处补一次托盘清理，
            # 否则异常退出后残留的僵尸图标无人处理。
            # 只有走到异常兜底才考虑重启资源管理器，且模块内还有 30 分钟间隔闸门。
            try:
                _st_ex = (getattr(self, "cfg", None) or {}).get("settings") or {}
                async_clean_tray_residue(
                    self.emit_log,
                    restart_explorer=bool(_st_ex.get("restart_explorer_after_clean", False)))
            except Exception:
                pass
            self.emit_done(False, str(e))
        finally:
            _release_run_lock()

    def _finish_after_login(self, gi_exe, date_str, timeout, groups, name):
        """调度器任务：切号/登录完成后只执行调度组，不跑一条龙（结束标识按约定）。"""
        if not groups:
            self.emit_log("info", f"[调度器] 账号「{name}」未配置调度组，跳过该账号")
            return True
        for g in groups:
            if not self._wait_allow():
                return False
            self.emit_log("info", f"[调度器] 启动 BetterGI 执行调度组：{g}...")
            _fg_evt = threading.Event()
            _keep_fg = _keep_genshin_foreground_enabled(self.cfg)

            def _sched_grp_start(_g=g, _evt=_fg_evt, _keep=_keep_fg):
                # 单实例：上一组执行完 BetterGI 仍驻留，带参启动会被互斥量拦截、参数不转发，
                # 组不执行却干等到超时。故每组启动前先清理。
                if find_proc("BetterGI.exe"):
                    kill_proc("BetterGI.exe", graceful=True)
                    time.sleep(2)
                return start_bettergi_with_args(
                    gi_exe, ["--startGroups", _g],
                    keep_foreground=_keep,
                    foreground_until=(_evt if _keep else None),
                    log_func=lambda lv, t: self.emit_log(lv, t))

            def _sched_grp_monitor(_base, _g=g, _evt=_fg_evt):
                # 组执行期守住原神前台焦点（否则刷「不是原神，暂停」卡死）
                try:
                    return monitor_config_group(date_str, _g, timeout,
                                                lambda lv, t: self.emit_log(lv, t),
                                                self._stop_event, baseline=_base)
                finally:
                    _evt.set()

            _grp_ok, _gfst = _focus_retry_loop(
                lambda lv, t: self.emit_log(lv, t), self._stop_event, self.cfg,
                f"调度组「{g}」", _sched_grp_start, _sched_grp_monitor, date_str)
            if _gfst.get("retries"):
                self.emit_log("info", f"[调度器] 调度组「{g}」焦点异常已自动重跑 "
                                      f"{_gfst['retries']} 次")
            if not _grp_ok:
                self.emit_log("warn", f"[调度器] 调度组 {g} 未确认完成")
        self.emit_log("ok", f"[调度器] 账号「{name}」调度组执行完成")
        return True

    def _od_side_config(self, task, groups):
        """取一条龙『前/后』调度组配置：pre_groups + before（无/前/后）。

        权威字段是账号级 accounts[].onedragon_sched / accounts[].onedragon_when，
        任务构造时已写进 task["pre_groups"] / task["before"]。老任务数据没有
        pre_groups 时回退切号调度组（历史行为不变），before 缺失按「无」处理。
        """
        t = task if isinstance(task, dict) else {}
        pre = t.get("pre_groups")
        if pre is None:
            pre = groups
        if isinstance(pre, (list, tuple)):
            pre_groups = [str(g) for g in pre if str(g).strip()]
        else:
            _p = str(pre or "").strip()
            # 分隔符混用（/ 、 , ， 空格）一次性拆分：旧写法把三种 split 结果直接相加，
            # 「b/x」会得到 ['b','x','b/x','b/x']，同一组被重复执行
            pre_groups = [x.strip() for x in re.split(r"[/、,，\s]+", _p) if x.strip()]
        before = str(t.get("before") or "无").strip() or "无"
        # 磁盘账号级配置优先：程序启动时读入的任务可能是旧值，改完配置没重开就
        # 沿用旧 before / pre_groups，现象是「配了前/后调度组却不执行」。
        # 所有启动方式（直接启动/本软件/胡桃/TeyvatGuide/调度器）共用本方法。
        try:
            _name = str(t.get("name") or "")
            _cfg = getattr(self, "cfg", None) or load_config()
            for _acc in (_cfg.get("accounts") or []):
                if str(_acc.get("name") or "") != _name:
                    continue
                if "onedragon_when" in _acc:
                    before = str(_acc.get("onedragon_when") or "无").strip() or "无"
                if "onedragon_sched" in _acc:
                    _p2 = _acc.get("onedragon_sched")
                    if isinstance(_p2, (list, tuple)):
                        pre_groups = [str(g).strip() for g in _p2 if str(g).strip()]
                    else:
                        _sp = str(_p2 or "").strip()
                        pre_groups = [x.strip() for x in
                                      re.split(r"[/、,，\s]+", _sp) if x.strip()]
                break
        except Exception:
            pass
        pre_groups = [g for g in pre_groups if g not in ("未配置", "（未配置）")]
        return pre_groups, before

    def _run_od_side_groups(self, gi_exe, date_str, name, task, groups, phase,
                            gate_group="", do_gate=False,
                            close_game=False, close_bettergi=False):
        """一条龙『前/后』调度组统一入口：直接启动 / 胡桃 / 本软件 / TeyvatGuide 共用。

        phase="前"：一条龙启动前执行；phase="后"：一条龙执行完成后执行。
        账号级 before 与本阶段不符、或没配调度组时直接跳过（返回 True，不改变
        一条龙本身的成败）。旧实现只有 direct 链路认这套配置，胡桃/本软件/TG
        链路一条龙跑完直接进收尾，表现为「配了后置调度组却一条龙完就结束」。
        """
        pre_groups, before = self._od_side_config(task, groups)
        if before != phase or not pre_groups:
            return True
        _tag = "前置任务（前）" if phase == "前" else "前置任务（后）"
        _desc = "一条龙之前" if phase == "前" else "一条龙完成后"
        self.emit_log("info", f"[{_tag}] 账号「{name}」{_desc}执行调度组："
                              f"{'、'.join(pre_groups)}")
        ok = self._run_direct_groups(gi_exe, date_str, name, pre_groups,
                                     gate_group, do_gate,
                                     close_game=close_game,
                                     close_bettergi=close_bettergi)
        if not ok:
            self.emit_log("warn", f"[{_tag}] 账号「{name}」调度组未确认完成："
                                  f"{'、'.join(pre_groups)}")
        if phase == "前":
            # 前置调度组跑完，BetterGI 实例仍驻留；紧接着的一条龙带参启动会被
            # Tauri 单实例转交后自己退出（表现为一条龙不执行），这里统一关掉。
            try:
                if find_proc("BetterGI.exe"):
                    self.emit_log("info", "[前置任务（前）] 调度组已完成，关闭 BetterGI 后启动一条龙")
                    kill_tray_proc("BetterGI.exe", close_grace=3)
                    _time.sleep(2)
            except Exception:
                pass
        return ok

    def _run_direct_groups(self, gi_exe, date_str, name, groups, gate_group, do_gate,
                           close_game=False, close_bettergi=False):
        """直接启动调度组：--startGroups 启动并逐个确认完成。

        顺序修正（旧版踩坑）：进入主界面等待（gate）必须在启动 --startGroups
        **之前**完成，且日志已显示游戏在主界面时直接跳过；否则 BetterGI 早已
        在主界面不会再写"进入主界面"，gate 会空等满 300s，而空等期间配置组
        已跑完，随后 monitor_config_group 以"gate 结束时刻"为新起点，必然漏掉
        已写出的"执行结束"，每组再空等 7200s → 任务永远不算完成、全局收尾
        （关游戏/关应用）永不执行。

        close_game/close_bettergi：账号级收尾（对齐胡桃/TG 分支）。全局收尾
        在 run() 的 for 循环之后，单账号挂住就永远走不到，故账号自身跑完即收尾。
        """
        log_dir = _bettergi_log_dir()
        # 启动前采集日志基线：启动耗时与 gate 等待期间写出的结束标志仍属增量
        baseline = _log_snapshot(log_dir, date_str)
        if do_gate and self._wait_allow():
            game_proc = (self.cfg.get("genshin") or {}).get("process_name") or "YuanShen.exe"
            if not find_proc(game_proc):
                # 游戏还没起来时 gate 毫无意义（只会在启动 BetterGI 前空等满 300s），
                # 直接交给 BetterGI 自己拉起并判定主界面
                self.emit_log("info", "[直接] 游戏尚未运行，跳过进入主界面等待（由 BetterGI 自行拉起并判定）")
            elif _world_entered_recently(log_dir, date_str, 300):
                self.emit_log("info", "[直接] 日志显示游戏已在主界面，跳过进入主界面等待")
            else:
                # 超时从 300s 收到 60s：游戏此时已在运行，60s 内进不去主界面就不该
                # 继续空等（空等会把配置组的完成标志吃掉）；超时不算失败，照常启动。
                self.emit_log("info", f"[直接] 等待进入主界面（调度组：{gate_group}，最长 60 秒）...")
                if not monitor_main_world_entered(date_str, 60,
                                                  lambda lv, t: self.emit_log(lv, t),
                                                  self._stop_event, log_dir=log_dir):
                    self.emit_log("warn", "[直接] 未等到进入主界面日志，仍继续启动调度组"
                                          "（由 BetterGI 自行判定）")
        # 停止/暂停判定：手动停止后绝不能再拉起 BetterGI 执行调度组
        if not self._wait_allow():
            self.emit_log("info", "[直接] 已收到停止请求，不再启动调度组")
            return False
        self.emit_log("info", f"[直接] 启动调度组：{'、'.join(groups)}")
        # 窗口守护线程贯穿整组执行期：BetterGI 执行调度组时会持续校验前台窗口，
        # 焦点一旦被它自己抢走就刷「不是原神，暂停」把组卡死；旧实现只守 30 秒，
        # 30 秒后正好开始卡。这里传 Event，等所有组监控完再放行退出。
        fg_evt = threading.Event()
        _keep_fg = _keep_genshin_foreground_enabled(self.cfg)
        try:
            self.emit_task_changed(f"{'调度器' if self.scheduler_mode else '一条龙'} · {name} · {'/'.join(groups)}")
            if not start_bettergi_with_args(gi_exe, ["--startGroups"] + groups,
                                            keep_foreground=_keep_fg,
                                            foreground_until=(fg_evt if _keep_fg else None),
                                            log_func=lambda lv, t: self.emit_log(lv, t)):
                self.emit_log("err", "[直接] BetterGI 启动失败")
                return False
            group_ok = True
            for _gi, g in enumerate(groups):
                if not self._wait_allow():
                    break
                self.emit_log("info", f"[直接] 等待调度组「{g}」执行完成...")
                if not _group_run_ok(date_str, g, 7200,
                                     lambda lv, t: self.emit_log(lv, t),
                                     self._stop_event,
                                     log_dir=log_dir, baseline=baseline):
                    # 启动失败自动重试：以 BetterGI 自身日志为准（没出现「任务启动！」/
                    # 遮罩未起/画面截不到都属于本次启动失败），关闭残留实例后带
                    # --startGroups 重启。只重试一次，且用户已停止/暂停时绝不重试。
                    if (self._stop_event is not None and self._stop_event.is_set()) \
                            or not self._wait_allow():
                        group_ok = False
                        continue
                    self.emit_log("warn", f"[直接] 调度组「{g}」本次启动失败，"
                                          "关闭 BetterGI 后重启重试（第 1 次）")
                    try:
                        kill_proc("BetterGI.exe", graceful=True)
                    except Exception:
                        pass
                    _time.sleep(3)
                    _refocus_before_retry(lambda lv, t: self.emit_log(lv, t))
                    _rb = _log_snapshot(log_dir, date_str)
                    _rp = start_bettergi_with_args(
                        gi_exe, ["--startGroups"] + list(groups[_gi:]),
                        keep_foreground=_keep_fg,
                        foreground_until=(fg_evt if _keep_fg else None),
                        log_func=lambda lv, t: self.emit_log(lv, t))
                    if not _rp:
                        self.emit_log("err", f"[直接] 调度组「{g}」重启 BetterGI 失败，放弃本次执行")
                        group_ok = False
                        continue
                    self.emit_log("info", f"[直接] 已重启 BetterGI（进程号：{_rp}），重新等待调度组「{g}」...")
                    baseline = _rb
                    if not _group_run_ok(date_str, g, 7200,
                                         lambda lv, t: self.emit_log(lv, t),
                                         self._stop_event,
                                         log_dir=log_dir, baseline=baseline):
                        self.emit_log("warn", f"[直接] 调度组「{g}」重试后仍未通过")
                        group_ok = False
                    else:
                        self.emit_log("ok", f"[直接] 调度组「{g}」重启重试成功")
            return group_ok
        finally:
            fg_evt.set()
            # 账号级收尾：本账号调度组跑完即按账号配置关闭游戏/BetterGI，
            # 不依赖 run() 循环之后的全局收尾（后者在任一账号挂住时永不执行）
            if close_bettergi and not self._stop_event.is_set():
                if find_proc("BetterGI.exe"):
                    self.emit_log("info", "[直接] 关闭 BetterGI...")
                    # 账号级收尾也走优雅关闭：强杀会让 BetterGI 留下托盘僵尸图标
                    kill_tray_proc("BetterGI.exe", close_grace=3)
                    time.sleep(2)
            if close_game and not self._stop_event.is_set():
                game_proc = (self.cfg.get("genshin") or {}).get("process_name") or "YuanShen.exe"
                if find_proc(game_proc):
                    self.emit_log("info", "[直接] 关闭原神...")
                    kill_proc(game_proc, graceful=False)
                    time.sleep(2)

    def _sched_verify_switch_uid(self, gi_exe, genshin_proc, date_str, name,
                                 groups, uid_group, task):
        """调度器模式 UID 核对与切号（对齐自动化 _run_smart_direct，但只跑调度组）。

        返回 (ok: bool, groups_done: bool)：
          ok=False        -> 跳过该账号（未识别到 UID / 无切换手段）
          ok=True, groups_done=False -> 账号就绪，由调用方执行调度组
          ok=True, groups_done=True  -> 切号过程已逐组执行调度组，任务完成
        """
        cfg = self.cfg
        uid_cfg = (cfg.get("uid") or {})
        method = str(uid_cfg.get("method") or "tesseract")
        uid_enabled = bool(uid_cfg.get("enabled", False))
        expected_uid = str(task.get("uid") or "").strip()
        # 识别手段分流：两种方式都能核验 —— bettergi 必须有识别调度组；tesseract 走截图 OCR，不需要调度组
        _can_verify = bool(uid_group) if method == "bettergi" else True
        # 调度器链路强制核验：不看设置页「UID 识别」总开关，只要配了期望 UID 就必须核验。
        # 无法核验（没填期望 UID / bettergi 方式没配识别组）直接跳过该账号，绝不盲跑调度组。
        do_verify = bool(expected_uid and _can_verify)
        self.emit_log("info", f"[UID核验] 配置检查（调度器强制核验）：识别开关：{'开' if uid_enabled else '关'}，"
                              f"核验方式：{method}，"
                              f"识别用调度组：{uid_group or '未配置'}，"
                              f"期望 UID：{expected_uid or '未配置'}，是否执行核验：{'是' if do_verify else '否'}")
        if not do_verify:
            self.emit_log("err", "[调度器] 无期望 UID 或识别手段不可用，无法核验账号，"
                                 "跳过该账号（不盲跑调度组）")
            return False, False
        self._wait_pausable(0.5)

        # 游戏未运行 -> 启动 BetterGI 自动登录后再核验；已在运行 -> 跳过自动登录直接核验
        need_login = not find_proc(genshin_proc)
        if need_login:
            self.emit_log("info", "启动 BetterGI 自动登录（暂不执行一条龙）...")
            if find_proc("BetterGI.exe"):
                kill_proc("BetterGI.exe", graceful=True)
                time.sleep(2)
            pid = start_bettergi_with_args(gi_exe, ["start"])
            if not pid:
                self.emit_log("err", "[调度器] BetterGI 启动失败，跳过该账号")
                return False, False
            self.emit_log("info", f"BetterGI 进程号：{pid}")
            time.sleep(5)
            if not wait_proc_appear(genshin_proc, 180,
                                    lambda lv, t: self.emit_log(lv, t),
                                    self._stop_event):
                self.emit_log("err", "[调度器] 等待原神进程超时，跳过该账号")
                kill_proc("BetterGI.exe", graceful=True)
                return False, False
            self.emit_log("info", "原神进程已出现")
            # 账号密码自动登录（同自动化链路）：用账号编辑里的账号密码识别登录界面并填写
            if not self._wait_pausable(3):
                return False, False
            run_account_auto_login(
                (task if (task.get("account") or task.get("gi_account"))
                 else find_account_by_task(task, cfg)),
                cfg, lambda m: self.emit_log("info", m), self._stop_event,
                pause_event=self._pause_event, timeout=180)
            def _on_click_timeout_direct():
                # 白屏转彩色后本应由 BetterGI 自动点击进入游戏；始终没点就重启它自救，
                # 否则画面停在点击提示页，后续 UID 核验必然识别失败，被误判成"账号不符"
                self.emit_log("warn", "[调度器] BetterGI 疑似未自动点击，强制关闭后重启...")
                kill_proc("BetterGI.exe")
                time.sleep(2)
                _pid_rs = start_bettergi_with_args(gi_exe, ["start"])
                if _pid_rs:
                    self.emit_log("info", f"[调度器] BetterGI 已重启 进程号：{_pid_rs}")
                else:
                    self.emit_log("err", "[调度器] BetterGI 重启失败")

            if not wait_genshin_ready(lambda m: self.emit_log("info", m),
                                      self._stop_event,
                                      # direct 链路 BetterGI 已先启动，不能再挂 on_white_detected
                                      # 重复拉起；但首彩点击自救必须补上（胡桃/TG 链路均有）
                                      click_on_first_color=True,
                                      on_click_timeout=_on_click_timeout_direct,
                                      on_stuck_restart=lambda: restart_bettergi_for_login(
                                          gi_exe, lambda m: self.emit_log("info", m), "[调度器] "),
                                      game_proc_name=genshin_proc):
                self.emit_log("warn", "[调度器] 原神可能未完全进入游戏，继续尝试核验")
            if not self._wait_pausable(3):
                return False, False
        else:
            self.emit_log("info", "原神进程已在运行（衔接场景），跳过自动登录，直接核验 UID...")

        # 轮询核验 UID：识别到后一次性判定（完全匹配或模糊匹配率 >= 90% 通过；
        # 匹配率 < 90% 判定账号不符直接切换；仅未识别到 UID 时重试）
        matched = False
        recognized = ""
        ever_recognized = False
        for poll_idx in range(3):
            if self._stop_event.is_set():
                return False, False
            if not self._wait_pausable(8):
                return False, False
            _t0 = time.time()
            self.emit_log("info", f"[UID核验] 第 {poll_idx + 1}/3 次识别当前 UID ...")
            # 同自动化链路：内层只跑 1 轮，重试由外层 3 次轮询控制，避免重复识别
            if method == "bettergi":
                recognized = ocr_genshin_uid_bettergi(uid_group,
                                                      lambda lv, t: self.emit_log(lv, t),
                                                      self._stop_event,
                                                      max_retries=1, timeout_per=120, cfg=cfg)
            else:
                recognized = ocr_genshin_uid_raw(lambda lv, t: self.emit_log(lv, t),
                                                 self._stop_event, max_retries=1, cfg=cfg)
            self.emit_log("info", f"[UID核验] 第 {poll_idx + 1}/3 次识别返回："
                                  f"{recognized if recognized else '未识别到'}（耗时 {time.time() - _t0:.1f} 秒）")
            if not recognized:
                self.emit_log("info", "UID 暂未识别到，继续等待...")
                continue
            ever_recognized = True
            if recognized == expected_uid or recognized in expected_uid:
                matched = True
                self.emit_log("ok", f"[UID核验] UID {recognized} 与期望一致")
                break
            ratio = _uid_similarity(recognized, expected_uid)
            self.emit_log("warn", f"[UID核验] UID {recognized} 与期望 {expected_uid} 不完全一致，"
                                  f"模糊匹配率 {ratio * 100:.1f}%")
            if ratio >= 0.9:
                matched = True
                self.emit_log("ok", f"[UID核验] 模糊匹配率 {ratio * 100:.1f}% >= 90%，判定账号一致")
                break
            # 匹配率低于 90%：判定账号不符，直接切换，不再轮询浪费时间
            self.emit_log("warn", f"[UID核验] 模糊匹配率 {ratio * 100:.1f}% < 90%，判定账号不符，直接切换")
            break

        if matched:
            self.emit_log("info", "UID 验证通过，执行调度组（不跑一条龙）")
            return True, False

        if not ever_recognized:
            # 从未识别到 UID：识别失败 ≠ 账号不符，不切号，跳过该账号
            self.emit_log("err", "[调度器] 多次尝试均未识别到 UID，无法核验账号，跳过该账号（不执行切换）")
            kill_proc("BetterGI.exe", graceful=True)
            kill_proc(genshin_proc, graceful=True)
            return False, False

        # UID 不匹配 -> 切换账号（对齐自动化 4a：先确保原神运行，再逐组 --startGroups 切换）
        self.emit_log("warn", "[调度器] UID 不匹配，开始切换账号流程...")
        kill_proc("BetterGI.exe", graceful=True)
        time.sleep(3)
        # ★切号组与任务组必须分开（切号组不属于任务）★
        #   switch_groups = 自动化任务页账号配置的「切换账号调度组」，只用于把账号切到目标 UID；
        #   groups        = 本次调度器任务要跑的调度组。
        # 切号结束后一律继续执行 groups，不因切号结束判定任务完成。
        switch_groups = [str(g) for g in (task.get("switch_groups") or [])
                         if str(g).strip()]
        if not switch_groups:
            # 没有切号组就没有切号手段，绝不拿任务组去顶替
            self.emit_log("warn", "[调度器] 账号未配置切换账号调度组，无法切换账号，跳过该账号")
            kill_proc(genshin_proc, graceful=True)
            return False, False
        self.emit_log("info", f"账号切换组：{'、'.join(switch_groups)}"
                              f"（切换到目标账号后再执行任务调度组："
                              f"{'、'.join(groups) if groups else '无'}）")
        if not find_proc(genshin_proc):
            self.emit_log("warn", "[调度器] 原神进程已退出，重新拉起登录...")
            kill_proc("BetterGI.exe", graceful=True)
            time.sleep(2)
            pid_gs = start_bettergi_with_args(gi_exe, ["start"])
            if not pid_gs:
                self.emit_log("err", "[调度器] BetterGI 启动失败，跳过该账号")
                return False, False
            if not wait_proc_appear(genshin_proc, 120,
                                    lambda lv, t: self.emit_log(lv, t),
                                    self._stop_event):
                self.emit_log("err", "[调度器] 原神重启超时，跳过该账号")
                kill_proc("BetterGI.exe", graceful=True)
                return False, False
            time.sleep(3)
            kill_proc("BetterGI.exe", graceful=True)
            time.sleep(2)
        for gi in switch_groups:
            if self._stop_event.is_set():
                return False, False
            if not self._wait_pausable(0.3):
                return False, False
            self.emit_task_changed(f"调度器 · {name} · {gi}")
            self.emit_log("info", f"启动 BetterGI 执行切换组：{gi}...")
            if find_proc("BetterGI.exe"):
                kill_proc("BetterGI.exe", graceful=True)
                time.sleep(2)
            # BetterGI 新实例带参启动后会先等"游戏主界面"判定（WaitForGameReadyTask），
            # 游戏窗口失焦/被遮挡时截图判定不过、切换组空等；先激活窗口再启动
            _restore_genshin_window()
            self.emit_log("info", "[调度器] 已执行强制回前台动作（避免切换组空等主界面判定）")
            time.sleep(0.5)
            # 启动前采集日志基线，防止启动耗时期间组已写出"执行结束"被漏掉
            _switch_baseline = _log_snapshot(_bettergi_log_dir(), date_str)
            # 切换组执行期间同样需要守住原神前台焦点（否则刷「不是原神，暂停」卡死）
            _fg_evt = threading.Event()
            _keep_fg = _keep_genshin_foreground_enabled(self.cfg)
            p = start_bettergi_with_args(gi_exe, ["--startGroups", gi],
                                         keep_foreground=_keep_fg,
                                         foreground_until=(_fg_evt if _keep_fg else None),
                                         log_func=lambda lv, t: self.emit_log(lv, t))
            if not p:
                self.emit_log("err", f"[调度器] 启动切换组失败：{gi}")
                continue
            self.emit_log("info", f"BetterGI 进程号：{p}")
            group_ok = _group_run_ok(date_str, gi, self.timeout_sec,
                                     lambda lv, t: self.emit_log(lv, t),
                                     self._stop_event,
                                     baseline=_switch_baseline)
            # 启动失败自动重试：没见到「任务启动！」/遮罩未起即判本次启动失败，
            # 关闭残留实例后带 --startGroups 重启一次；用户已停止时不重试。
            if not group_ok and not self._stop_event.is_set():
                self.emit_log("warn", f"[调度器] 切换组 {gi} 本次启动失败，"
                                      "关闭 BetterGI 后重启重试（第 1 次）")
                try:
                    kill_proc("BetterGI.exe", graceful=True)
                except Exception:
                    pass
                time.sleep(3)
                _refocus_before_retry(lambda lv, t: self.emit_log(lv, t))
                _switch_baseline = _log_snapshot(_bettergi_log_dir(), date_str)
                _rp2 = start_bettergi_with_args(gi_exe, ["--startGroups", gi],
                                                keep_foreground=_keep_fg,
                                                foreground_until=(_fg_evt if _keep_fg else None),
                                                log_func=lambda lv, t: self.emit_log(lv, t))
                if not _rp2:
                    self.emit_log("err", f"[调度器] 切换组 {gi} 重启 BetterGI 失败")
                else:
                    self.emit_log("info", f"[调度器] 已重启 BetterGI（进程号：{_rp2}），"
                                          f"重新等待切换组 {gi}...")
                    group_ok = _group_run_ok(date_str, gi, self.timeout_sec,
                                             lambda lv, t: self.emit_log(lv, t),
                                             self._stop_event,
                                             baseline=_switch_baseline)
                    if group_ok:
                        self.emit_log("ok", f"[调度器] 切换组 {gi} 重启重试成功")
            _fg_evt.set()   # 切换组已结束，守护线程退出
            kill_proc("BetterGI.exe", graceful=True)
            time.sleep(2)
            if not group_ok:
                self.emit_log("warn", f"[调度器] 切换组 {gi} 未确认完成（可能被停止/超时）")
            else:
                self.emit_log("ok", f"[调度器] 切换组 {gi} 已确认执行完成")
        if self._stop_event.is_set():
            return False, False
        # 切号组只管切号：账号已切换完成，任务尚未开始，必须继续执行任务调度组
        self.emit_log("ok", f"[调度器] 账号已切换完成，继续执行任务调度组："
                            f"{'、'.join(groups) if groups else '无'}")
        return True, False

    def _run_task_direct(self, gi_exe, genshin_proc, date_str, name, groups,
                         onedragon, uid_group, gate_group, do_gate, task,
                         scheduler_mode=False, close_game=False, close_bettergi=False):
        """直接启动：BetterGI 执行一条龙或调度组。

        scheduler_mode=True（调度器任务）：不执行一条龙、不签到；对齐自动化链路
        先核对 UID，不匹配时切换账号，账号就绪后仅执行调度组（--startGroups）。
        close_game/close_bettergi：账号级收尾开关（来自账号配置，旧版只声明未透传）。
        """
        self.emit_log("info", f"[直接] 账号「{name}」直接启动 BetterGI")
        cleanup_bettergi(lambda lv, t: self.emit_log(lv, t), self._stop_event)
        if not self._wait_allow():
            return False
        if scheduler_mode:
            # UID 核对与切号（对齐自动化，但成功后只执行调度组）
            ok, groups_done = self._sched_verify_switch_uid(
                gi_exe, genshin_proc, date_str, name, groups, uid_group, task)
            if not ok:
                return False
            if groups_done:
                # 切号过程已逐组执行调度组，任务完成，不再重复执行
                return True
            if groups:
                return self._run_direct_groups(gi_exe, date_str, name,
                                               groups, gate_group, do_gate,
                                               close_game=close_game,
                                               close_bettergi=close_bettergi)
            self.emit_log("warn", "[直接] 账号未配置调度组，仅启动 BetterGI")
            return start_bettergi(gi_exe)
        # ★一条龙前后调度组（pre_groups）与切号调度组（groups）必须分开★
        #   groups     = 切号调度器：只在 UID 识别不匹配、需要把账号切到目标 UID 时用；
        #   pre_groups = 用户在账号里配的「一条龙前后调度组」，由 before 三态决定时机：
        #                前 = 一条龙之前先跑；后 = 一条龙结束后跑；无/其他 = 不跑。
        # 解析统一走 _od_side_config，避免与胡桃/本软件/TG 链路出现两套口径。
        pre_groups, before = self._od_side_config(task, groups)
        if onedragon:
            # before 三态（仅 direct 一条龙+调度组场景生效）：
            #   无 = 不执行调度组，只跑一条龙；前 = 先调度组后一条龙；后 = 先一条龙后调度组。
            # 只配调度组无一条龙的账号走下方 groups 分支，before 不生效照常执行调度组。
            if before == "前" and pre_groups:
                self.emit_log("info", f"[直接] 前置任务（前）：先执行调度组 {pre_groups}")
                g_ok = self._run_direct_groups(gi_exe, date_str, name,
                                               pre_groups, gate_group, do_gate,
                                               close_game=close_game,
                                               close_bettergi=close_bettergi)
                if not g_ok:
                    self.emit_log("warn", "[直接] 调度组执行未确认完成，继续执行一条龙")
            self.emit_log("info", f"[直接] 开始执行一条龙：{onedragon}")
            # —— 卡死自动重启（1.0.03）：只对「执行期卡死」生效，其它失败语义不变 ——
            # 用户实测：BetterGI 跑一条龙偶发卡住，日志停更且无报错，只能手动重跑。
            # 这里按「关闭 BetterGI → 重新下发同一一条龙」重试，最多 _hang_max 次；
            # 人为停止/暂停、启动失败、参数未生效、真超时都不进入重启分支。
            # 日志静默多久开始观测 / 双轴无活动多久重启 / 最多重启几次，均可配
            _hang_sec = int(self.cfg.get("onedragon_hang_sec", 30) or 0)
            _hang_restart_sec = int(self.cfg.get("onedragon_hang_restart_sec", 180) or 0)
            _hang_story_sec = int(self.cfg.get("onedragon_hang_story_sec", 1800) or 0)
            _hang_max = int(self.cfg.get("onedragon_hang_restart_max", 2) or 0)
            ok = False
            _retry_by_focus = False
            for _try_idx in range(0, max(0, _hang_max) + 1):
                if self._stop_event.is_set():
                    self.emit_log("warn", "[卡死] 已手动停止，不再重启")
                    return False
                if _try_idx:
                    self.emit_log("warn",
                                  f"[{'焦点' if _retry_by_focus else '卡死'}] "
                                  f"第 {_try_idx}/{_hang_max} 次自动重启："
                                  f"关闭 BetterGI 后重新下发一条龙「{onedragon}」")
                    try:
                        cleanup_bettergi(lambda lv, t: self.emit_log(lv, t), self._stop_event)
                    except Exception as _e:
                        self.emit_log("warn", f"[卡死] 关闭 BetterGI 异常：{_e}")
                    for _w in range(30):
                        if self._stop_event.is_set() or not find_proc("BetterGI.exe"):
                            break
                        time.sleep(1)
                    if _retry_by_focus:
                        # 焦点异常重跑前必须把游戏真正摆回前台，否则重跑会以同样方式再失败
                        try:
                            _unminimize_genshin_window()
                            if not _restore_genshin_window():
                                self.emit_log("warn", "[焦点] 重跑前切回游戏前台未成功，"
                                                      "仍继续重跑（可能再次失败）")
                        except Exception as _fe:
                            self.emit_log("warn", f"[焦点] 重跑前切回游戏前台出错：{_fe}")
                    _retry_by_focus = False
                _od_base = _log_snapshot(_bettergi_log_dir(), date_str)
                if not start_bettergi_onedragon(gi_exe, onedragon):
                    self.emit_log("err", "[直接] 一条龙启动失败")
                    if _try_idx < _hang_max and not self._stop_event.is_set():
                        continue
                    return False
                self.emit_log("ok", f"[直接] 「{name}」一条龙启动成功，等待完成...")
                _hang_state = {}
                ok = monitor_bettergi_log(date_str, 7200,
                                          lambda lv, t: self.emit_log(lv, t),
                                          self._stop_event,
                                          keywords=("一条龙和配置组任务结束", "任务结束"),
                                          baseline=_od_base, expect_od_config=onedragon,
                                          hang_sec=_hang_sec,
                                          hang_restart_sec=_hang_restart_sec,
                                          hang_story_sec=_hang_story_sec,
                                          hang_state=_hang_state,
                                          pause_event=self._pause_event)
                # —— 焦点异常：本次任务有跳过，判无效重跑（同样吃 _hang_max 次数上限）——
                # 一条龙整体可能报「已完成」，但中途有任务因拿不到焦点被直接结束，
                # 只看 ok 会漏，所以独立扫本次日志确认。
                _fv = _scan_log_focus(_bettergi_log_dir(), date_str, _od_base)
                _focus_hole = (_fv["focus_lines"] > 0
                               and not _fv["user_cancel"]
                               and not self._stop_event.is_set())
                if _focus_hole:
                    self.emit_log("warn", f"[焦点] 一条龙出现 {_fv['focus_lines']} 行焦点异常"
                                          f"（{_fv['why']}）：有任务是在拿不到焦点时被结束的，"
                                          "实际没执行")
                if _focus_hole and _try_idx < _hang_max:
                    _retry_by_focus = True
                    continue
                if _focus_hole:
                    self.emit_log("err", f"[焦点] 一条龙已重跑 {_hang_max} 次，仍有任务因焦点丢失"
                                         "被跳过，放弃自动重跑（不再循环）")
                    ok = False
                    break
                if ok or self._stop_event.is_set():
                    break
                if not _hang_state.get("hang"):
                    break      # 非卡死（启动失败/参数未生效/超时），沿用原有语义
                if _try_idx >= _hang_max:
                    self.emit_log("err", f"[卡死] 已连续重启 {_hang_max} 次仍未恢复，"
                                         "本次放弃自动重启（不再循环）")
                    break
            self.emit_log("ok" if ok else "err",
                          f"[直接] 一条龙执行结束：{'已完成' if ok else '未确认完成'}（{onedragon}）")
            if before == "后" and pre_groups:
                self.emit_log("info", f"[直接] 前置任务（后）：一条龙完成后执行调度组 {pre_groups}")
                self._run_direct_groups(gi_exe, date_str, name,
                                        pre_groups, gate_group, do_gate,
                                        close_game=close_game,
                                        close_bettergi=close_bettergi)
            return ok
        if groups:
            return self._run_direct_groups(gi_exe, date_str, name,
                                           groups, gate_group, do_gate,
                                           close_game=close_game,
                                           close_bettergi=close_bettergi)
        self.emit_log("warn", "[直接] 账号未配置一条龙或调度组，仅启动 BetterGI")
        return start_bettergi(gi_exe)

    def _run_task_hutao(self, gi_exe, gi_config, genshin_proc, sh_exe, sh_app_id,
                        timeout, date_str, name, hutao_account, onedragon, groups,
                        close_game, close_bettergi, close_hutao, hutao_handoff=False,
                        hutao_confirmed=None, task=None):
        """胡桃启动：胡桃签到/切号 → 启动游戏 → BetterGI 自动登录 → 调度器任务只跑调度组。

        hutao_handoff=True 表示本次是由「同一账号的胡桃签到」直接衔接而来：签到结束时
        胡桃已停在主页、目标账号已确认、窗口也在前台，因此「反复激活找窗口 → 重扫
        15 次 → 等 120 秒加载账号 → 再完整切一遍号」全是重复动作，直接复用现有窗口
        与账号状态即可。其余入口（无签到、调度器等）行为完全不变。

        hutao_confirmed 为签到链路回传的 {"account": ..., "hwnd": ...}：账号与之匹配时
        直接点击「启动游戏」，不再做任何激活/轮询/切号，实现签到→启动零等待衔接。
        """
        cfg = self.cfg
        target_account = hutao_account or name
        skip_hutao_kill = find_proc("Snap.Hutao.Remastered.exe") is not None
        for pn in ["BetterGI.exe", genshin_proc,
                   "Snap.Hutao.Remastered.exe",
                   "Snap.Hutao.Remastered.FullTrust.exe"]:
            if skip_hutao_kill and "Hutao" in pn:
                continue
            if find_proc(pn):
                kill_proc(pn)
                time.sleep(2)
        # 胡桃已在运行：跳过重新启动，直接激活窗口（对齐 _run_task_tgcdp 对 TeyvatGuide 的已运行处理）
        hw = None
        if hutao_handoff:
            # 签到衔接：窗口、页面（主页）、目标账号都是刚刚确认过的，取一次窗口就往下走，
            # 不再「反复激活 → 重扫 → 等 1 秒」，也不再经历最小化后的恢复等待
            hw = find_hutao_window()
            if hw:
                self.emit_log("info", "[胡桃] 签到衔接：复用签到结束时的胡桃窗口，跳过重启/激活等待")
            else:
                self.emit_log("warn", "[胡桃] 签到衔接：胡桃窗口已丢失，回落常规启动流程")
        if not hw and skip_hutao_kill:
            self.emit_log("info", "[胡桃] 胡桃已在运行，跳过重新启动...")
            for _ in range(5):
                if self._stop_event.is_set():
                    return False
                if sh_app_id:
                    activate_hutao_window()
                hw = find_hutao_window()
                if hw:
                    break
                time.sleep(1)
        if not hw:
            self.emit_log("info", "[胡桃] 启动胡桃工具箱...")
            # 环境前提：全部最小化后再启动胡桃，避免弹出→缩回→又打开
            _minimize_all_windows()
            if sh_app_id:
                if not start_msix_app(sh_app_id):
                    self.emit_log("err", "[胡桃] 胡桃启动失败")
                    return False
            else:
                if not start_exe(sh_exe):
                    self.emit_log("err", "[胡桃] 胡桃启动失败")
                    return False
        elif not hutao_handoff:
            self.emit_log("info", "[胡桃] 胡桃窗口已就绪，直接进入账号切换流程")
        if not hutao_handoff:
            # 冷启动才需要重扫窗口；衔接场景窗口已确认可用，跳过这轮重复查找
            hw = None
            for _ in range(15):
                if self._stop_event.is_set():
                    return False
                if sh_app_id:
                    activate_hutao_window()
                hw = find_hutao_window()
                if hw:
                    break
                time.sleep(2)
        if not hw:
            self.emit_log("err", "[胡桃] 胡桃窗口未出现")
            kill_proc("Snap.Hutao.Remastered.exe")
            kill_proc("Snap.Hutao.Remastered.FullTrust.exe")
            return False
        # 先打开胡桃界面，然后高频检查：账号名一出来立刻往下走（不空等）
        _confirmed_name = ""
        if hutao_handoff:
            # 签到链路回传了「已确认的账号」：说明签到前已校验/切换过目标账号并在该账号
            # 上签到完成，此处直接启动游戏，不再激活窗口重扫账号（串号校验已由签到段完成）
            if isinstance(hutao_confirmed, dict):
                _confirmed_name = str(hutao_confirmed.get("account") or "").strip()
            if _confirmed_name and _hutao_name_match(_confirmed_name, target_account):
                self.emit_log("ok", f"[胡桃] 签到衔接：账号「{target_account}」签到链路已确认，"
                                     f"直接启动游戏")
                switched = True
            else:
                # 没拿到回传（签到走了别的分支）才做一次短核验：一致就往下走；
                # 不一致（极端情况，如签到期间被手动切走）再回落完整切号，串号校验不省
                _hw, _ready_ctrl, ready_name = wait_hutao_account_ready(
                    lambda msg: self.emit_log("info", msg), self._stop_event,
                    timeout=5.0, expect_name=target_account)
                if self._stop_event.is_set():
                    return False
                if _hutao_name_match(ready_name, target_account):
                    self.emit_log("ok", f"[胡桃] 签到衔接：账号「{target_account}」已就绪，跳过切号等待")
                    switched = True
                else:
                    self.emit_log("warn", "[胡桃] 签到衔接账号核验不一致"
                                         f"（读到「{ready_name}」），回落完整切号流程")
                    switched = verify_and_switch_hutao_account(
                        target_account, lambda msg: self.emit_log("info", msg), self._stop_event)
        else:
            self.emit_log("info", "[胡桃] 打开胡桃界面并等待加载...")
            _hw, _ready_ctrl, ready_name = wait_hutao_account_ready(
                lambda msg: self.emit_log("info", msg), self._stop_event, timeout=120.0,
                name_whitelist=_hutao_known_account_names([target_account]))
            if self._stop_event.is_set():
                return False
            if _ready_ctrl:
                self.emit_log("info", f"[胡桃] 界面已就绪，当前账号：{ready_name}")
            else:
                self.emit_log("warn", "[胡桃] 等待 120 秒仍未加载出账号名，继续尝试切换")

            switched = verify_and_switch_hutao_account(
                target_account, lambda msg: self.emit_log("info", msg), self._stop_event)
        if not switched:
            # 不跳过但也绝不空等：verify 内部已经做过 2 轮完整切换 + 切换后
            # 校验（读到非目标账号稳定 2 秒即判失败），这里直接中止。
            self.emit_log("err", f"[胡桃] 未能切换到账号「{target_account}」，"
                                 f"为避免串号已中止本次启动（不跳过）")
            kill_proc("Snap.Hutao.Remastered.exe")
            kill_proc("Snap.Hutao.Remastered.FullTrust.exe")
            return False
        if not (hutao_handoff and _confirmed_name and _hutao_name_match(_confirmed_name, target_account)):
            self.emit_log("ok", f"[胡桃] 账号「{target_account}」已确认")
        game_launched = False
        for click_idx in range(2):
            if self._stop_event.is_set():
                kill_proc("Snap.Hutao.Remastered.exe")
                kill_proc("Snap.Hutao.Remastered.FullTrust.exe")
                return False
            ok = click_hutao_start_game(lambda msg: self.emit_log("info", msg),
                                        self._stop_event,
                                        win=hw if hutao_handoff else None)
            if ok:
                time.sleep(3)
                gs = find_proc(genshin_proc)
                if gs:
                    self.emit_log("info", f"[胡桃] 原神 进程号：{gs[0]}")
                    game_launched = True
                    break
            # 用户已停止时不要再进第二轮点击，否则停止后仍会继续操作胡桃界面
            if self._stop_event.is_set():
                self.emit_log("warn", "[胡桃] 用户已停止，中止启动流程")
                return False
            if click_idx == 0:
                self.emit_log("warn", "[胡桃] 游戏未启动，重试点击...")
        if not game_launched:
            self.emit_log("err", "[胡桃] 无法点击胡桃启动按钮，可能是胡桃版本更新后 界面结构变了")
            kill_proc("Snap.Hutao.Remastered.exe")
            kill_proc("Snap.Hutao.Remastered.FullTrust.exe")
            return False
        self.emit_log("info", "[胡桃] 最小化胡桃和 TeyvatGuide 窗口...")
        minimize_hutao_windows(lambda msg: self.emit_log("info", msg))
        minimize_window_by_process("TeyvatGuide.exe")
        # 白屏阶段启动 BetterGI（普通 start 自动登录；不启用调度组，不触发识别 UID）
        def _on_white_start_bettergi_hutao():
            # 开关打开时由胡桃「联动启动 BetterGI」负责拉起，本项目不再重复启动
            start_bettergi_on_white("[胡桃]", gi_exe,
                                    lambda m: self.emit_log("info", m), self._stop_event)

        def _on_click_timeout_hutao():
            self.emit_log("warn", "[胡桃] BetterGI 疑似未自动点击，强制关闭后重启...")
            kill_proc("BetterGI.exe")
            time.sleep(2)
            pid = start_bettergi_with_args(gi_exe, ["start"])
            if pid:
                self.emit_log("info", f"[胡桃] BetterGI 已重启 进程号：{pid}")
            else:
                self.emit_log("err", "[胡桃] BetterGI 重启失败")

        def _on_stuck_restart_hutao():
            self.emit_log("warn", "[胡桃] 画面长期有颜色但一直没出现游戏内界面，重启 BetterGI 自救...")
            restart_bettergi_for_login(gi_exe, lambda m: self.emit_log("info", m), "[胡桃] ")

        if not wait_genshin_ready(
                lambda msg: self.emit_log("info", msg), self._stop_event,
                on_white_detected=_on_white_start_bettergi_hutao,
                click_on_first_color=True,
                on_click_timeout=_on_click_timeout_hutao,
                on_stuck_restart=_on_stuck_restart_hutao,
                game_proc_name=genshin_proc):
            self.emit_log("warn", "[胡桃] 原神可能未进入游戏，继续尝试...")
        if not self._stop_event.is_set():
            time.sleep(3)
        self.emit_log("info", "[胡桃] 游戏已进入（胡桃模式，跳过 UID 验证）")
        if close_hutao:
            # 进入游戏后不再杀胡桃进程：游戏进程出现时（click_hutao_start_game 成功
            # 分支）已经做过一次 minimize_hutao_windows，这里只兜底确认窗口仍是最小化
            # 状态，避免关窗→重开的多余动作，胡桃保持常驻。是否需要真正关闭胡桃，
            # 统一交给全局/账号收尾开关（close_hutao_after_all）决定。
            self.emit_log("info", "[胡桃] 胡桃保持运行，确认窗口已最小化...")
            minimize_hutao_windows(lambda msg: self.emit_log("info", msg))
            time.sleep(1)
        # 对齐 5.6 _run_hutao_smart：切号登录完成后必须重启 BetterGI 执行该账号一条龙；
        # onedragon 为空（skip_onedragon 调度器任务）才退回"只跑调度组"
        self.emit_log("info", "[胡桃] 关闭 BetterGI 后执行后续任务...")
        kill_proc("BetterGI.exe")
        time.sleep(3)
        if onedragon:
            # 一条龙『前』调度组：账号级 before==前 时先跑组，再跑一条龙
            self._run_od_side_groups(gi_exe, date_str, name, task, groups, "前")
            self.emit_log("info", f"[胡桃] 启动 BetterGI 执行一条龙：{onedragon}...")
            _od_started = []

            def _hutao_od_start():
                _p = start_bettergi_onedragon(gi_exe, onedragon)
                if not _p:
                    self.emit_log("err", "[胡桃] BetterGI 一条龙启动失败")
                    return 0
                self.emit_log("info", f"[胡桃] BetterGI 进程号：{_p}")
                _od_started.append(1)
                return _p

            def _hutao_od_monitor(_base):
                return monitor_bettergi_log(
                    date_str, timeout, lambda lv, t: self.emit_log(lv, t),
                    self._stop_event, keywords=("一条龙和配置组任务结束", "任务结束"),
                    baseline=_base, expect_od_config=onedragon)

            ok, _fst = _focus_retry_loop(
                lambda lv, t: self.emit_log(lv, t), self._stop_event, self.cfg,
                f"胡桃一条龙「{onedragon}」", _hutao_od_start, _hutao_od_monitor, date_str)
            if _fst.get("retries"):
                self.emit_log("info", f"[胡桃] 焦点异常已自动重跑 {_fst['retries']} 次")
            if _od_started:
                # 一条龙『后』调度组：必须在 close_game / close_bettergi 收尾之前执行，
                # 否则游戏已被关掉，调度组没环境可跑（旧版就是这里直接进收尾）
                self._run_od_side_groups(gi_exe, date_str, name, task, groups, "后",
                                         close_game=close_game,
                                         close_bettergi=close_bettergi)
            else:
                self.emit_log("warn", "[胡桃] 一条龙未能启动，跳过『后』调度组")
        else:
            ok = self._finish_after_login(gi_exe, date_str, timeout, groups, name)
        if close_bettergi:
            self.emit_log("info", "[胡桃] 关闭 BetterGI...")
            kill_proc("BetterGI.exe")
            time.sleep(2)
        if close_game:
            self.emit_log("info", "[胡桃] 关闭原神...")
            kill_proc(genshin_proc)
            time.sleep(3)
        return ok

    def _run_task_app(self, gi_exe, gi_config, genshin_proc, timeout,
                      date_str, name, task, onedragon, groups,
                      close_game=True, close_bettergi=True):
        """本软件启动：不依赖胡桃 / TeyvatGuide 等任何外部客户端的完整启动链路。

        流程：① 无条件清场 → ② 匹配已登录米游社账号（绑定 ltuid → 游戏 UID →
        米游社名称，全落空即中止）→ ③ 每次现换 login_auth_ticket 并直接拉起原神
        （取不到票据即中止，绝不降级成"看起来登录了"）→ ④ 白屏阶段拉起 BetterGI
        做自动登录兜底 → ⑤ 结束后重启 BetterGI 按账号指定一条龙配置定向执行 →
        ⑥ 监控完成态并按账号级开关收尾。

        与三种既有启动方式完全隔离：动作全部收敛在本方法内，不改动它们的任何分支。
        """
        P = "[本软件] "
        stop = self._stop_event

        def _log(lv, t):
            self.emit_log(lv, P + t)

        # ── ① 无条件清场 ───────────────────────────────────────────────
        # 本链路不认任何残留登录态：先开的游戏里坐的是谁无从判断，
        # 不清场就会把上一个账号的登录态当成"已就绪"，直接串号。
        # 清场会强杀原神；被强杀时米哈游 SDK 来不及把登录态写回注册表，
        # 本地免密登录记录会丢（注册表还会留下 MIHOYOSDK_LOGOUT_RECORD=true）。
        # 所以先备份当前登录态，再给原神留足自己退出的时间，只有它赖着不退才强杀。
        try:
            _glp_bak = sys.modules.get("game_launch_page") or sys.modules.get("src.game_launch_page")
            if _glp_bak is None:
                import game_launch_page as _glp_bak
            # 先做持久保底：清场会让游戏正常退出、SDK 落盘改写注册表，
            # 之后这份登录态就再也读不到了，必须在动它之前存住。
            if _glp_bak.ensure_sdk_saved():
                _log("info", "已保存当前游戏登录态（覆盖/退登前持久保底）")
            elif _glp_bak.backup_sdk():
                _log("info", "已备份当前游戏登录态")
        except Exception:
            pass
        _log("info", "清场：结束残留的原神 / BetterGI 进程...")
        for pn in (genshin_proc, "YuanShen.exe", "GenshinImpact.exe", "BetterGI.exe"):
            try:
                if find_proc(pn):
                    if pn in ("YuanShen.exe", "GenshinImpact.exe"):
                        # 原神走正常退出才能让 SDK 落盘登录态：给 20 秒，超时才强杀
                        kill_proc(pn, graceful=True, close_grace=20, wait_exit=20)
                    else:
                        kill_proc(pn, graceful=True)
            except Exception:
                pass
        for _ in range(30):
            if stop.is_set():
                return False
            if not (find_proc(genshin_proc) or find_proc("BetterGI.exe")):
                break
            time.sleep(1)
        if find_proc(genshin_proc) or find_proc("BetterGI.exe"):
            _log("warn", "清场后仍有进程未退出（可能被安全软件/权限拦住），继续尝试启动")
        else:
            _log("ok", "清场完成，环境干净")

        # ── ② 匹配已登录米游社账号 ─────────────────────────────────────
        # 启动页模块只读配置、不 import 本模块，这里延迟取用避免任何导入环
        _glp = sys.modules.get("game_launch_page") or sys.modules.get("src.game_launch_page")
        if _glp is None:
            try:
                import game_launch_page as _glp
            except Exception as _e:
                _log("err", f"加载启动页模块失败，无法使用本软件启动：{_e}")
                return False
        try:
            accts = _glp.mihoyo_accounts() or []
        except Exception as _e:
            _log("err", f"读取已登录米游社账号失败：{_e}")
            return False
        bind = str(task.get("app_sign_bind") or "").strip()
        want_uid = str(task.get("uid") or "").strip()
        want_name = str(task.get("mihoyo") or task.get("hutao_account") or "").strip()
        acct = None
        if bind:
            for a in accts:
                if str(a.get("ltuid") or "") == bind:
                    acct = a
                    break
            if acct is not None:
                _log("info", f"按绑定账号匹配到米游社账号「{acct.get('name')}」（ltuid={bind}）")
        if acct is None and want_uid:
            for a in accts:
                if str(a.get("game_uid") or "") == want_uid:
                    acct = a
                    break
            if acct is not None:
                _log("info", f"按游戏 UID {want_uid} 匹配到米游社账号「{acct.get('name')}」")
        if acct is None and want_name:
            for a in accts:
                if str(a.get("name") or "") == want_name:
                    acct = a
                    break
            if acct is not None:
                _log("info", f"按米游社名称匹配到已登录账号「{want_name}」")
        if acct is None:
            _avail = "、".join(str(a.get("name") or a.get("ltuid") or "?") for a in accts) or "无"
            _log("err", f"未匹配到已登录的米游社账号（绑定={bind or '未配置'}，"
                        f"UID={want_uid or '未填'}，名称={want_name or '未填'}），"
                        f"为避免串号已中止本次启动。当前已登录账号：{_avail}")
            return False
        if not bool(acct.get("ok")):
            _log("err", f"米游社账号「{acct.get('name')}」登录态不完整（缺 stoken 或 mid），"
                        f"请重新登录后再试")
            try:
                from notify import emit as _emit_login
                _emit_login("login.expired",
                            account=str(acct.get("name") or ""),
                            detail="登录态不完整（缺 stoken 或 mid），需要重新登录")
            except Exception:
                pass
            return False

        # ── ③ 取路径 → 查登录态档案 → 注册表换号（查不到才换票据）─────────
        try:
            exe = _glp._game_exe() or ""
        except Exception:
            exe = ""
        if not exe or not os.path.isfile(exe):
            _log("err", "未找到原神主程序路径，请先在「启动游戏」页或设置里配置原神路径")
            return False
        try:
            lcfg = _glp.load_cfg() or {}
        except Exception:
            lcfg = {}
        try:
            args = _glp.build_args(lcfg) or ""
        except Exception as _e:
            _log("warn", f"拼装启动参数失败（{_e}），本次按无参数启动")
            args = ""

        # 胡桃启动游戏从不换票据：它把每个账号的注册表密文存在 game_accounts 表里，
        # 换号 = 把该密文写回 HKCU\Software\miHoYo\原神，游戏起来就是这个人。
        # 这条路径不触发「退出登录」，所以本地免密登录记录不会被清掉。
        # 拿不到档案才回退到下面的票据路径。清场已在 ① 做掉，此刻游戏没在跑，
        # 写注册表是安全的。
        use_registry = False
        # 启动前的注册表值：清场已做完、游戏已退出，此刻读到的是上一个账号落盘后的
        # 真实状态，用它作为「登录是否成功刷新了注册表」的比对基准。
        try:
            _pre_sdk = _glp.read_sdk()
        except Exception:
            _pre_sdk = b""
        try:
            sdk_blob = _glp.account_blob_for(acct) or b""
        except Exception:
            sdk_blob = b""
        if sdk_blob:
            try:
                # 写回会覆盖当前那份密文，先确保它已经落盘
                _glp.ensure_sdk_saved()
            except Exception:
                pass
            try:
                if _glp.write_sdk(sdk_blob):
                    use_registry = True
                    _log("ok", f"已按账号「{acct.get('name')}」写回登录态，"
                              f"本次走注册表换号，不触发游戏退出登录")
                else:
                    _log("warn", "登录态写回注册表后校验不一致，回退到米游社票据路径")
            except Exception as _e:
                _log("warn", f"写回登录态异常（{_e}），回退到米游社票据路径")
        else:
            _log("info", f"账号「{acct.get('name')}」没有登录态档案，本次走米游社票据")
            # 票据会让游戏先退出登录、把注册表那份密文作废。作废之前再保一次底，
            # 保证上一个账号的登录态不会因为本次换号而彻底消失。
            try:
                _kept = _glp.ensure_sdk_saved()
                if _kept:
                    _log("info", f"上一个账号的登录态已留存：{os.path.basename(_kept)}")
            except Exception:
                pass

        if use_registry:
            # 注册表密文本身就代表「以该账号登录」。再叠 login_auth_ticket 会让游戏
            # 先对现有账号做一次退出登录再走票据，等于把刚写好的登录态当场作废，
            # 并在注册表留下 MIHOYOSDK_LOGOUT_RECORD=true。所以这里绝不换票据。
            if not bool(lcfg.get("args_on", True)):
                _log("warn", "启动参数总开关已关闭，本次按无参数启动")
        else:
            # 票据每次现换、不缓存：缓存会让第二个账号沿用上一个账号的票据（串号）
            _log("info", f"正在为米游社账号「{acct.get('name')}」换取登录票据...")
            try:
                ticket = _glp.auth_ticket(acct.get("cookies") or {}) or ""
            except Exception:
                ticket = ""
            if not ticket:
                _log("err", "换取米游社登录票据失败（stoken 可能已失效），已中止本次启动，不做降级")
                try:
                    from notify import emit as _emit_login
                    _emit_login("login.expired",
                                account=str(acct.get("name") or ""),
                                detail="换取登录票据失败，stoken 可能已失效，需要重新登录")
                except Exception:
                    pass
                return False
            if not bool(lcfg.get("args_on", True)):
                # 与胡桃同一口径：命令行参数总开关关掉就不传票据
                _log("warn", "启动参数总开关已关闭，本次不携带登录票据，"
                             "登录将完全依赖 BetterGI 自身兜底")
            else:
                args = (args + " " if args else "") + "login_auth_ticket=" + ticket
                _log("ok", "登录票据已换取成功，将随启动参数注入")
        _log("info", "启动原神...")
        try:
            rc = int(_glp.launch_game(exe, args))
        except Exception as _e:
            _log("err", f"启动原神异常：{_e}")
            return False
        if rc <= 32:
            _log("err", f"启动失败，系统返回错误码 {rc}"
                        f"（5=拒绝访问，需检查权限或安全软件拦截）")
            return False
        # ── ④ 等游戏进程真正起来（60 秒）──────────────────────────────
        gs = None
        _t0 = time.time()
        while time.time() - _t0 < 60:
            if stop.is_set():
                return False
            gs = find_proc(genshin_proc)
            if gs:
                break
            time.sleep(1)
        if not gs:
            _log("err", "等待 60 秒原神进程仍未出现，已中止本次启动")
            return False
        _log("info", f"原神 进程号：{gs[0]}")

        # ── ⑤ BetterGI 兜底自动登录 + 等游戏进入 ──────────────────────
        # 不看「胡桃启动时跳过本软件打开 BetterGI」这个开关：本链路全程没有胡桃，
        # 谁都不会联动拉起 BetterGI，跟着开关跳过就只会干等到底。
        # 传一份强制关闭该开关的配置副本，公共函数本身的既有语义零改动。
        _launch_cfg = dict(self.cfg or {})
        _launch_cfg["settings"] = dict(_launch_cfg.get("settings") or {})
        _launch_cfg["settings"]["skip_bettergi_launch"] = False

        def _on_white_start_bettergi_app():
            start_bettergi_on_white(P, gi_exe,
                                    lambda m: self.emit_log("info", m), stop,
                                    cfg=_launch_cfg)

        def _on_click_timeout_app():
            _log("warn", "BetterGI 疑似未自动点击，强制关闭后重启...")
            kill_proc("BetterGI.exe")
            time.sleep(2)
            pid = start_bettergi_with_args(gi_exe, ["start"])
            if pid:
                _log("info", f"BetterGI 已重启 进程号：{pid}")
            else:
                _log("err", "BetterGI 重启失败")

        def _on_stuck_restart_app():
            _log("warn", "画面长期有颜色但一直没出现游戏内界面，重启 BetterGI 自救...")
            restart_bettergi_for_login(gi_exe, lambda m: self.emit_log("info", m), P)

        if not wait_genshin_ready(
                lambda msg: self.emit_log("info", msg), stop,
                on_white_detected=_on_white_start_bettergi_app,
                click_on_first_color=True,
                on_click_timeout=_on_click_timeout_app,
                on_stuck_restart=_on_stuck_restart_app,
                game_proc_name=genshin_proc):
            _log("warn", "原神可能未进入游戏，继续尝试...")
        if not stop.is_set():
            time.sleep(3)
        _log("info", "游戏已进入（本软件模式，跳过 UID 验证）")

        # ── ⑤.5 走票据进来的，立刻把登录态存成该账号的档案 ──────────────
        # 票据登录必然先让游戏退出登录，本地那份免密记录当场作废；但登录成功后
        # SDK 会把该账号的登录态写回注册表。此刻读出来就是这份新密文，立刻归档，
        # 下次启动走注册表换号，不再退登、不再丢记录。走注册表进来的不用存——
        # 那份档案本来就是刚从它写回去的。
        if not use_registry:
            try:
                _ok, _msg = _glp.archive_sdk_as_account(acct, prev_blob=_pre_sdk)
                if _ok:
                    _log("ok", f"已把本次登录态存为账号档案「{acct.get('name')}」，"
                               f"下次启动走注册表换号，不会再清掉本地登录记录")
                else:
                    _log("warn", f"登录态存档未完成：{_msg}")
            except Exception as _e:
                _log("warn", f"登录态存档异常：{_e}")

        # ── ⑥ 必须重启 BetterGI 才能定向跑该账号的一条龙 ──────────────
        # 白屏阶段拉起的那次只做自动登录、不带配置名；只有带 onedragon 重启
        # 才能让 BetterGI 按该账号的配置组执行，不重启会跑到默认配置上
        _log("info", "关闭 BetterGI 后执行后续任务...")
        kill_proc("BetterGI.exe")
        time.sleep(3)
        if onedragon:
            # 一条龙『前』调度组：账号级 before==前 时先跑组，再跑一条龙
            self._run_od_side_groups(gi_exe, date_str, name, task, groups, "前",
                                     close_game=False, close_bettergi=False)
            # ── 焦点异常重跑 ─────────────────────────────────────────────
            # 一条龙启动后前台可能落在桌面 / BetterGI 自身：本工具先关掉自动登录用的
            # 那次 BetterGI，再带 --startOneDragon 重启，这一关一开之间没有谁去接焦点，
            # 游戏就被压到后面。此时 BetterGI 每个任务都在「不是原神，暂停」空等，等不
            # 到就直接抛「当前获取焦点的窗口不是原神」把任务判成「任务结束」跳过——
            # 任务一行没跑。这种缺口事后拉回前台补不了，只能重跑。
            # 实测 2026-12-30 不高兴账号：焦点丢失 133 秒，邮件任务被跳过。
            _od_started = []

            def _app_od_start():
                _p = start_bettergi_onedragon(gi_exe, onedragon)
                if not _p:
                    _log("err", "BetterGI 一条龙启动失败")
                    return 0
                _log("info", f"BetterGI 进程号：{_p}")
                _od_started.append(1)
                return _p

            def _app_od_monitor(_base):
                return monitor_bettergi_log(
                    date_str, timeout, lambda lv, t: self.emit_log(lv, t),
                    stop, keywords=("一条龙和配置组任务结束", "任务结束"),
                    baseline=_base, expect_od_config=onedragon)

            _log("info", f"启动 BetterGI 执行一条龙：{onedragon}...")
            ok, _fst = _focus_retry_loop(
                lambda lv, t: self.emit_log(lv, t), stop, self.cfg,
                f"一条龙「{onedragon}」", _app_od_start, _app_od_monitor, date_str)
            if _fst.get("retries"):
                _log("info", f"[焦点] 本次已自动重跑 {_fst['retries']} 次")
            # 一条龙『后』调度组：收尾（关游戏/关 BetterGI）之前执行
            if not _od_started:
                _log("warn", "[焦点] 一条龙未能启动，跳过『后』调度组")
            else:
                self._run_od_side_groups(gi_exe, date_str, name, task, groups, "后",
                                         close_game=close_game,
                                         close_bettergi=close_bettergi)
        else:
            ok = self._finish_after_login(gi_exe, date_str, timeout, groups, name)

        # ── ⑦ 收尾（按账号级开关）──────────────────────────────────────
        if close_bettergi:
            _log("info", "关闭 BetterGI...")
            kill_proc("BetterGI.exe")
            time.sleep(2)
        if close_game:
            _log("info", "关闭原神...")
            kill_proc(genshin_proc)
            time.sleep(3)

        # ── ⑧ 退出后还原（对齐胡桃 LaunchExecutionGameIdentityHandler.AfterAsync）──
        # 走票据进来的：游戏一退出就把启动前那份注册表密文原样写回去，票据登录不留痕。
        # 走注册表换号的绝不能还原——那份密文就是用户这次要的账号。
        # 顺序死守「先归档新登录态、再还原旧的」，反过来新账号会被写没。
        if not use_registry and _pre_sdk:
            try:
                if find_proc(genshin_proc):
                    _log("info", "原神仍在运行，本次不还原注册表登录态"
                                 "（下次任务清场前还会再保一次底）")
                else:
                    _cur = _glp.read_sdk()
                    if _cur and _cur != _pre_sdk:
                        _log("info", "游戏已退出，正在把注册表登录态还原为启动前那份...")
                        try:
                            _kept2 = _glp.ensure_sdk_saved()
                            if _kept2:
                                _log("info", f"当前登录态已留存：{os.path.basename(_kept2)}")
                        except Exception:
                            pass
                        if _glp.write_sdk(_pre_sdk):
                            _log("ok", "注册表登录态已还原为启动前那份")
                        else:
                            _log("warn", "还原启动前登录态失败，当前值已留存到备份目录")
            except Exception as _e:
                _log("warn", f"还原注册表登录态异常：{_e}")
        return ok

    def _run_task_tgcdp(self, gi_exe, gi_config, genshin_proc, timeout,
                        date_str, name, task, onedragon, close_game, close_bettergi,
                        close_teyvatguide):
        """TG CDP 启动：TeyvatGuide 切号 → 启动游戏 → BetterGI 自动登录 → 重启一条龙。"""
        cfg = self.cfg
        try:
            import requests as _requests
            import websocket
        except ImportError:
            self.emit_log("err", "[TeyvatGuide] [!] 缺少 websocket-client 组件，需要先安装")
            return False
        expected_uid = str(task.get("uid") or "").strip()
        miyoushe_name = str(task.get("hutao_account") or name).strip()
        if not expected_uid:
            self.emit_log("err", f"[TeyvatGuide] 账号「{name}」未配置 UID，TeyvatGuide 网页调试启动需要 UID")
            return False
        self.emit_log("info", f"[TeyvatGuide] ── 开始 TeyvatGuide 网页调试启动：{name}（UID：{expected_uid}）──")
        if find_proc("TeyvatGuide.exe"):
            self.emit_log("info", "[TeyvatGuide] TeyvatGuide 已在运行，跳过启动")
            hwnd = find_and_activate_window_by_process("TeyvatGuide.exe")
            if hwnd:
                self.emit_log("info", "[TeyvatGuide] TeyvatGuide 窗口已置顶")
            else:
                self.emit_log("info", "[TeyvatGuide] 未找到 TeyvatGuide 窗口（可能已最小化到托盘）")
        else:
            self.emit_log("info", "[TeyvatGuide] 启动 TeyvatGuide...")
            tg_app_id = get_teyvatguide_app_id()
            try:
                subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{tg_app_id}"],
                            **_no_window_kwargs())
            except Exception as e:
                self.emit_log("err", f"[TeyvatGuide] [!] 启动 TeyvatGuide 失败：{e}")
                return False
        if self._stop_event.is_set():
            return False
        self.emit_log("info", "[TeyvatGuide] 探测调试端口（IPv6 [::1] 与 IPv4 127.0.0.1 双栈，最多 120 秒）...")
        ws_url = None
        for attempt in range(60):
            if self._stop_event.is_set():
                return False
            base, _tgt = find_teyvatguide_cdp_page(
                _requests, self.emit_log if attempt == 0 else None)
            if _tgt is not None:
                ws_url = _tgt.get("webSocketDebuggerUrl")
                self.emit_log("info", f"[TeyvatGuide] 调试端口就绪 (第 {attempt+1} 次尝试)：{base}")
                break
            if attempt == 0:
                self.emit_log("info", "[TeyvatGuide] 暂未发现 TeyvatGuide 页面，继续等待界面加载...")
            time.sleep(2)
        else:
            self.emit_log("err", "[TeyvatGuide] [!] 调试端口超时未就绪（120 秒）")
            self.emit_log("err", "[TeyvatGuide] 请确认已设置环境变量 "
                                 "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9222 "
                                 "--remote-allow-origins=*，并重启 TeyvatGuide")
            return False
        if not ws_url:
            self.emit_log("err", "[TeyvatGuide] [!] 页面未提供调试 WebSocket 地址")
            return False
        self.emit_log("info", "[TeyvatGuide] 等待界面加载...")
        time.sleep(2)
        if self._stop_event.is_set():
            return False
        self.emit_log("info", "[TeyvatGuide] 连接 TeyvatGuide 页面...")
        ws = _ws_connect_with_retry(ws_url, log_func=self.emit_log, tries=3,
                                    timeout=15, tag="[TeyvatGuide]")
        if ws is None:
            return False

        def _cdp_call(method, params=None, timeout_s=20):
            msg_id = int(time.time() * 1000) % 999999
            msg = json.dumps({"id": msg_id, "method": method, "params": params or {}})
            try:
                ws.send(msg)
            except Exception as e:
                self.emit_log("err", f"[TeyvatGuide] [!] 向页面发送指令失败：{e}")
                return None
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                if self._stop_event.is_set():
                    return None
                try:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        break
                    ws.settimeout(remaining)
                    raw = ws.recv()
                    resp = json.loads(raw)
                    if resp.get("id") == msg_id:
                        if "error" in resp:
                            err = resp["error"]
                            self.emit_log("err", f"[TeyvatGuide] [!] 页面返回错误 {method}：{err.get('message', err)}")
                            return None
                        result = resp.get("result", {})
                        return result.get("value") if "value" in result else result
                except Exception:
                    break
            self.emit_log("err", f"[TeyvatGuide] [!] 页面调试指令 {method} 超时（编号 {msg_id}）")
            return None

        def _cdp_eval(expression, timeout_s=20):
            return _cdp_call("Runtime.evaluate", {"expression": expression}, timeout_s=timeout_s)

        try:
            self.emit_log("info", "[TeyvatGuide] 启用页面脚本执行能力...")
            res = _cdp_call("Runtime.enable")
            if res is None:
                self.emit_log("err", "[TeyvatGuide] [!] 启用页面脚本执行能力 失败")
                ws.close()
                return False
            time.sleep(1.5)
            ws.settimeout(0.5)
            for _ in range(10):
                try:
                    ws.recv()
                except Exception:
                    break
            ws.settimeout(20)
            current_same = False
            if miyoushe_name:
                result = _cdp_eval("""
(function() {
    var items = document.querySelectorAll('.v-list-item');
    for (var i = 0; i < items.length; i++) {
        if ((items[i].textContent || '').trim() === '添加账号' && i > 0) {
            return (items[i - 1].textContent || '').trim();
        }
    }
    return '';
})()
""")
                current_name = str(result).strip().strip("'").strip('"') if result else ""
                if current_name:
                    self.emit_log("info", f"[TeyvatGuide] 当前侧边栏账号：{current_name}")
                    if current_name == miyoushe_name:
                        self.emit_log("info", f"[TeyvatGuide] 当前账号已是目标账号「{miyoushe_name}」，跳过切换")
                        current_same = True
                else:
                    self.emit_log("info", "[TeyvatGuide] 未能读取当前账号名，执行切换")
            if not current_same:
                self.emit_log("info", "[TeyvatGuide] 点击「切换账号」...")
                result = _cdp_eval("""
(function() {
    var items = document.querySelectorAll('.v-list-item');
    for (var i = 0; i < items.length; i++) {
        if ((items[i].textContent || '').trim() === '切换账号') {
            items[i].click();
            return 'clicked';
        }
    }
    return 'not_found';
})()
""")
                self.emit_log("info", f"[TeyvatGuide] 切换账号结果：{result}")
                time.sleep(1)
                self.emit_log("info", f"[TeyvatGuide] 搜索 UID: {expected_uid}...")
                # 0.14.3 的账号列表在 Vuetify 弹层里（.v-overlay-container），
                # 每项文本形如「夜雨~星辰195338591(天空岛)」，直接按 UID + 括号匹配。
                uid_js = """
(function() {
    var items = document.querySelectorAll('.v-overlay-container .v-list-item, .v-menu .v-list-item');
    if (!items.length) {
        items = document.querySelectorAll('.v-list-item');
    }
    for (var i = 0; i < items.length; i++) {
        var t = (items[i].textContent || '');
        if (t.indexOf('__UID__') !== -1 && t.indexOf('(') !== -1) {
            items[i].click();
            return 'clicked_' + t.trim().slice(0, 40);
        }
    }
    return 'not_found';
})()
"""
                result = _cdp_eval(uid_js.replace("__UID__", expected_uid))
                self.emit_log("info", f"[TeyvatGuide] 账号选择结果：{result}")
                if result and "not_found" in str(result):
                    self.emit_log("err", f"[TeyvatGuide] [!] 未找到 UID {expected_uid} 对应的账号")
                    ws.close()
                    return False
                time.sleep(1.5)
            # 0.14.3 起启动入口改到左侧导航「游戏安装」页右上角的「启动」按钮，
            # 旧版「账号菜单 → 启动」已被移除。全程 JS 语义点击，不模拟鼠标。
            self.emit_log("info", "[TeyvatGuide] 切换到「游戏安装」页...")
            result = _cdp_eval("""
(function() {
    var items = document.querySelectorAll('.v-list-item');
    for (var i = 0; i < items.length; i++) {
        if ((items[i].textContent || '').trim() === '游戏安装') {
            items[i].click();
            return 'clicked';
        }
    }
    return 'not_found';
})()
""")
            self.emit_log("info", f"[TeyvatGuide] 切页结果：{result}")
            time.sleep(2)
            self.emit_log("info", "[TeyvatGuide] 点击「启动」按钮...")
            result = _cdp_eval("""
(function() {
    var bs = document.querySelectorAll('button');
    for (var i = 0; i < bs.length; i++) {
        if ((bs[i].textContent || '').trim() === '启动') {
            bs[i].click();
            return 'clicked_idx_' + i;
        }
    }
    return 'not_found';
})()
""")
            self.emit_log("info", f"[TeyvatGuide] 启动结果：{result}")
            time.sleep(1)
            ws.close()
            self.emit_log("info", "[TeyvatGuide] 等待原神启动...")
            gs = wait_proc_appear(genshin_proc, 180,
                                  lambda lv, t: self.emit_log(lv, t), self._stop_event)
            if not gs:
                self.emit_log("err", "[TeyvatGuide] [!] 原神未启动")
                return False
            gs_pids = find_proc(genshin_proc)
            self.emit_log("info", f"[TeyvatGuide] 原神 进程号：{gs_pids[0] if gs_pids else 'unknown'}")
            minimize_window_by_process("TeyvatGuide.exe")
            # 白屏阶段启动 BetterGI（普通 start 自动登录；不启用调度组，不触发识别 UID）
            def _on_white_start_bettergi_tg():
                # 开关打开时由胡桃「联动启动 BetterGI」负责拉起，本项目不再重复启动
                start_bettergi_on_white("[TeyvatGuide]", gi_exe,
                                        lambda m: self.emit_log("info", m), self._stop_event)

            def _on_click_timeout_tg():
                self.emit_log("warn", "[TeyvatGuide] BetterGI 疑似未自动点击，强制关闭后重启...")
                kill_proc("BetterGI.exe")
                time.sleep(2)
                pid = start_bettergi_with_args(gi_exe, ["start"])
                if pid:
                    self.emit_log("info", f"[TeyvatGuide] BetterGI 已重启 进程号：{pid}")
                else:
                    self.emit_log("err", "[TeyvatGuide] BetterGI 重启失败")

            def _on_stuck_restart_tg():
                self.emit_log("warn", "[TeyvatGuide] 画面长期有颜色但一直没出现游戏内界面，重启 BetterGI 自救...")
                restart_bettergi_for_login(gi_exe, lambda m: self.emit_log("info", m), "[TeyvatGuide] ")

            if not wait_genshin_ready(
                    lambda msg: self.emit_log("info", msg), self._stop_event,
                    on_white_detected=_on_white_start_bettergi_tg,
                    click_on_first_color=True,
                    on_click_timeout=_on_click_timeout_tg,
                    on_stuck_restart=_on_stuck_restart_tg,
                    game_proc_name=genshin_proc):
                self.emit_log("warn", "[TeyvatGuide] 原神可能未进入游戏，继续尝试...")
            if not self._stop_event.is_set():
                time.sleep(3)
            self.emit_log("info", "[TeyvatGuide] 游戏已进入（TeyvatGuide 网页调试模式，跳过 UID 验证）")
            # 对齐 5.6 胡桃链路：切号登录后重启 BetterGI 执行一条龙（onedragon 非空时）；
            # 只保留一次 kill（旧代码此处连续 kill 两次属冗余）
            kill_proc("BetterGI.exe")
            time.sleep(3)
            if onedragon:
                # 一条龙『前』调度组：账号级 before==前 时先跑组，再跑一条龙
                # 本函数签名不含 groups：账号级「一条龙前后调度组」统一从 task 取，
                # 旧写法直接引用 groups 会 NameError，TG 一配前置组就整个账号任务失败
                self._run_od_side_groups(gi_exe, date_str, name, task,
                                         task.get("groups") or [], "前",
                                         close_game=False, close_bettergi=False)
                self.emit_log("info", f"[TeyvatGuide] 启动 BetterGI 执行一条龙：{onedragon}...")
                _tg_od_started = []

                def _tg_od_start():
                    _p = start_bettergi_onedragon(gi_exe, onedragon)
                    if not _p:
                        self.emit_log("err", "[TeyvatGuide] BetterGI 一条龙启动失败")
                        return 0
                    self.emit_log("info", f"[TeyvatGuide] BetterGI 进程号：{_p}")
                    _tg_od_started.append(1)
                    return _p

                def _tg_od_monitor(_base):
                    return monitor_bettergi_log(
                        date_str, timeout, lambda lv, t: self.emit_log(lv, t),
                        self._stop_event, keywords=("一条龙和配置组任务结束", "任务结束"),
                        baseline=_base, expect_od_config=onedragon)

                ok, _tgf = _focus_retry_loop(
                    lambda lv, t: self.emit_log(lv, t), self._stop_event, self.cfg,
                    f"TeyvatGuide 一条龙「{onedragon}」",
                    _tg_od_start, _tg_od_monitor, date_str)
                if _tgf.get("retries"):
                    self.emit_log("info", f"[TeyvatGuide] 焦点异常已自动重跑 {_tgf['retries']} 次")
                if _tg_od_started:
                    # 一条龙『后』调度组：收尾（关游戏/关 BetterGI）之前执行
                    self._run_od_side_groups(gi_exe, date_str, name, task,
                                             task.get("groups") or [], "后",
                                             close_game=close_game,
                                             close_bettergi=close_bettergi)
                else:
                    self.emit_log("warn", "[TeyvatGuide] 一条龙未能启动，跳过『后』调度组")
            else:
                ok = self._finish_after_login(gi_exe, date_str, timeout,
                                              task.get("groups") or [], name)
            if close_bettergi:
                self.emit_log("info", "[TeyvatGuide] 关闭 BetterGI...")
                kill_proc("BetterGI.exe")
                time.sleep(2)
            if close_game:
                self.emit_log("info", "[TeyvatGuide] 关闭原神...")
                kill_proc(genshin_proc)
                time.sleep(3)
            if close_teyvatguide:
                self.emit_log("info", "[TeyvatGuide] 关闭 TeyvatGuide...")
                kill_proc("TeyvatGuide.exe")
                time.sleep(1)
            return ok
        finally:
            try:
                if "ws" in locals():
                    ws.close()
            except Exception:
                pass

# ================================================================
# 执行引擎区（迁移自老版 old_v12_main.py v5.6）
# 胡桃链路 / TG 签到 / 进程清理 / 窗口控制
# ================================================================
# -*- coding: utf-8 -*-
# 迁移自 old_v12_main.py（老版 v5.6 执行引擎区），供 gmt_backend.py 使用



# ---- TeyvatGuide CDP 接入（0.14.3 起必须双栈探测）----
# 背景：WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS 是全局环境变量，Clash Verge 也是
# Tauri(WebView2) 应用，会读同一份参数抢同一个端口。实测两者按双栈分工：
#   Clash Verge 占 127.0.0.1:9222，TeyvatGuide 落在 [::1]:9222。
# 因此只认 127.0.0.1 会连到 Clash Verge，必须两个地址都探，
# 并且用页面标题(TeyvatGuide)二次确认，避免把别的 Tauri 应用当成 TG。
TG_CDP_BASES = ("http://[::1]:9222", "http://127.0.0.1:9222")

# 本地回环调用一律绕过系统代理（用户常开 7897 之类代理，否则请求被劫走）
TG_CDP_NO_PROXY = {"http": None, "https": None}


def _tg_cdp_get(requests_mod, url, timeout=3):
    """请求 CDP 接口，强制绕过代理。"""
    try:
        return requests_mod.get(url, timeout=timeout, proxies=TG_CDP_NO_PROXY)
    except Exception:
        return None


def find_teyvatguide_cdp_page(requests_mod, log_func=None):
    """探测 TeyvatGuide 的 CDP 页面。

    返回 (base, target) 或 (None, None)。
    判定条件：type=page、url 含 tauri.localhost、title 含 teyvat（排除 Clash Verge 等）。
    """
    for base in TG_CDP_BASES:
        resp = _tg_cdp_get(requests_mod, base + "/json", timeout=3)
        if resp is None or getattr(resp, "status_code", 0) != 200:
            continue
        try:
            targets = resp.json()
        except Exception:
            continue
        for t in targets:
            if t.get("type") != "page":
                continue
            url = str(t.get("url") or "")
            title = str(t.get("title") or "")
            if "tauri.localhost" not in url:
                continue
            if "teyvat" not in title.lower():
                # 同一端口上可能是别的 Tauri 应用（例如 Clash Verge）
                continue
            if log_func:
                log_func("info", f"[TeyvatGuide] CDP 命中：{base}（{title} / {url}）")
            return base, t
    return None, None


def tg_uia_launch_game(log_func, stop_event=None):
    """UIA 兜底启动（CDP 不可用时）。全程语义动作，不模拟鼠标。

    TeyvatGuide 0.14.3 把启动入口移到左侧导航「游戏安装」页右上角的「启动」按钮，
    旧版账号菜单里的「启动」已经不存在。
    实测该按钮 ButtonControl 带 InvokePattern，窗口最小化到任务栏也能触发。
    注意：WebView2 的无障碍树是按需生成的，刚启动时前两次遍历只有外壳，
    因此这里带重试，直到读到导航项为止。
    """
    try:
        import uiautomation as uia
        import pythoncom
        pythoncom.CoInitialize()
    except Exception as e:
        log_func("err", f"[TeyvatGuide] UIA 兜底不可用（缺少 uiautomation / pythoncom）：{e}")
        return False

    hwnd = find_and_activate_window_by_process("TeyvatGuide.exe")
    if not hwnd:
        log_func("err", "[TeyvatGuide] UIA 兜底：未找到 TeyvatGuide 窗口")
        return False
    win = uia.ControlFromHandle(hwnd)

    nav = None
    for _round in range(10):
        if stop_event is not None and stop_event.is_set():
            return False
        try:
            stack = [win]
            while stack:
                c = stack.pop(0)
                try:
                    if c.ControlTypeName == "HyperlinkControl" and "游戏安装" in (c.Name or ""):
                        nav = c
                        break
                    stack.extend(c.GetChildren())
                except Exception:
                    continue
        except Exception:
            pass
        if nav is not None:
            break
        time.sleep(1.5)
    if nav is None:
        log_func("err", "[TeyvatGuide] UIA 兜底：未读到左侧导航「游戏安装」，界面可能未加载完")
        return False

    try:
        pat = nav.GetInvokePattern()
        if pat is None:
            raise RuntimeError("该导航项不支持 Invoke")
        pat.Invoke()
    except Exception as e:
        log_func("err", f"[TeyvatGuide] UIA 兜底：切换到「游戏安装」页失败：{e}")
        return False
    log_func("info", "[TeyvatGuide] UIA 兜底：已切换到「游戏安装」页")
    time.sleep(1.5)

    btn = win.ButtonControl(Name="启动")
    if not btn.Exists(2, 1):
        log_func("err", "[TeyvatGuide] UIA 兜底：未找到「启动」按钮")
        return False
    try:
        pat = btn.GetInvokePattern()
        if pat is None:
            raise RuntimeError("按钮不支持 Invoke")
        pat.Invoke()
    except Exception as e:
        log_func("err", f"[TeyvatGuide] UIA 兜底：触发「启动」失败：{e}")
        return False
    log_func("info", "[TeyvatGuide] UIA 兜底：已通过语义 Invoke 触发「启动」按钮")
    return True


def get_teyvatguide_app_id():
    """读取 TeyvatGuide 的 AppUserModelId，优先取 config 中的配置，否则用内置默认值"""
    cfg = load_config()
    return cfg.get("teyvatguide", {}).get("app_id", "") or TEYVAT_GUIDE_APP_ID_DEFAULT


def cleanup_all(log_func, stop_event=None):
    """全局清理：无条件关闭所有相关进程。
    stop_event: 可选 threading.Event，设置后中断后续清理并返回 False"""
    log_func("全局清理：关闭相关进程...")
    for n in GLOBAL_CLEANUP_TARGETS:
        if stop_event and stop_event.is_set():
            log_func("用户停止，跳过后续清理")
            return False
        # 未运行即无需关闭：找不到进程是正常情况，不刷日志
        if not find_proc(n):
            continue
        log_func(f"  关闭 {n}...")
        kill_proc(n)
    # 等待每个进程退出（每进程最多 2 秒）
    for n in GLOBAL_CLEANUP_TARGETS:
        t0 = time.time()
        while time.time() - t0 < 2:
            if not find_proc(n):
                break
            time.sleep(0.3)
    ok = True
    for n in GLOBAL_CLEANUP_TARGETS:
        if find_proc(n):
            log_func(f"  [!] {n} 仍在运行")
            ok = False
    if ok:
        log_func("全局清理完成")
        log_func("刷新系统托盘...")
        refresh_system_tray()
        log_func("托盘刷新完成")
    return ok




def refresh_system_tray():
    """Refresh system tray area by sending WM_MOUSEMOVE to clear stale icons."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        WM_MOUSEMOVE = 0x0200
        hwnd = user32.FindWindowW("Shell_TrayWnd", None)
        if hwnd:
            hwnd = user32.FindWindowExW(hwnd, 0, "TrayNotifyWnd", None)
        if hwnd:
            rect = ctypes.create_string_buffer(16)
            user32.GetWindowRect(hwnd, rect)
            for x_offset in [10, 50, 100, 150, 200]:
                x = 10 + x_offset
                y = 5
                lparam = y << 16 | x
                user32.SendMessageW(hwnd, WM_MOUSEMOVE, 0, lparam)
    except Exception:
        pass



def start_exe(path):
    if not os.path.isfile(path):
        return None
    d = os.path.dirname(path)
    # 目标若是控制台程序，不带隐藏标志会在任务栏闪一下
    return subprocess.Popen(
        [path], cwd=d, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **_no_window_kwargs(),
    )




def start_msix_app(app_id):
    """通过 shell:AppsFolder 启动 MSIX 打包应用"""
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-Command",
             f"Start-Process 'shell:AppsFolder\\{app_id}'"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **_no_window_kwargs(),
        )
        return True
    except Exception as e:
        print(f"[!] 应用包启动失败: {e}")
        return False




def activate_hutao_window():
    """激活胡桃窗口（MSIX 应用启动后默认不可见），用 EnumWindows 找 WinUIDesktopWin32WindowClass。
    仅负责恢复/置前，全最小化作为环境前提由调用方在启动前完成。"""
    import ctypes
    user32 = ctypes.windll.user32
    results = []

    for hwnd in _walk_top_windows():
        try:
            title = _get_window_text(hwnd)
            if not title or "胡桃" not in title:
                continue
            if _get_class_name(hwnd) != "WinUIDesktopWin32WindowClass":
                continue
            results.append(hwnd)
        except Exception:
            pass

    for hwnd in results:
        if user32.IsWindow(hwnd):
            SW_RESTORE = 9
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.5)
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.5)
            user32.BringWindowToTop(hwnd)
            return hwnd
    return None




def _is_window_visible(hwnd):
    import ctypes
    return bool(ctypes.windll.user32.IsWindowVisible(hwnd))


def _get_proc_name_by_hwnd(hwnd):
    import ctypes
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    hProc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hProc:
        return ""
    buf = ctypes.create_unicode_buffer(260)
    kernel32.QueryFullProcessImageNameW(hProc, 0, buf, ctypes.byref(ctypes.c_ulong(260)))
    kernel32.CloseHandle(hProc)
    return buf.value.rsplit("\\", 1)[-1]


def minimize_window_by_process(proc_name):
    """按进程名查找顶层可见窗口，用 WM_SYSCOMMAND/SC_MINIMIZE 最小化。
    适用于窗口标题不包含进程关键字的 Tauri 等应用。
    同进程可能存在多个顶层可见窗口（如 MSIX 应用主窗+附加窗），全部尝试最小化。
    返回最后成功最小化的 hwnd，一个都没命中时返回 None。"""
    import ctypes
    user32 = ctypes.windll.user32
    results = []

    for hwnd in _walk_top_windows():
        try:
            if not _is_window_visible(hwnd):
                continue
            exe_name = _get_proc_name_by_hwnd(hwnd)
            if exe_name.lower() == proc_name.lower():
                results.append(hwnd)
        except Exception:
            pass

    last_hit = None
    for hwnd in results:
        if user32.IsWindow(hwnd):
            WM_SYSCOMMAND = 0x0112
            SC_MINIMIZE = 0xF020
            user32.SendMessageW(hwnd, WM_SYSCOMMAND, SC_MINIMIZE, 0)
            time.sleep(0.5)
            if user32.IsIconic(hwnd):
                last_hit = hwnd

    return last_hit


def minimize_hutao_windows(log_func=None):
    """胡桃签到后最小化胡桃窗口：胡桃 2.x 双进程，主窗口可能挂在
    Remastered 或 FullTrust 上，两个都尝试。返回命中的 hwnd 或 None。"""
    for pn in ("Snap.Hutao.Remastered.exe", "Snap.Hutao.Remastered.FullTrust.exe"):
        try:
            hwnd = minimize_window_by_process(pn)
        except Exception as e:
            if log_func:
                log_func(f"最小化胡桃窗口（{pn}）时出错：{e}")
            hwnd = None
        if hwnd:
            return hwnd
    return None



def find_and_activate_window_by_process(proc_name):
    """按进程名查找顶层可见窗口，找到后 ShowWindow + SetForeground + BringWindowToTop。
    返回 hwnd 或 None。适用于窗口标题不包含进程关键字的 Tauri 等应用。"""
    _minimize_all_windows()
    import ctypes
    user32 = ctypes.windll.user32
    results = []

    for hwnd in _walk_top_windows():
        try:
            if not _is_window_visible(hwnd):
                continue
            exe_name = _get_proc_name_by_hwnd(hwnd)
            if exe_name.lower() == proc_name.lower():
                results.append(hwnd)
        except Exception:
            pass

    for hwnd in results:
        if user32.IsWindow(hwnd):
            SW_RESTORE = 9
            user32.ShowWindow(hwnd, SW_RESTORE)
            time.sleep(0.3)
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.3)
            user32.BringWindowToTop(hwnd)
            return hwnd
    return None




def find_hutao_window():
    """找到胡桃真实窗口（WinUIDesktopWin32WindowClass，非 MSIX 容器壳）。

    胡桃（WinUI 3）启动后主窗口可能处于隐藏/最小化状态（尺寸异常小，
    如 6x6 / 199x34），此时先 ShowWindow(SW_RESTORE) 恢复显示再重扫，
    保证自动化链路任何时刻都能定位到真实主窗口。
    """
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32

    def _collect():
        results = []
        for hwnd in _walk_top_windows():
            try:
                title = _get_window_text(hwnd)
                if not title or "胡桃" not in title:
                    continue
                if _get_class_name(hwnd) != "WinUIDesktopWin32WindowClass":
                    continue
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                results.append({
                    "hwnd": hwnd,
                    "left": rect.left,
                    "top": rect.top,
                    "width": rect.right - rect.left,
                    "height": rect.bottom - rect.top,
                })
            except Exception:
                pass
        return results

    # 第一轮：直接找正常尺寸的主窗口
    for r in _collect():
        if r["width"] > 100 and r["height"] > 100:
            return r

    # 第二轮：主窗口隐藏/最小化时尺寸过小，先恢复所有候选窗口再重扫
    for r in _collect():
        try:
            if user32.IsWindow(r["hwnd"]):
                user32.ShowWindow(r["hwnd"], 9)  # SW_RESTORE
                time.sleep(0.3)
                user32.SetForegroundWindow(r["hwnd"])
        except Exception:
            pass
    time.sleep(0.8)
    for r in _collect():
        if r["width"] > 100 and r["height"] > 100:
            return r
    return None




def close_window_by_title(title_keyword, log_func=None):
    """按标题关键词查找窗口，发送 WM_CLOSE 关闭。返回关闭的窗口数。"""
    import ctypes
    user32 = ctypes.windll.user32
    WM_CLOSE = 0x0010
    closed = 0
    results = []

    for hwnd in _walk_top_windows():
        if title_keyword in _get_window_text(hwnd):
            results.append(hwnd)

    for hwnd in results:
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        closed += 1

    if log_func and closed > 0:
        log_func(f"已关闭 {closed} 个「{title_keyword}」窗口")
    return closed




def _hutao_goto_home(hwnd, log_func=None, tries=3, interval=0.5):
    """把胡桃界面切回「主页」，成功返回 True。

    踩坑依据（真机只读实测，2026-11-13）：
      - 主页静止时，角色卡片底部通栏「启动游戏」按钮为 ButtonControl，Name 为空，
        子树 Text 含「启动游戏」，526/522x71，InvokePattern 可用；旧尺寸条件
        400<w<700 / 40<h<120 同样能命中，说明查找条件本身不是失败原因。
      - 真正的失败原因：click_hutao_start_game 只关弹窗、不切页。签到/切号链路结束时
        页面可能停在账号页或启动页，此时主页通栏按钮根本不在 UIA 树上，只能打入
        「未找到主页快捷按钮，回退启动页逻辑」走兜底。
    故启动链路在找按钮前必须先确保页面回到主页。
    """
    if not HAS_UIA or not hwnd:
        return False

    for attempt in range(tries):
        try:
            window = auto.ControlFromHandle(int(hwnd))
            if window is None:
                return False
            content_pane = None
            try:
                for child in window.GetChildren():
                    if child.ClassName == "Microsoft.UI.Content.DesktopChildSiteBridge":
                        content_pane = child
                        break
            except Exception:
                pass
            root = content_pane if content_pane else window
            hits = []
            for control, depth in auto.WalkControl(root, maxDepth=10):
                if (control.Name or "") == "主页":
                    hits.append(control)
                    # 够 _uia_pick_best 挑就停，整棵树走完纯属白等
                    if len(hits) >= 4:
                        break
            if hits:
                target = _uia_pick_best(hits)
                if log_func:
                    log_func(f"  [回主页] 第{attempt + 1}次：找到「主页」入口 {len(hits)} 个候选，开始点它")
                if _uia_try_select(target, log_func, "回主页"):
                    if log_func:
                        log_func("  [回主页] 已切回主页")
                    return True
                if _uia_try_invoke(target, log_func, "回主页", allow_parent=False):
                    if log_func:
                        log_func("  [回主页] 已切回主页")
                    return True
                try:
                    target.Click()
                    if log_func:
                        log_func("  [回主页] 已用鼠标点击切回主页")
                    return True
                except Exception:
                    pass
            elif log_func:
                log_func(f"  [回主页] 第{attempt + 1}次：界面上没找到「主页」入口")
        except Exception as e:
            if log_func:
                log_func(f"  [回主页] 第{attempt + 1}次出错：{e}")
        if attempt + 1 < tries:
            time.sleep(interval)
    if log_func:
        log_func(f"  [回主页] 试了 {tries} 次都没能切回主页，界面可能不在预期页面")
    return False


def click_hutao_start_game(log_func, stop_event, win=None):
    """先点左边导航栏「启动游戏」切换到启动页，再点右上角真正启动按钮

    win 为调用方已确认可用的胡桃窗口 dict（签到衔接场景直接传入），传入时不再
    重复做最多 20 秒的窗口查找。
    """
    if not HAS_UIA:
        log_func("[!] uiautomation 未安装")
        return False

    if win:
        # 传入的窗口句柄可能已被销毁（如中途手动关了胡桃），失效则回落正常查找
        try:
            import ctypes as _ct
            if not _ct.windll.user32.IsWindow(int(win.get("hwnd") or 0)):
                win = None
        except Exception:
            win = None

    if not win:
        log_func("查找胡桃窗口...")
        for _ in range(20):
            if stop_event.is_set():
                return False
            win = find_hutao_window()
            if win:
                break
            time.sleep(1)

    if not win:
        log_func("[!] 未找到胡桃窗口")
        return False

    import uiautomation as uia
    import ctypes
    user32 = ctypes.windll.user32
    hwnd_ctrl = uia.ControlFromHandle(win["hwnd"])

    # 进程名从配置取，兜底 YuanShen.exe
    try:
        _genshin_proc = (load_config().get("genshin") or {}).get("process_name") or "YuanShen.exe"
    except Exception:
        _genshin_proc = "YuanShen.exe"

    # 游戏启动验证窗口：原神从胡桃点「启动游戏」到 YuanShen.exe 出现，
    # 冷启动常见 10~30 秒（含启动器拉起/UAC/资源校验），15 秒偏紧会把
    # 「正在启动」误判成「未启动」进而重复触发、回退导航页。
    _GAME_START_WAIT = 40

    def _wait_genshin_started(timeout=_GAME_START_WAIT, tag=""):
        """等待游戏进程出现，最多 timeout 秒，返回是否已启动。

        每 5 秒打一次等待进度，避免用户看着不动以为是卡住而手动停止；
        收到停止信号立即返回 False（调用方负责区分「停止」与「未启动」，
        不得据此重试或回退，否则停止后还会继续点导航栏）。
        """
        _t0 = time.time()
        _next_tip = 5.0
        while time.time() - _t0 < timeout:
            if stop_event.is_set():
                return False
            try:
                if find_proc(_genshin_proc):
                    return True
            except Exception:
                pass
            _el = time.time() - _t0
            if _el >= _next_tip:
                _next_tip += 5.0
                log_func(f"    等待游戏进程{'（' + tag + '）' if tag else ''}"
                         f"{int(_el)}/{int(timeout)} 秒...")
            time.sleep(0.5)
        return False

    def _activate_hutao_window():
        """激活胡桃窗口，提高 UIA Invoke 成功率（静默失败多因窗口失焦/未前置）"""
        try:
            user32.SetForegroundWindow(win["hwnd"])
            time.sleep(0.5)
        except Exception:
            pass

    # 先尝试关闭可能残留的确认弹窗和更新弹窗
    _dismiss_confirm_popup(win, log_func)
    _detect_and_dismiss_update_dialog(win, log_func)

    # 切回主页：签到/切号链路结束时页面可能停在账号页或启动页，主页通栏按钮不在树上
    # （真机实测：同一时刻签到链路能读到签到按钮，启动链路却报「未找到主页快捷按钮」）
    _activate_hutao_window()
    if _hutao_goto_home(win.get("hwnd"), log_func):
        time.sleep(0.3)

    # 第零步（优先）：主页角色卡片底部通栏「启动游戏」按钮
    # 实测：ButtonControl，Name 为空，子 Text 含「启动游戏」，约 522x71，InvokePattern 可拉起原神。
    # 踩坑约束：Invoke 成功即返回，不得追加物理坐标点击。
    # 踩坑修正：旧实现硬编码 400<w<700 / 40<h<120，只成立于胡桃默认窗口尺寸。
    # 窗口最大化/手动拉大后，主页角色卡片底部通栏按钮宽度远超 700，即便页面确实停在
    # 主页、UIA 树正常可读，也会漏判并打出「未找到主页快捷按钮，回退启动页逻辑」。
    # 现改为相对窗口宽度判断 + 多候选打分（取面积最大），并输出诊断日志。
    _win_w = int(win.get("width") or 0)
    # PatternId 成员名是带 Pattern 后缀的（InvokePattern），写成 "Invoke" 会取到 None，
    # 导致 Invoke 分支被静默跳过 —— 这正是此前「明明要启动却打开启动参数页」的元凶。
    _PID_INVOKE = getattr(uia.PatternId, "InvokePattern", None) \
        or getattr(uia.PatternId, "Invoke", None)

    def _subtree_has_text(ctrl, keyword, depth=0):
        """子树（含自身）是否出现关键字文本"""
        try:
            if ctrl.Name and keyword in ctrl.Name:
                return True
        except Exception:
            pass
        if depth > 8:
            return False
        try:
            for child in ctrl.GetChildren():
                if _subtree_has_text(child, keyword, depth + 1):
                    return True
        except Exception:
            pass
        return False

    def _iter_children(ctrl, depth=0, acc=None, max_depth=10):
        """扁平遍历子树，返回 [(depth, ctrl)]"""
        if acc is None:
            acc = []
        if depth > max_depth:
            return acc
        try:
            for child in ctrl.GetChildren():
                acc.append((depth, child))
                _iter_children(child, depth + 1, acc, max_depth)
        except Exception:
            pass
        return acc

    def _collect_home_start_buttons(ctrl, depth=0, hits=None):
        """收集主页角色卡片内真正执行「启动游戏」的按钮。

        真机实测（胡桃 2.0.1.0，主页，窗口 1435x898）：
            ButtonControl '' 552x146 @(622,827)      ← 整个角色卡片外框（552×146 是**整卡**宽高，不是按钮尺寸）
              ├ TextControl '\ue7fc' 30x30
              ├ TextControl '启动游戏' 70x23           ← 启动区的文字，无任何 UIA Pattern
              ├ ImageControl '' 40x40
              ├ TextControl '<账号名>' 415x23
              ├ TextControl '<服 | Lv>' 415x19
              └ ButtonControl '' 0x0 offscreen         ← 真正的启动命令按钮（模板命令按钮）
                    ├ TextControl '启动游戏'
                    └ TextControl '游戏进程已退出'

        对该 0x0 隐藏按钮 Invoke：3 秒内 YuanShen.exe 出现，胡桃界面**不跳页**、不弹启动参数。
        实测对照：Invoke 卡片容器 → 弹「启动参数」页、游戏永不起；
                  对卡片内文字做默认动作 → 动作被卡片容器接走，同样弹「启动参数」页。

        因此候选分两级打分：
          2 分：角色卡片（ButtonControl 宽>300、非 offscreen、子树含「启动游戏」）子树内
                自带 InvokePattern 的 ButtonControl 子节点 —— 首选，即上面那个 0x0 按钮；
          1 分：全局 ButtonControl 且 Name 恰为「启动游戏」且带 InvokePattern —— 兜底
                （出现在启动页，约 120x60）。
        同一命中组内取面积最小者，最贴近按钮本体。
        """
        if hits is None:
            hits = []
        if depth > 16:
            return hits
        try:
            ct = ctrl.ControlTypeName
            name = ctrl.Name or ""
            r = ctrl.BoundingRectangle
            w, h = r.width(), r.height()
            offscreen = ctrl.IsOffscreen
            enabled = ctrl.IsEnabled
        except Exception:
            return hits

        if ct == "ButtonControl" and not offscreen and enabled:
            # 一级：角色卡片容器（宽>300、子树含「启动游戏」）内的命令按钮
            # 注意：w>300 / h>40 只用来识别「这是一整张角色卡片」，不代表它是按钮；
            # 卡片自身绝不可 Invoke —— 那会打开「启动参数」页（552x146 是整卡外框）。
            if w > 300 and h > 40 and _subtree_has_text(ctrl, "启动游戏"):
                for _d, child in _iter_children(ctrl):
                    try:
                        if child.ControlTypeName != "ButtonControl":
                            continue
                        if not child.IsEnabled:
                            continue
                        if _PID_INVOKE is None:
                            continue
                        if child.GetPattern(_PID_INVOKE) is None:
                            continue
                        cr = child.BoundingRectangle
                        hits.append((2, -max(1, cr.width() * cr.height()), child))
                    except Exception:
                        continue
            # 二级：全局同名按钮（启动页那个 120x60）
            elif name == "启动游戏" and w > 0 and h > 0 and 40 <= w <= 400 and 20 <= h <= 150:
                try:
                    if _PID_INVOKE is not None and ctrl.GetPattern(_PID_INVOKE) is not None:
                        hits.append((1, -w * h, ctrl))
                except Exception:
                    pass

        try:
            for child in ctrl.GetChildren():
                _collect_home_start_buttons(child, depth + 1, hits)
        except Exception:
            pass
        return hits

    def _find_home_start_target():
        """在胡桃主页定位「启动游戏」的最优触发目标，返回 uia 控件或 None。"""
        try:
            _hw = win.get("hwnd") if isinstance(win, dict) else None
            if not _hw:
                return None
            root = uia.ControlFromHandle(_hw)
            if not root:
                return None
        except Exception as e:
            log_func(f"  [UIA] 取胡桃窗口根节点失败：{e}")
            return None
        _hits = _collect_home_start_buttons(root, 0, [])
        if not _hits:
            return None
        # score 降序（2=卡片内命令按钮优先），同分取面积更小者
        _hits.sort(key=lambda m: (-m[0], m[1]))
        _score, _negarea, _ctrl = _hits[0]
        try:
            _r = _ctrl.BoundingRectangle
            log_func(f"  [UIA] 启动目标 优先级{_score} ({_r.left},{_r.top},{_r.width()}x{_r.height()})"
                     f" offscreen={_ctrl.IsOffscreen} 候选共{len(_hits)}个")
        except Exception:
            pass
        return _ctrl

    def _trigger_home_start_target(target):
        """纯 UIA 触发主页「启动游戏」子控件，不做任何鼠标物理点击。

        目标只允许是 ButtonControl '启动游戏' 本体，因此这里只走真按钮的 Invoke，
        顺序为：
          1) GetPattern(PatternId.InvokePattern).Invoke()
          2) 子类自带 GetInvokePattern().Invoke()
        严禁再退到 GetLegacyIAccessiblePattern().DoDefaultAction()：文本/容器控件
        没有自己的默认动作时，该调用会把动作落到父级容器上 —— 实测即弹出角色卡片
        的「启动参数」页、游戏永远不起。全部不可用时返回 None，由上层回退启动页逻辑。
        """
        try:
            pid = _PID_INVOKE
            if pid is not None:
                pat = target.GetPattern(pid)
                if pat is not None:
                    pat.Invoke()
                    return "Invoke"
        except Exception as e:
            log_func(f"  [UIA] Invoke 方式失败：{e}")
        try:
            getter = getattr(target, "GetInvokePattern", None)
            if callable(getter):
                pat = getter()
                if pat is not None:
                    pat.Invoke()
                    return "Invoke(GetInvokePattern)"
        except Exception as e:
            log_func(f"  [UIA] GetInvokePattern 方式失败：{e}")
        # 不调用 LegacyIAccessible.DoDefaultAction（会把动作落到父级容器上，见上）
        return None

    home_btn = _find_home_start_target()
    # 页面/树可能仍在过渡（签到动作刚结束、弹出层收起中）：激活窗口后短暂等待再扫
    for _scan_try in range(2):
        if home_btn or stop_event.is_set():
            break
        _activate_hutao_window()
        _hutao_goto_home(win.get("hwnd"), log_func, tries=1)
        time.sleep(0.8)
        home_btn = _find_home_start_target()

    if home_btn:
        log_func("找到主页卡片内「启动游戏」命令按钮，UIA 触发...")
        _activate_hutao_window()
        for home_try in range(2):
            if stop_event.is_set():
                return False
            try:
                _how = _trigger_home_start_target(home_btn)
                if not _how:
                    log_func("[!] 主页「启动游戏」按钮不支持任何 UIA 语义动作，回退启动页逻辑")
                    break
                log_func(f"已触发主页「启动游戏」子控件（方式：{_how}）")
            except Exception as e:
                log_func(f"[!] 主页「启动游戏」子控件触发失败：{e}，回退启动页逻辑")
                break
            log_func(f"主页命令按钮已 Invoke（第 {home_try+1}/2 次），验证游戏进程...")
            if _wait_genshin_started(_GAME_START_WAIT, "主页"):
                log_func("已通过主页命令按钮启动游戏（UIA Invoke 验证通过）")
                return True
            # 停止信号与「没启动」必须分开：被用户停止时直接收工，
            # 不能继续重试/回退，否则停止后还在点导航栏、刷误导日志
            if stop_event.is_set():
                log_func("[停止] 已中止游戏启动验证，不再重试/回退")
                return False
            log_func(f"[!] 主页命令按钮 Invoke 后游戏未启动（第 {home_try+1}/2 次），重新激活后重试...")
            _activate_hutao_window()
            home_btn = _find_home_start_target()
            if not home_btn:
                # 按钮消失通常意味着胡桃已进入「启动中」态（通栏按钮被替换），
                # 此时游戏仍在拉起，若直接判失败会把成功启动的流程打断，
                # 因此再给一个完整等待窗口，仍无进程才回退导航页。
                log_func("主页快捷按钮已不可见（界面已进入启动中），继续等待游戏进程...")
                if _wait_genshin_started(_GAME_START_WAIT, "主页·启动中"):
                    log_func("已通过主页按钮启动游戏（启动中态验证通过）")
                    return True
                if stop_event.is_set():
                    log_func("[停止] 已中止游戏启动验证，不再重试/回退")
                    return False
                log_func("[!] 启动中态等待结束仍未检测到游戏进程，回退启动页逻辑")
                break
        log_func("[!] 主页按钮多次尝试未拉起游戏，回退启动页逻辑")
    else:
        log_func("未找到主页快捷按钮，回退启动页逻辑")

    # 第一步：找到左边导航栏的「启动游戏」ListItemControl 并点击
    log_func("点击左侧导航「启动游戏」...")

    def _find_nav_item(ctrl):
        """递归找含「启动游戏」的 ListItemControl"""
        try:
            if ctrl.ControlTypeName == "ListItemControl" and ctrl.Name == "启动游戏":
                return ctrl
        except Exception:
            pass
        for child in ctrl.GetChildren():
            res = _find_nav_item(child)
            if res:
                return res
        return None

    nav_item = _find_nav_item(hwnd_ctrl)
    if nav_item:
        log_func("找到导航项，点击...")
        # 纯 UIA 优先：导航项支持 SelectionItemPattern，比 Invoke/物理点击更贴合语义
        if not _uia_try_select(nav_item, log_func, "切换到启动游戏页"):
            try:
                nav_item.GetInvokePattern().Invoke()
            except Exception:
                nav_item.Click()
        time.sleep(3)
        log_func("已切换到启动游戏页面")
    else:
        log_func("未找到导航项，假设已在启动页")
        time.sleep(1)

    # 第二步：在启动页上找右侧「启动游戏」按钮
    log_func("寻找「启动游戏」按钮...")

    def _has_text_descendant(ctrl, keyword):
        try:
            if ctrl.Name and keyword in ctrl.Name:
                return True
        except Exception as e:
            log_func(f"[界面] 遍历界面时出错：{e}")
        try:
            for child in ctrl.GetChildren():
                if _has_text_descendant(child, keyword):
                    return True
        except: pass
        return False

    CANDIDATE_TYPES = ("ButtonControl", "HyperlinkControl", "GroupControl")
    win_bottom = win["top"] + win["height"]

    def _collect_candidates(ctrl, depth=0):
        """收集所有符合条件的候选控件"""
        results = []
        try:
            ct = ctrl.ControlTypeName
        except Exception:
            ct = ""

        if ct in CANDIDATE_TYPES:
            r = ctrl.BoundingRectangle
            w, h = r.width(), r.height()
            rx = r.left - win["left"]
            ry = r.top - win["top"]
            # 必须在窗口内且右半区
            if w < 60 or h < 20:
                pass
            elif rx < win["width"] * 0.3:
                pass
            elif r.top > win_bottom or r.top + h < win["top"]:
                pass  # 完全在窗口外
            elif _has_text_descendant(ctrl, "启动游戏"):
                # 排除导航栏
                parent = ctrl.GetParentControl()
                skip = False
                if parent:
                    try:
                        if parent.ControlTypeName == "ListItemControl":
                            skip = True
                    except Exception as e:
                        log_func(f"[界面] 遍历界面时出错：{e}")
                if not skip:
                    # 评分：ButtonControl 优先，名字直接匹配加分
                    score = 0
                    if ct == "ButtonControl":
                        score += 100
                    try:
                        if ctrl.Name and "启动游戏" in ctrl.Name:
                            score += 50
                    except Exception as e:
                        log_func(f"[界面] 遍历界面时出错：{e}")
                    # 控件越靠近窗口顶部/右侧加分（排除底部溢出控件）
                    score -= ry  # y 越小越好
                    log_func(f"候选：[{ct}]「{ctrl.Name or ''}」（{r.left},{r.top}）{w}x{h} 得分={score}")
                    results.append((score, ctrl, r))

        if depth > 12:
            return results
        try:
            for child in ctrl.GetChildren():
                results.extend(_collect_candidates(child, depth + 1))
        except Exception as e:
            log_func(f"[界面] 遍历界面时出错：{e}")
        return results

    candidates = _collect_candidates(hwnd_ctrl)
    candidates.sort(key=lambda x: x[0], reverse=True)

    btn = None
    if candidates:
        btn = candidates[0][1]
        r = candidates[0][2]
        log_func(f"选中：[{btn.ControlTypeName}]（{r.left},{r.top}）大小 {r.width()}x{r.height()}")

    if not btn:
        # 可能是页面还没渲染完，等 2 秒重新获取 UIA 树再试
        time.sleep(2)
        log_func("重新扫描 界面结构...")
        hwnd_ctrl = uia.ControlFromHandle(win["hwnd"])
        candidates = _collect_candidates(hwnd_ctrl)
        candidates.sort(key=lambda x: x[0], reverse=True)
        if candidates:
            btn = candidates[0][1]

    if not btn:
        log_func("[!] 未找到「启动游戏」按钮")
        # 诊断：dump UIA 树前 3 层，帮助适配新版胡桃 UI
        log_func("--- 界面诊断 (前3层) ---")
        try:
            for child in hwnd_ctrl.GetChildren():
                _dump_uia_tree_compact(child, log_func, max_depth=3, cur_depth=1)
        except Exception as e:
            log_func(f"界面诊断出错：{e}")
        log_func("--- 界面诊断结束 ---")
        return False

    r = btn.BoundingRectangle
    cx = r.left + r.width() // 2
    cy = r.top + r.height() // 2
    log_func(f"找到按钮：（{r.left}, {r.top}）大小 {r.width()}x{r.height()} 中心点（{cx},{cy}）")

    # 触发规则（对齐踩坑结论）：WinUI3 启动按钮优先 InvokePattern，Invoke 成功即返回，
    # 不做物理坐标点击；仅 Invoke 异常时降级 UIA Click，最后才物理坐标兜底。
    old_failsafe = pyautogui.FAILSAFE
    pyautogui.FAILSAFE = False
    try:
        _activate_hutao_window()
        for page_try in range(2):
            if stop_event.is_set():
                return False
            try:
                btn.GetInvokePattern().Invoke()
                log_func(f"启动页按钮已点击（第 {page_try+1}/2 次），验证游戏进程...")
            except Exception:
                try:
                    btn.Click()
                    log_func(f"启动页按钮已 界面点击（第 {page_try+1}/2 次），验证游戏进程...")
                except Exception as e:
                    log_func(f"界面点击失败，改用鼠标：{e}")
                    # UIA 坐标为物理像素，pyautogui 使用逻辑像素，须按窗口 DPI 缩放换算，否则高分屏点偏
                    try:
                        _scale = user32.GetDpiForWindow(win["hwnd"]) / 96.0
                    except Exception:
                        _scale = 1.0
                    pyautogui.click(cx / _scale, cy / _scale)
                    log_func(f"启动页按钮已鼠标点击（第 {page_try+1}/2 次），验证游戏进程...")
            if _wait_genshin_started(_GAME_START_WAIT, "启动页"):
                log_func("已通过启动页按钮启动游戏")
                return True
            if stop_event.is_set():
                log_func("[停止] 已中止游戏启动验证，不再重试")
                return False
            log_func(f"[!] 启动页按钮触发后游戏未启动（第 {page_try+1}/2 次），重新激活重试...")
            _activate_hutao_window()
        log_func("[!] 启动页按钮多次触发仍未拉起游戏")
        return False
    finally:
        pyautogui.FAILSAFE = old_failsafe




def _find_hutao_current_account(win, hwnd_ctrl):
    """找到当前登录的账号名 TextControl（左侧底部，'用户'下方）

    坐标门槛分「严格 → 宽松」两级：严格阈值（rel_x<250 / rel_y>650）只在
    1280x900 附近的标准窗口成立；窗口非最大化、高 DPI 缩放或用户调整过
    尺寸时账号名根本落不进该区间，会一直返回 None，调用方就会误判
    “账号名没加载出来”。宽松阈值按窗口宽高的比例估算，仅在严格扫描
    为空时兜底启用，避免误抓侧栏项。
    """
    import uiautomation as uia

    sidebar_items = {
        "用户", "设置", "反馈中心", "胡桃通行证", "插件管理",
        "主页", "工具", "周期", "启动游戏", "祈愿记录",
        "成就管理", "实时便笺", "我的角色", "养成计划",
        "深境螺旋", "幻想真境剧诗", "幽境危战",
    }

    try:
        win_w = float(win.get("width") or 0) or 1280.0
        win_h = float(win.get("height") or 0) or 900.0
    except Exception:
        win_w, win_h = 1280.0, 900.0

    # 宽松阈值（比例法）：左侧 42% 以内、窗口 55% 以下
    loose_x = max(250.0, win_w * 0.42)
    loose_y = min(650.0, win_h * 0.55)

    candidates = []

    def _scout(ctrl, depth=0, loose=False):
        if depth > 10:
            return
        try:
            ct = ctrl.ControlTypeName
            name = ctrl.Name or ""
            if ct in ("TextControl",) and len(name) >= 2:
                r = ctrl.BoundingRectangle
                rx = r.left - win["left"]
                ry = r.top - win["top"]
                if loose:
                    hit = 0 <= rx < loose_x and ry > loose_y
                else:
                    # 左侧底部：rel_x < 250, rel_y > 650（窗口下半区）
                    hit = rx < 250 and ry > 650
                if hit and name not in sidebar_items and "胡桃" not in name:
                    # 宽松扫描会扫到右下角版本号之类文本，过滤掉
                    if _re.match(r"^v?\d+(\.\d+)+", name.strip()):
                        return
                    candidates.append((ry, rx, name, ctrl))
        except Exception:
            pass
        try:
            for child in ctrl.GetChildren():
                _scout(child, depth + 1, loose)
        except Exception:
            pass

    _scout(hwnd_ctrl, 0, False)
    if not candidates:
        _scout(hwnd_ctrl, 0, True)
    if not candidates:
        return None

    # 取最下面的那个（最大的 rel_y）即当前账号名
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][3], candidates[0][2]


def _hutao_name_match(current, target):
    """胡桃账号名宽松比较：忽略空白与全/半角差异（控件文本常带不可见字符）。"""
    def _norm(s):
        s = (s or "").strip().replace(" ", "").replace("\u3000", "")
        try:
            import unicodedata
            s = unicodedata.normalize("NFKC", s)
        except Exception:
            pass
        return s.lower()

    a, b = _norm(current), _norm(target)
    if not a or not b:
        return False
    return a == b or a in b or b in a


def _hutao_known_account_names(extra=None):
    """收集配置里已有的胡桃账号昵称，用来校验「读到的是不是真账号名」。

    胡桃冷启动时侧栏菜单项（如「背包物品」）会先于底部账号区渲染，位置又
    落在账号区的坐标阈值内，被当成当前账号后去点「账号切换」必然打不开
    弹层，该账号就被判失败跳过。用配置里的昵称做白名单能把这类误抓挡在
    等待阶段，而不是让它流到切号环节才失败。
    """
    names = set()
    try:
        cfg = load_config() or {}
        for a in (cfg.get("accounts") or []):
            if not isinstance(a, dict):
                continue
            for k in ("hutao_account", "name", "config_name"):
                v = str(a.get(k) or "").strip()
                if v:
                    names.add(v)
    except Exception:
        names = set()
    for v in (extra or ()):
        v = str(v or "").strip()
        if v:
            names.add(v)
    return names


def _hutao_name_in_set(name, names):
    """name 是否属于已知账号集合（复用宽松匹配，容忍 I/l、空格差异）。"""
    if not name or not names:
        return False
    if name in names:
        return True
    for n in names:
        try:
            if _hutao_name_match(name, n):
                return True
        except Exception:
            continue
    return False


def wait_hutao_account_ready(log_func=None, stop_event=None, timeout=90.0,
                             activate_every=2.5, interval=0.2,
                             expect_name=None, stable_sec=2.0,
                             name_whitelist=None):
    """打开胡桃界面并持续检查，直到账号名控件加载出来就立即返回。

    胡桃（WinUI 3 + WebView2）冷启动时窗口先出现、UIA 子树后渲染，账号名
    控件在一段时间内查不到。旧逻辑查到空就当成“没有账号”往下走，等于把
    本该切到指定账号的启动跑成了默认账号。

    这里是「先打开界面 → 高频检查 → 一出即走」：
      - 首轮立刻激活/置前窗口（打开界面），之后每 activate_every 秒补一次，
        防止最小化/失焦导致 WinUI 3 裁剪 UIA 子树；
      - 检查间隔 interval 秒（默认 0.2s），命中就返回，不做任何固定时长空等；
      - expect_name 给定时，账号名匹配目标即刻返回；
      - 读到账号名但**不是**目标时，界面已经是加载完成状态，继续干等毫无
        意义：只要该账号名稳定不变超过 stable_sec 秒（用来吸收切号后界面
        文案刷新的延迟，避免误判），就立刻返回，把「重试还是中止」的决定
        交回上层。不再把手动切号的机会熬成固定 20~30 秒的空等；
      - 只有读不到账号名（界面确实没渲染好）才会等到 timeout，
        届时返回最后一次看到的账号供上层报错。

    没传 expect_name 时同样不会「抓到一次就走」：要求连续 stable_sec 秒
    读到同一个名字才返回。name_whitelist 给定时（通常是配置里的账号昵称
    集合），读到不在名单里的文本（如侧栏菜单「背包物品」）不算命中，继续
    轮询，超时按「未定位」返回 None，避免拿菜单文本去点账号切换。
    整个等待始终受 timeout 约束，胡桃真挂了也不会无限干等。

    返回 (win, acct_ctrl, current_name)；读不到账号时返回 (win, None, None)。
    """
    try:
        import uiautomation as uia
    except Exception:
        return find_hutao_window(), None, None

    def _stopping():
        """stop_event 既可以是 threading.Event，也可以直接传「停止判定函数」。"""
        try:
            if stop_event is None:
                return False
            fn = getattr(stop_event, "is_set", None)
            if callable(fn):
                return bool(fn())
            if callable(stop_event):
                return bool(stop_event())
            return False
        except Exception:
            return False

    def _ensure_visible():
        """窗口被最小化/隐藏时补一次 restore（不抢前台焦点，避免拖慢检查）。"""
        try:
            if not win:
                return
            hwnd = win.get("hwnd")
            if not hwnd:
                return
            import ctypes
            u = ctypes.windll.user32
            if not u.IsWindow(hwnd):
                return
            if u.IsIconic(hwnd) or not u.IsWindowVisible(hwnd):
                activate_hutao_window()
        except Exception:
            pass

    started = time.time()
    deadline = started + max(1.0, float(timeout))
    last_log = 0.0
    # 置一个「过去时刻」，保证第一轮就立刻激活窗口（先把胡桃界面打开再检查）
    last_act = started - max(0.0, float(activate_every or 0))
    win = None
    last_seen = None
    # 最近一次「通过白名单校验」的候选，超时兜底只用它；不用疑似菜单文本
    last_valid = None
    last_unknown_log = 0.0
    # 非目标账号的稳定起始时刻（用于「稳定即返回」，避免干等超时）
    seen_since = started
    _activated = False

    while True:
        if _stopping():
            break

        now = time.time()
        try:
            win = find_hutao_window()
        except Exception:
            win = None

        if win:
            # 首轮真正「打开胡桃界面」（restore + 置前）；之后只在窗口被
            # 最小化/隐藏时才补一次 restore——不做周期性抢焦点，避免拖慢检查
            if activate_every and (now - last_act) >= activate_every:
                last_act = now
                try:
                    if not _activated:
                        _activated = True
                        activate_hutao_window()
                        win = find_hutao_window() or win
                        if log_func:
                            log_func("  已把胡桃窗口切到前台，开始等待账号信息加载")
                    else:
                        _ensure_visible()
                except Exception:
                    pass
            try:
                res = _find_hutao_current_account(
                    win, uia.ControlFromHandle(win["hwnd"]))
            except Exception:
                res = None
            if res:
                ctrl, name = res
                if name and name != "尚未登录":
                    _known = _hutao_name_in_set(name, name_whitelist) \
                        if name_whitelist else True
                    if not _known:
                        # 读到的不是任何已知账号昵称：极可能是侧栏菜单项先于
                        # 账号区渲染（实测「背包物品」）。不认它，继续轮询等
                        # 真账号名出现；超时后按「未定位」返回，不会拿菜单
                        # 文本去点账号切换。
                        if not last_seen or last_seen[1] != name:
                            seen_since = now
                        last_seen = (ctrl, name)
                        if log_func and (now - last_unknown_log) >= 3.0:
                            last_unknown_log = now
                            log_func("  读到「%s」，不在已知账号列表里，"
                                     "判定账号区还没渲染好，继续等" % name)
                    elif expect_name and not _hutao_name_match(name, expect_name):
                        # 读到的是非目标账号：先记下稳定起点，等它稳定
                        # stable_sec 秒仍不变，说明切换确实没生效、界面也
                        # 早已加载完成，立即返回，不再空转到超时。
                        if not last_seen or last_seen[1] != name:
                            seen_since = now
                        last_seen = (ctrl, name)
                        last_valid = (ctrl, name)
                        if stable_sec and (now - seen_since) >= float(stable_sec):
                            if log_func:
                                log_func("  账号名一直停在「%s」，%d 秒没变成「%s」，"
                                         "判定这次切换没生效，交回上层处理"
                                         % (name, int(stable_sec), expect_name))
                            return win, ctrl, name
                    else:
                        if expect_name:
                            return win, ctrl, name
                        # 没指定目标账号时也要确认稳定：界面冷启动可能先读到
                        # 半渲染文本，连续 stable_sec 秒仍是同一个名字才认，
                        # 避免抓一次就往下走把签到跑到错账号上。
                        if not last_seen or last_seen[1] != name:
                            seen_since = now
                        last_seen = (ctrl, name)
                        last_valid = (ctrl, name)
                        if (not stable_sec) or (now - seen_since) >= float(stable_sec):
                            return win, ctrl, name

        if now >= deadline:
            break

        if log_func and (now - last_log) >= 5.0:
            last_log = now
            try:
                _cur = last_seen[1] if last_seen else None
                log_func("  等待胡桃加载账号信息... 已 %d 秒 / %d 秒%s"
                         % (int(now - started), int(timeout),
                            ("（当前：%s，%s）"
                             % (_cur, "等目标账号出现" if expect_name
                                else "等账号区渲染完成")) if _cur else ""))
            except Exception:
                pass

        time.sleep(max(0.05, float(interval)))

    if last_valid:
        if log_func:
            log_func("  等满 %d 秒仍没等到目标账号，最后看到的是「%s」，按超时返回"
                     % (int(timeout), last_valid[1]))
        return win, last_valid[0], last_valid[1]
    if last_seen:
        if log_func:
            log_func("  等满 %d 秒只读到「%s」（不在已知账号列表里），判定账号区"
                     "未渲染完成，按未定位返回" % (int(timeout), last_seen[1]))
        return win, None, None
    if log_func:
        log_func("  等满 %d 秒仍没读到账号名控件（界面没渲染出来），按超时返回"
                 % int(timeout))
    return win, None, None




def verify_and_switch_hutao_account(target_name, log_func, stop_event):
    """
    验证并切换胡桃账号（UIA）。
    点击左侧底部当前账号名 → 弹出列表 → 点目标账号。
    """
    if not HAS_UIA:
        log_func("[!] uiautomation 未安装，跳过切换")
        return True

    import uiautomation as uia

    win = find_hutao_window()
    if not win:
        log_func("[!] 未找到胡桃窗口，无法切换账号")
        return False

    hwnd_ctrl = uia.ControlFromHandle(win["hwnd"])

    # 胡桃冷启动时窗口先出、UIA 子树后渲染：账号名控件不在就直接往下走
    # 等于“跳过切换”，这会让启动跑到默认账号上 → 改为等待，超时才算失败。
    win, acct_ctrl, current_name = wait_hutao_account_ready(
        log_func, stop_event, timeout=45.0,
        name_whitelist=_hutao_known_account_names([target_name]))
    if not acct_ctrl:
        log_func("[!] 等待 45 秒仍未加载出胡桃账号名控件，无法确认当前账号（不跳过）")
        return False

    log_func(f"当前账号：{current_name}")

    if _hutao_name_match(current_name, target_name):
        log_func(f"账号「{target_name}」已选中")
        return True

    ok = False
    for attempt in (1, 2):
        # 打开账号切换列表
        log_func("打开账号列表...")
        # 纯 UIA：账号名 TextControl 的上一级父控件就是账号切换按钮
        # （ButtonControl + InvokePattern，已实测），直接 Invoke 父级按钮，不做物理点击。
        opened_by_uia = _uia_try_invoke(acct_ctrl, log_func,
                                       "打开账号切换列表", allow_parent=True)
        if not opened_by_uia:
            log_func("  [!] 未能通过 界面 打开账号切换列表，放弃本次切换")
            return False

        time.sleep(0.15)

        # 在弹窗中找目标账号并点击
        log_func(f"查找「{target_name}」...")
        ok = _click_hutao_account_popup(win, target_name, log_func)
        if not ok:
            # 仍走 UIA：重新 Invoke 一次，不点鼠标
            log_func("  [界面] 切换列表未出现，再点一次")
            _uia_try_invoke(acct_ctrl, log_func, "重试打开账号切换列表", allow_parent=True)
            time.sleep(0.15)
            ok = _click_hutao_account_popup(win, target_name, log_func)
        if not ok:
            log_func(f"  [!] 未能在切换列表中触发「{target_name}」（第 {attempt}/2 次）")
            if attempt == 2:
                return False
            continue

        # 触发后必须校验界面真的切过去了：目标账号一出现就走；
        # 若读到的仍是其它账号且稳定 2 秒不变，立即判定失败去重试，
        # 绝不按固定 20~30 秒空等（界面早就加载好了）。
        _win2, _ctrl2, name2 = wait_hutao_account_ready(
            log_func, stop_event, timeout=10.0, expect_name=target_name)
        if name2 and _hutao_name_match(name2, target_name):
            log_func(f"已切换至「{name2}」")
            ok = True
            break
        log_func(f"  [!] 切换后账号仍为 '{name2}'，与期望 '{target_name}' 不符（第 {attempt}/2 次）")
        if attempt == 2:
            return False

    if ok:
        log_func(f"已切换至「{target_name}」")
        # 关弹窗 + 取消聚焦：与签到链路共用一套动作（UIA 优先，物理点击兜底）
        try:
            # 切换动作里已等过 0.3 秒，这里直接 ESC 收起
            _hutao_close_popup_and_blur(win, log_func, hwnd_ctrl,
                                        do_confirm=False, fast=True)
        except Exception:
            pass
        return True

    return False




def _click_game_center(stop_event, log_func, win, interval=1.5,
                       click_timeout_sec=None, click_result=None, pause_event=None):
    """循环点击游戏画面中心（50%宽 / 50%高），直到 stop_event 被设置或超时

    - 优先使用 ctypes SendInput（底层 user32，DirectX 游戏兼容性好）
    - 坐标取窗口矩形正中：原神为无边框弹窗，GetWindowRect 即画面区，
      无需再按客户区换算；若未来换有框窗口，此算法仍保持居中不变
    - 若设置 click_timeout_sec 且提供 click_result dict，超时时
      click_result["timed_out"] = True
    - pause_event: threading.Event，set=运行 / clear=暂停
    """
    import ctypes
    start_time = time.time()

    while not stop_event.is_set():
        # 超时检查
        if click_timeout_sec and (time.time() - start_time) > click_timeout_sec:
            if click_result is not None:
                click_result["timed_out"] = True
            log_func(f"点击超时（{click_timeout_sec}秒未进入游戏）")
            return
        # 暂停检查
        if pause_event and not pause_event.is_set():
            pause_event.wait(0.5)
            continue

        try:
            cx = win.left + int(win.width * 0.50)
            cy = win.top + int(win.height * 0.50)
            ctypes.windll.user32.SetCursorPos(cx, cy)
            ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTDOWN
            ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)  # MOUSEEVENTF_LEFTUP
        except Exception as e:
            log_func(f"点击出错：横坐标 {cx}，纵坐标 {cy}，错误信息：{e}")
        stop_event.wait(interval)


def restart_bettergi_for_login(gi_exe, log_func, tag=""):
    """强制关闭后以 start 参数重启 BetterGI（自动登录）。

    用于「原神已进到彩色画面但长期停在大门/加载画面」的自救场景：
    多半是 BetterGI 未启动、启动后报错退出或未自动点进游戏。
    返回 True/False。
    """
    def log(msg):
        if log_func:
            log_func(msg)
    try:
        if find_proc("BetterGI.exe"):
            log(f"{tag}关闭现有 BetterGI 进程...")
            kill_proc("BetterGI.exe")
            time.sleep(2)
        log(f"{tag}重新启动 BetterGI（带 start 参数自动登录）...")
        _date_str = time.strftime("%Y-%m-%d")
        _ldir = _bettergi_log_dir(None)
        _base = _log_snapshot(_ldir, _date_str) if _ldir else {}
        pid = start_bettergi_with_args(gi_exe, ["start"])
        if pid:
            if _ldir:
                # 不能只看"拿到进程号"：BetterGI 起不来/秒退时也会先有进程再退出，
                # 用启动日志增量确认实例真正初始化完成（含 PID 比对）才算重启成功。
                if not _bettergi_start_confirmed(_ldir, _date_str, _base, pid=pid,
                                                 log_func=log, prefix=tag,
                                                 timeout_sec=15.0):
                    log(f"{tag}[!] BetterGI 重启未被日志确认（可能起不来/秒退）")
                    return False
            log(f"{tag}BetterGI 已重新启动，进程号：{pid}")
            return True
        log(f"{tag}[!] BetterGI 重新启动失败（没拿到进程号）")
    except Exception as e:
        log(f"{tag}[!] 重新启动 BetterGI 时出错：{e}")
    return False


def wait_genshin_ready(log_func, stop_event, timeout_sec=300, on_window_appear=None,
                       loading_button_template=None, on_white_detected=None,
                       click_on_first_color=False,
                       click_timeout_sec=600, on_click_timeout=None,
                       click_enter_grace_sec=20, enter_game_timeout_sec=180,
                       on_first_color_detected=None, pause_event=None,
                       on_stuck_restart=None, stuck_restart_sec=90,
                       max_stuck_restarts=2, ui_probe_interval=2.0,
                       game_proc_name="", restart_grace_sec=60):
    """等待原神真正进入游戏：窗口出现 → 大小稳定 → 白屏/彩色相位 → 游戏世界 UI 判定

    进入判定（核心）：
      - 画面为彩色 + 命中游戏世界固定 UI（5 特征投票 >= 3）→ 判定已进入游戏，返回 True
      - 画面为彩色但无对应 UI → 仍停在大门/加载画面（未进入），继续等待并累计卡住时长
      - 彩色但无 UI 持续过久（默认 30 秒≈两步各 15 秒，BetterGI 进程已消失时缩短到 20 秒）→
        判定 BetterGI 未启动/报错/未点进，触发 on_stuck_restart 重启 BetterGI
        （最多 max_stuck_restarts 次，默认 2）

    on_window_appear: 可选回调，窗口出现（白屏瞬间）时触发，适合在此启动 BetterGI 等
    loading_button_template: 大门加载画面关闭按钮模板（辅助日志，判断是否仍在加载画面）
    click_on_first_color: 第一次彩色相位时循环点击游戏窗口中心，第二次白屏时停止
    click_timeout_sec: 中心点击线程的硬上限（默认 600 秒），只用于线程自退兜底，
                       不参与"重启 BetterGI"的判定
    click_enter_grace_sec: 画面底部出现「点击进入」标识后再给这么多秒（默认 20 秒），
                       仍未进入游戏才判定 BetterGI 没自动点进，触发 on_click_timeout
    enter_game_timeout_sec: 第二次白屏（游戏开始加载进入）后的加载上限（默认 180 秒）。
                       超时仍进不去基本只有停服/断网两种可能，不再重启 BetterGI
                       （重启也进不去），直接判定本账号无法进入游戏
    on_click_timeout: 点击超时回调，适合重启 BetterGI 后重新进入检测
    on_stuck_restart: 彩色但长期无 UI 的回调（重启 BetterGI）；缺省时回退 on_click_timeout
    stuck_restart_sec: 判定"卡住"所需秒数（默认 90；已见到部分游戏 UI 时再放宽 1.5 倍）
    max_stuck_restarts: 最多自动重启次数（默认 2）
    ui_probe_interval: UI 投票识别的检测间隔秒数（默认 2.0）
    game_proc_name: 游戏进程名（如 YuanShen.exe）。提供时，最后一次自救会先杀游戏进程
                    再重启 BetterGI（彻底重来），因为只重启 BetterGI 时游戏可能仍停在大门
    restart_grace_sec: 每次自救重启后为等待重新进入游戏而延长的时间预算（默认 60 秒）
    pause_event: threading.Event，set=运行 / clear=暂停"""
    import numpy as np
    from PIL import Image

    # 预加载关闭按钮模板
    _template_arr = None
    if loading_button_template and os.path.isfile(loading_button_template):
        try:
            from PIL import Image as PILImage
            _template_arr = np.array(PILImage.open(loading_button_template).convert("RGB"), dtype=np.float32)
            log_func(f"已加载关闭按钮模板 ({_template_arr.shape[1]}x{_template_arr.shape[0]})")
        except Exception:
            pass

    def _check_loading_button(screen_arr):
        """检测大门加载画面特有的关闭按钮（模糊匹配），存在→仍在加载，不存在→已进入游戏"""
        if _template_arr is None:
            return False
        try:
            th, tw = _template_arr.shape[:2]
            h, w = screen_arr.shape[:2]
            # 只搜左下 1/4 区域（底 1/3 × 左 1/3）
            y0, y1 = max(1, 2 * h // 3), h
            x0, x1 = 0, max(1, w // 3)
            roi = screen_arr[y0:y1, x0:x1].astype(np.float32)
            rh, rw = roi.shape[:2]
            if rh < th or rw < tw:
                return False
            from numpy.lib.stride_tricks import sliding_window_view
            windows = sliding_window_view(roi, (th, tw, 3)).squeeze()
            # windows shape: (rh-th+1, rw-tw+1, th, tw, 3)
            diff = windows - _template_arr
            mse = np.mean(diff ** 2, axis=(2, 3, 4))
            return np.min(mse) < 500
        except Exception:
            return False

    # 画面特征的中文名：日志里不出现 ui_topbar2 / ui_qkey 这类内部标识
    _FEAT_CN = {
        "ui_topbar2": "活动栏整块", "ui_keye": "技能键整块", "ui_keyz": "战技键整块",
        "ui_map": "小地图", "ui_chat": "聊天框",
        "ui_topbar_i0": "活动栏图标1", "ui_topbar_i1": "活动栏图标2",
        "ui_topbar_i2": "活动栏图标3", "ui_topbar_i3": "活动栏图标4",
        "ui_qkey": "Q技能键",
    }

    def _feat_cn(_n):
        return _FEAT_CN.get(_n, _n)

    def _probe_game_world_ui(win_obj):
        """对完整游戏窗口截图跑"游戏世界 UI"多特征投票。

        必须用完整窗口（不裁剪边缘），因为模板 ROI 是按整帧相对坐标定义的。
        返回 (vote, 描述文本, entered)：vote 为命中特征数，entered 为分层投票结论，
        识别不可用/不可信时返回 (None, 原因, None) 或 (vote, info, None)。
        """
        if not HAS_UWJ:
            return None, "ui_world_judge 模块不可用", None, None, 0
        if not HAS_PA:
            return None, "pyautogui 不可用", None, None, 0
        try:
            shot = pyautogui.screenshot(
                region=(win_obj.left, win_obj.top, win_obj.width, win_obj.height))
            # 最小化/被遮挡时会抓到黑帧，直接判为不可识别（不参与投票）
            if float(np.mean(np.array(shot, dtype=np.float32))) < 10:
                return None, "截图全黑（窗口最小化或被遮挡）", None, None, 0
            vote, hits, meta = judge_screenshot_adaptive(shot)
            # 分层投票决策：核心静态特征（活动栏/技能键）命中 >=2 即算进入游戏世界，
            # 小地图/聊天框这类随场景变化的内容只作加分，不再卡 3 票门槛
            try:
                entered = (bool(decide_world(hits)[0]) if decide_world
                           else vote >= UWJ_VOTE_MIN)
            except Exception:
                entered = vote >= UWJ_VOTE_MIN
            core_hits = sum(1 for h in hits if h.get("core") and h["hit"])
            # 日志只给结论，不打分数/阈值/缩放这些内部数据
            _hit_names = [_feat_cn(h["name"]) for h in hits if h["hit"]]
            _hit_txt = "、".join(_hit_names[:4]) + ("等" if len(_hit_names) > 4 else "")
            if entered:
                info = f"已进入游戏世界（界面元素命中 {vote} 项：{_hit_txt or '无'}）"
            else:
                info = f"尚未进入游戏世界（界面元素命中 {vote} 项：{_hit_txt or '无'}）"
            return vote, info, entered, shot, core_hits
        except Exception as e:
            return None, f"识别异常: {e}", None, None, 0

    if not HAS_GW:
        log_func("窗口检测组件 不可用，使用进程检测方式等待游戏窗口...")
        for i in range(30):
            if stop_event.is_set():
                return False
            try:
                result = subprocess.run(
                    ['tasklist', '/fi', 'imagename eq YuanShen.exe', '/fo', 'csv', '/nh'],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
                    **_no_window_kwargs()
                )
                if 'YuanShen.exe' in result.stdout or 'GenshinImpact.exe' in result.stdout:
                    log_func("检测到游戏进程，等待窗口稳定...")
                    time.sleep(5)
                    return True
            except Exception:
                pass
            stop_event.wait(3)
        log_func("等待游戏超时（90秒）")
        return True

    start_t = time.time()
    _deadline = start_t + timeout_sec   # 可变截止时间：自救重启后会自动延长
    win = None

    # 阶段1：等待窗口出现
    # 踩坑：原来 sleep(5) 轮询 + 阶段2 固定 sleep(6)，导致首次截图最早在 12~17 秒之后，
    # 而原神首屏白屏只持续 1~3 秒 —— 白屏全程落在盲区里，on_white_detected 永远不触发，
    # BetterGI 只能等超时兜底启动。改为密集轮询（0.4s），窗口一出现就立刻进入截图。
    while time.time() < _deadline:
        if stop_event.is_set():
            return False
        for pat in ["原神", "YuanShen", "Genshin Impact"]:
            ws = gw.getWindowsWithTitle(pat)
            if ws:
                win = ws[0]
                break
        if win and win.width > 100:
            break
        time.sleep(0.4)

    if not win or win.width < 100:
        return False

    log_func(f"原神窗口已出现：宽 {win.width} 高 {win.height}")

    if on_window_appear:
        try:
            on_window_appear()
        except Exception:
            pass

    # 阶段2：窗口大小稳定
    # 不再固定 sleep(6)：密集采样，连续两次尺寸相同即认为稳定（上限 2.5 秒）。
    last_size = None
    stable = 0
    _size_deadline = time.time() + 2.5
    while stable < 1 and time.time() < min(_deadline, _size_deadline):
        if stop_event.is_set():
            return False
        time.sleep(0.2)
        try:
            for pat in ["原神", "YuanShen", "Genshin Impact"]:
                ws = gw.getWindowsWithTitle(pat)
                if ws:
                    # 排除 BetterGI 窗口
                    win = None
                    for w in ws:
                        t = w.title.lower()
                        if "bettergi" in t or "更好的原神" in w.title:
                            continue
                        win = w
                        break
                    if win:
                        break
            if not win:
                stable = 0
                continue
            cur = (win.width, win.height)
            if cur[0] < 100:
                continue
            if last_size and cur == last_size:
                stable += 1
                log_func(f"窗口稳定：{cur[0]}x{cur[1]}")
            else:
                last_size = cur
        except Exception:
            stable = 0

    # 尺寸在 2.5 秒内没有收敛也继续（尺寸稳定只是辅助信号，不能因此漏掉白屏）
    if stable < 1:
        log_func("窗口尺寸未在限定时间内稳定，直接进入截图检测")

    # 阶段3：截图色彩检测
    # 原神加载流程大体是: 白屏 → 复杂画面 → 白屏 → 复杂画面 → 游戏
    # 实际会有抖动和偏差：连续白屏、连续复杂、跳过一次白屏、持续复杂不变 等
    # 策略：用"白→彩"相位转换次数捕获整体流程，不要求严格交替
    # 去抖动(debouce)：连续 N 帧同色才确认相位切换，过滤单帧噪点
    DEBOUNCE = 2
    # 详细日志（调试用，默认关闭）
    # has_template = bool(loading_button_template and os.path.isfile(loading_button_template))
    # log_func(f"开始截图检测... (模板={'已加载' if has_template else '无'}, 去抖动={DEBOUNCE}帧, 阈值=0.55)")
    log_func("开始截图检测...")
    current_phase = None        # 已确认的相位: "white" / "color"
    phase_frame_count = 0       # 当前相位已确认的持续帧数
    white_to_color_count = 0    # 白→彩 转换次数
    color_to_white_count = 0    # 彩→白 转换次数（第二次白屏计数）
    white_count = 0             # 白屏确认累计次数（日志编号用，相位重置后继续递增）
    pending_phase = None        # 去抖动暂存
    pending_count = 0
    _white_triggered = False    # on_white_detected 只触发一次
    _first_color_done = False   # "第一次彩色"动作（点击/兜底启动/登录回调）是否已执行
    _black_frame_count = 0      # 连续黑帧计数（用于前台自救）
    _grab_fail = 0              # 连续抓屏失败次数（静默重试，避免瞬态失败刷日志）
    _click_thread = None        # 第一次彩色时启动的中心点击线程
    _click_stop = threading.Event()
    _click_result = {}           # 点击线程返回状态（timed_out 等）
    _click_start_time = 0.0      # 点击线程启动时间戳
    _click_enter_seen_t = 0.0    # 首次看到底部「点击进入」标识的时间戳（0=还没出现）
    _click_enter_checked_t = 0.0  # 上次「点击进入」OCR 检测时间戳（节流用）
    _click_enter_restarts = 0    # 因「点击进入」出现后仍进不去而重启 BetterGI 的次数
    _entering_game = False       # 已见到第二次白屏/第二次彩色 = 游戏正在进入，只等待不干预
    _entering_since = 0.0        # 进入加载（第二次白屏）的时间戳，用于加载超时判定
    _stuck_since = 0.0           # 首次"彩色但无游戏世界 UI"的时间戳（0=未开始计时）
    _stuck_restarts = 0          # 已自动重启 BetterGI 次数
    _last_restart_t = 0.0        # 上次自动重启时间戳（防抖）
    _last_probe_t = 0.0          # 上次 UI 投票识别时间戳
    _last_stuck_log_t = 0.0      # 上次"彩色无UI"日志时间戳（节流）
    _bg_alive_cache = {"t": 0.0, "alive": False}  # BetterGI 存活探测缓存（避免每次全进程扫描）

    def _detect_click_enter(win):
        """检测窗口底部中央是否出现「点击进入」文字标识。

        实测（1920x1080）：文字在底部半透明横条正中，垂直约 92%~96% 高度、水平居中。
        必须按窗口坐标单独截底部区域，不能用主循环的 arr —— 那里已去掉 8% 边距，
        底部横条连同文字被整条裁掉了（实测文字在 y≈1015，裁到 994 就没了）。
        它出现才说明游戏已加载完、可以进入，从这一刻给 BetterGI 的自动点击计时
        才有意义；旧实现从"第一次彩色"就计 15 秒，机器加载慢（大版本更新/资源
        修复）时画面还没出来就被判失败重启，越重启越乱。
        实测参数：灰度 + 放大 2 倍 + psm 7，识别为「点击进入」（偶成「总击进入」，
        故按关键词「进入」+ 文本长度兜底判定）。
        """
        try:
            if win is None:
                return False
            gw, gh = int(win.width), int(win.height)
            if gw < 320 or gh < 240:
                return False
            region = (win.left + int(gw * 0.30), win.top + int(gh * 0.90),
                      max(16, int(gw * 0.40)), max(12, int(gh * 0.09)))
            img = _grab_region_safe(region)
            if img is None:
                return False
            from PIL import Image as _PImg
            gray = img.convert("L")
            gray = gray.resize((gray.width * 2, gray.height * 2), _PImg.LANCZOS)
            arr8 = np.asarray(gray, dtype=np.uint8)
            txt = str(_lg_ocr(arr8, None, "chi_sim", 7, cfg=None) or "")
            txt = txt.replace(" ", "").replace("\n", "").strip()
            return ("进入" in txt) and len(txt) <= 12
        except Exception:
            return False

    _judge_shot_count = 0         # 本次等待已保存的诊断截图数量
    _judge_shot_dir = os.path.join(_DATA_DIR, "judge_debug")

    def _save_judge_shot(shot, tag):
        """保存进入判定失败时的窗口截图（限量），用于后续 UI 模板校准。"""
        nonlocal _judge_shot_count
        if shot is None or _judge_shot_count >= 6:
            return False
        try:
            os.makedirs(_judge_shot_dir, exist_ok=True)
            fp = os.path.join(_judge_shot_dir,
                              time.strftime("judge_%Y%m%d_%H%M%S_") + f"{tag}.png")
            shot.save(fp)
            _judge_shot_count += 1
            log_func(f"[进入判定] 诊断截图：{fp}")
            # 顺手清掉 7 天前的诊断截图：它们只是校 UI 模板用的，留着只占空间
            try:
                _cut = time.time() - 7 * 86400
                for _n in os.listdir(_judge_shot_dir):
                    if not _n.lower().endswith(".png"):
                        continue
                    _f2 = os.path.join(_judge_shot_dir, _n)
                    try:
                        if os.path.getmtime(_f2) < _cut:
                            os.remove(_f2)
                    except OSError:
                        pass
            except OSError:
                pass
            return True
        except Exception as e:
            log_func(f"[进入判定] 保存诊断截图失败：{e}")
            return False

    def _bettergi_alive():
        """带 5 秒缓存的 BetterGI 存活探测。"""
        now_ts = time.time()
        if now_ts - _bg_alive_cache["t"] >= 5.0:
            try:
                _bg_alive_cache["alive"] = bool(find_proc("BetterGI.exe"))
            except Exception:
                _bg_alive_cache["alive"] = False
            _bg_alive_cache["t"] = now_ts
        return _bg_alive_cache["alive"]

    # BetterGI 启动触发状态：首次白屏为主路径，第一次彩色为兜底（尽量避免走到兜底）
    _start_flags = {"white_fired": False, "white_done": False,
                    "fallback_fired": False, "white_t": 0.0}

    def _fire_bettergi_start(reason, fallback=False):
        """后台触发 on_white_detected（启动 BetterGI）。

        主路径 = 首次白屏；兜底 = 第一次彩色（仅当白屏没抓到、或白屏启动后进程又没了）。
        必须后台执行：回调内部要等启动日志确认（1~30 秒），同步跑会阻塞截图主循环，
        把紧接着的"第一次彩色"相位判定挤掉。
        """
        if not on_white_detected:
            return False
        key = "fallback_fired" if fallback else "white_fired"
        if _start_flags[key]:
            return False
        _start_flags[key] = True
        if not fallback:
            _start_flags["white_t"] = time.time()

        def _run(_cb=on_white_detected, _is_fallback=fallback):
            try:
                _cb()
            except Exception as e:
                log_func(f"{reason} 回调异常：{e}")
            finally:
                if not _is_fallback:
                    _start_flags["white_done"] = True

        log_func(f"{reason}，后台启动 BetterGI...")
        threading.Thread(target=_run, daemon=True,
                         name=("fallback-start-bettergi" if fallback
                               else "white-start-bettergi")).start()
        return True

    _boot_window = False  # 起步阶段标记（每帧刷新：尚未确认相位且未启动 BetterGI）

    while time.time() < _deadline:
        if stop_event.is_set():
            if _click_thread and _click_thread.is_alive():
                _click_stop.set()
                _click_thread.join(timeout=2)
            return False

        try:
            win = None  # 每轮重置：避免窗口短暂消失时复用上一轮的旧句柄截到黑帧
            for pat in ["原神", "YuanShen", "Genshin Impact"]:
                ws = gw.getWindowsWithTitle(pat)
                if ws:
                    # 排除 BetterGI 窗口（标题含"更好的原神"/"BetterGI"）
                    win = None
                    for w in ws:
                        t = w.title.lower()
                        if "bettergi" in t or "更好的原神" in w.title:
                            continue
                        win = w
                        break
                    if win:
                        break
            if not win or win.width < 100:
                # 游戏刚启动时窗口可能还没创建/尺寸极小（甚至 4x4），这里若按 5 秒等待，
                # 会整段吃掉首屏白屏（仅 1~3 秒），导致只能靠第一次彩色兜底启动 BetterGI。
                time.sleep(0.3)
                continue

            l, t, w, h = win.left, win.top, win.width, win.height
            m = int(min(w, h) * 0.08)
            region = (l + m, t + m, w - 2 * m, h - 2 * m)

            img = _grab_region_safe(region)
            if img is None:
                # 抓屏瞬态失败（游戏画面尚未渲染/正在切独占全屏/锁屏等）：静默重试，
                # 不刷"截图异常"，连续失败到第 3 次才提示一次，恢复后再提示一次
                _grab_fail += 1
                if _grab_fail == 3:
                    log_func("[截图] 连续抓屏失败（游戏画面可能尚未渲染完成/显示模式切换中），"
                             "已自动降级重试并继续等待")
                time.sleep(0.15)
                continue
            if _grab_fail >= 3:
                log_func(f"[截图] 抓屏已恢复（此前连续失败 {_grab_fail} 次）")
            _grab_fail = 0
            arr = np.array(img, dtype=np.float32)

            # 过滤截图抓帧失败产生的全黑/近黑帧（DirectX 渲染间隙的假帧）
            if np.mean(arr) < 10:
                log_func("[跳过] 疑似截图黑帧，忽略")
                # 前台自救：连续多帧黑帧说明游戏画面被切走（如 BetterGI 抢焦点），
                # 主动把游戏窗口拉回前台再继续检测
                _black_frame_count += 1
                if _black_frame_count >= 3:
                    log_func("[自救] 连续黑帧，尝试恢复原神窗口前台...")
                    try:
                        _restore_genshin_window()
                    except Exception:
                        pass
                    _black_frame_count = 0
                time.sleep(0.3)
                continue
            _black_frame_count = 0

            diff = np.sqrt(np.sum((arr - 255.0) ** 2, axis=2))
            white_ratio = np.mean(diff < 40)
            color_std = float(np.std(arr))

            # 起步阶段（尚未出现过第一次彩色）：首屏白屏窗口只有 1~3 秒，
            # 可采样帧数极少，此时按常规阈值(0.55)+2帧去抖容易整段漏判（漏判后相位被锁定
            # 为 color，白屏阈值升到 0.7，整段白屏再也不可能被判出来，只能等第一次彩色兜底）。
            # 这里放宽：阈值 0.35 + 单帧确认 + 加密采样。误判代价仅是提前启动 BetterGI
            # （本来就要启动），远小于漏判代价。
            # 注意条件不能再带 current_phase is None：白屏一确认 current_phase 就变 "white"，
            # 宽松档会立刻关闭，导致最关键的"第一次彩色"反而用 2 帧去抖 + 0.3s 采样
            # （实测多等约 0.5 秒）。而白屏→彩色本身要 white_ratio<=0.3，门槛并未放松，
            # 单帧确认不会误判。
            _boot_window = (white_to_color_count == 0)

            # 迟滞阈值：当前相位用不同门槛，避免个别帧误判导致相位反复横跳
            if current_phase is None:
                is_white = white_ratio > (0.35 if _boot_window else 0.55)
            elif current_phase == "white":
                is_white = white_ratio > 0.3   # 已是白屏，需大幅下降才认为进入彩色
            else:
                is_white = white_ratio > 0.7   # 已是彩色，需大幅上升才认为回到白屏
            raw_phase = "white" if is_white else "color"

            # # 原始帧数据日志（调试用，默认关闭）
            # log_func(f"[帧] 白像素比={white_ratio:.3f} 色彩度={color_std:.0f} → raw={raw_phase} "
            #          f"pending={pending_phase}#{pending_count} current={current_phase}#{phase_frame_count}")

            # --- 去抖动：连续 N 帧同色才确认相位切换 ---
            # 起步阶段单帧即确认（首屏白屏太短，等 2 帧就会漏掉整段）
            _debounce_need = 1 if _boot_window else DEBOUNCE
            if raw_phase == pending_phase:
                pending_count += 1
            else:
                pending_phase = raw_phase
                pending_count = 1

            if pending_count < _debounce_need:
                time.sleep(0.15 if _boot_window else 0.3)
                continue  # 未确认，跳过本帧判定

            # 已确认，更新相位
            if pending_phase != current_phase:
                # log_func(f"[相位切换] {current_phase} → {pending_phase} (持续{pending_count}帧确认)")
                if pending_phase == "color" and current_phase == "white":
                    white_to_color_count += 1
                    _first_color_done = True
                    log_func(f"[相位] 第{white_to_color_count}次 白屏→彩色 "
                             f"(色彩度 {color_std:.0f}, 持续{pending_count}帧确认)")
                    # 第一彩屏回调：在此执行登录等操作
                    if white_to_color_count == 1 and on_first_color_detected:
                        log_func("检测到第一次彩色，触发登录回调...")
                        try:
                            on_first_color_detected()
                        except Exception as e:
                            log_func(f"on_first_color_detected 回调异常：{e}")
                        # 回调期间截了几分钟图，相位已过时，重置从头检测
                        log_func("登录回调完成，重置相位检测...")
                        current_phase = None
                        phase_frame_count = 0
                        pending_phase = None
                        pending_count = 0
                    # 兜底：首屏白屏没抓到（或白屏启动了但进程随后消失）时，
                    # 才在第一次彩色补一次启动。白屏路径正常时这里不会触发。
                    if white_to_color_count == 1 and on_white_detected and not _start_flags["fallback_fired"]:
                        _missed = not _start_flags["white_fired"]
                        # 白屏启动已结束但进程不在，或白屏启动超过 5 秒进程仍不在
                        # （启动中卡住/秒退），都视为没起来，走兜底
                        _elapsed = time.time() - _start_flags["white_t"]
                        _died = (_start_flags["white_fired"]
                                 and (_start_flags["white_done"] or _elapsed >= 5.0)
                                 and not _bettergi_alive())
                        if _missed or _died:
                            _fire_bettergi_start(
                                "首屏白屏未捕获，改为第一次彩色兜底启动" if _missed
                                else "白屏启动后 BetterGI 未存活，改为第一次彩色兜底启动",
                                fallback=True)
                    if click_on_first_color and white_to_color_count == 1 and not _click_thread:
                        _click_stop.clear()
                        _click_result = {}
                        _click_start_time = time.time()
                        _click_thread = threading.Thread(
                            target=_click_game_center,
                            args=(_click_stop, log_func, win, 1.5),
                            kwargs={"click_timeout_sec": click_timeout_sec,
                                    "click_result": _click_result,
                                    "pause_event": pause_event},
                            daemon=True
                        )
                        _click_thread.start()
                        log_func("检测到第一次彩色，开始循环点击游戏窗口中心")
                    # 第二次彩色也停点击：正常情况下第二次白屏已停，
                    # 这里防相位抖动/漏帧导致第二段白屏没被判定时的意外连点
                    # 第二次彩色 = 已经进入游戏（画面已切到游戏世界）：只等待界面识别
                    if white_to_color_count >= 2:
                        if not _entering_game:
                            _entering_game = True
                            _entering_since = time.time()
                            log_func("检测到第二次彩色：已进入游戏，停止点击与重启判定，只等待界面识别")
                        _click_enter_seen_t = 0.0
                        _click_enter_checked_t = 0.0
                        _stuck_since = 0.0
                    if white_to_color_count >= 2 and _click_thread and _click_thread.is_alive():
                        _click_stop.set()
                        _click_thread.join(timeout=2)
                        _click_thread = None
                        log_func("检测到第二次彩色，停止中心点击（防意外）")
                elif (pending_phase == "color" and current_phase is None
                        and white_to_color_count == 0 and not _first_color_done):
                    # 首帧即彩色：首屏白屏整段漏判（窗口出现太晚 / 白屏期被抓成黑帧被跳过），
                    # 相位直接从 None 锁到 color，white_to_color_count 永远是 0 ——
                    # 于是"第一次彩色"该做的三件事（兜底启动 BetterGI、中心点击、登录回调）
                    # 一件都不会触发，只能干等 UI 投票识别或 300 秒总超时。
                    # 这里把"首帧彩色"等价当作第一次彩色处理；先用 UI 投票做保护，
                    # 画面已在游戏世界（如复用已在运行的实例）就什么都不做，避免乱点。
                    log_func(f"[相位] 彩色 (首帧即彩色/相位已重置，白屏未捕获, "
                             f"色彩度 {color_std:.0f}, 持续{pending_count}帧确认)")
                    _guard_entered = False
                    try:
                        _gv, _ginfo, _gentered, _gshot, _gcore = _probe_game_world_ui(win)
                        if _gv is not None:
                            log_func(f"[首帧彩色] {_ginfo}")
                        _guard_entered = (_gentered is True)
                    except Exception as _ge:
                        log_func(f"[首帧彩色] UI 保护检查异常：{_ge}")
                    _first_color_done = True
                    if _guard_entered:
                        log_func("[首帧彩色] 画面已在游戏世界，跳过点击与兜底启动")
                    else:
                        # 与"首屏白屏没抓到"等价：兜底启动 BetterGI
                        if on_white_detected and not _start_flags["fallback_fired"]:
                            _fire_bettergi_start(
                                "首屏白屏未捕获（首帧即彩色），改为兜底启动", fallback=True)
                        if click_on_first_color and not _click_thread:
                            _click_stop.clear()
                            _click_result = {}
                            _click_start_time = time.time()
                            _click_thread = threading.Thread(
                                target=_click_game_center,
                                args=(_click_stop, log_func, win, 1.5),
                                kwargs={"click_timeout_sec": click_timeout_sec,
                                        "click_result": _click_result,
                                        "pause_event": pause_event},
                                daemon=True
                            )
                            _click_thread.start()
                            log_func("首帧即彩色，开始循环点击游戏窗口中心")
                elif pending_phase == "white":
                    white_count += 1
                    if current_phase == "color":
                        color_to_white_count += 1
                        log_func(f"[相位] 第{white_count}次 白屏 (彩色→白屏, "
                                 f"白像素比 {white_ratio * 100:.1f}%, 持续{pending_count}帧确认)")
                    elif current_phase is None:
                        log_func(f"[相位] 第{white_count}次 白屏 (起始, "
                                 f"白像素比 {white_ratio * 100:.1f}%, 持续{pending_count}帧确认)")
                    # 第二次白屏 = 游戏已经开始加载进入游戏世界：只等待，不点屏幕，
                    # 也不重启 BetterGI（此时重启会把正在加载的游戏打断，越弄越慢）
                    if white_to_color_count >= 1:
                        if not _entering_game:
                            _entering_game = True
                            _entering_since = time.time()
                            log_func("检测到第二次白屏：游戏已在加载进入，停止点击与重启判定，只等待进入")
                        _click_enter_seen_t = 0.0
                        _click_enter_checked_t = 0.0
                        _stuck_since = 0.0
                    if click_on_first_color and white_to_color_count >= 1 and _click_thread and _click_thread.is_alive():
                        _click_stop.set()
                        _click_thread.join(timeout=2)
                        _click_thread = None
                        log_func("检测到第二次白屏，停止中心点击")
                    if not _white_triggered:
                        # 首次确认白屏：主路径启动 BetterGI（后台执行，不阻塞截图）
                        _white_triggered = True
                        if _start_flags["fallback_fired"]:
                            # 首帧即彩色已兜底启动过，避免"先彩色后白屏"再启动一次
                            log_func("已按首帧彩色兜底启动过 BetterGI，跳过首次白屏重复启动")
                        else:
                            _fire_bettergi_start("首次白屏")
                current_phase = pending_phase
                phase_frame_count = pending_count
            else:
                phase_frame_count = pending_count

            # --- 进入判定（仅彩色相位）：彩色 + 游戏世界 UI 才算进入 ---
            # 彩色但无对应 UI = 仍停在大门/加载画面（未进入游戏）；
            # 长期停住 → 疑似 BetterGI 未启动/报错/未自动点进 → 重启 BetterGI 自救
            if not is_white and phase_frame_count >= 4:
                now = time.time()
                # 底部「点击进入」：出现才算游戏已可进入，重启计时从这里开始
                if (not _click_enter_seen_t
                        and not _entering_game
                        and (now - _click_enter_checked_t) >= 2.0):
                    _click_enter_checked_t = now
                    if _detect_click_enter(win):
                        _click_enter_seen_t = now
                        log_func(f"[进入判定] 画面底部出现「点击进入」标识，开始计时："
                                 f"{int(click_enter_grace_sec)} 秒内未进入游戏才重启 BetterGI")
                if now - _last_probe_t >= ui_probe_interval:
                    _last_probe_t = now
                    vote, info, entered, _shot, _core_hits = _probe_game_world_ui(win)
                    if vote is None:
                        log_func(f"[进入判定] 无法识别：{info}")
                    elif entered is True:
                        log_func(f"[进入判定] {info} → 已进入游戏世界")
                        time.sleep(1)
                        if _click_thread and _click_thread.is_alive():
                            _click_stop.set()
                            _click_thread.join(timeout=2)
                        return True
                    else:
                        # 已看到部分游戏世界 UI（核心特征命中 1 个）= 画面已进主界面但被遮挡/
                        # 正在过场动画/UI 隐藏，不能算"卡在大门"，只延后重启，避免误杀
                        _win_active = True
                        try:
                            _win_active = bool(getattr(win, "isActive", True))
                        except Exception:
                            _win_active = True
                        # 日志节流：首次立即打印，之后每 15 秒最多一条，避免刷屏
                        if now - _last_stuck_log_t >= 15.0:
                            _last_stuck_log_t = now
                            # 有核心命中但判否时最有价值，存一份诊断截图用于重裁模板
                            if _core_hits >= 1 and _save_judge_shot(_shot, f"vote{vote}_core{_core_hits}"):
                                log_func("[进入判定] 已保存诊断截图（用于校准 UI 模板）")
                            if _win_active:
                                log_func(f"[进入判定] {info} → 彩色但无游戏世界 UI，仍在门口/加载画面")
                                if _check_loading_button(arr):
                                    log_func("检测到加载画面关闭按钮，继续等待...")
                            else:
                                log_func(f"[进入判定] {info} → 彩色但无游戏世界 UI；"
                                         "游戏窗口不在前台（切到桌面/被遮挡），暂不判定卡住")
                        if _win_active:
                            if _stuck_since == 0.0:
                                _stuck_since = now
                            stuck_elapsed = now - _stuck_since
                        else:
                            _stuck_since = 0.0
                            stuck_elapsed = 0.0
                        bg_alive = _bettergi_alive()
                        need_sec = stuck_restart_sec if bg_alive else min(20.0, stuck_restart_sec)
                        if _core_hits >= 1:
                            need_sec *= 1.5      # 已见到游戏 UI，放宽再判卡住
                        if (stuck_elapsed >= need_sec
                                and not _entering_game
                                and _stuck_restarts < max_stuck_restarts
                                and (now - _last_restart_t) >= stuck_restart_sec):
                            _stuck_restarts += 1
                            _last_restart_t = now
                            log_func(f"[!] 彩色画面已持续 {int(stuck_elapsed)} 秒未进入游戏"
                                     f"（BetterGI {'运行中' if bg_alive else '未运行'}），"
                                     f"疑似未启动/报错/未自动点进，重启 BetterGI "
                                     f"（第 {_stuck_restarts}/{max_stuck_restarts} 次）...")
                            # 不再强杀游戏进程：被杀后 BetterGI 要重走登录+素材加载，
                            # 实测更容易反复卡在大门；只重启 BetterGI 让它重新点进
                            cb = on_stuck_restart or on_click_timeout
                            if cb:
                                try:
                                    cb()
                                except Exception as e:
                                    log_func(f"on_stuck_restart 回调异常：{e}")
                            else:
                                log_func("[!] 未提供重启回调，仅记录日志，不执行重启")
                            # 重启后 BetterGI 会重新走登录与点进流程，重置相位/点击状态
                            _stuck_since = time.time()
                            _last_probe_t = time.time()
                            _last_stuck_log_t = 0.0          # 新一轮判定首条日志立即打印
                            _bg_alive_cache["t"] = 0.0       # 失效存活缓存，重启后重新探测
                            # 重启后需要重新登录/重新启动游戏，延长截止时间，避免自救刚做完就被总超时掐断
                            _deadline = max(_deadline, time.time() + restart_grace_sec)
                            log_func(f"[进入判定] 自救后继续等待进入游戏（剩余预算 {int(_deadline - time.time())} 秒）")
                            current_phase = None
                            pending_phase = None
                            pending_count = 0
                            phase_frame_count = 0
                            white_to_color_count = 0
                            _first_color_done = False   # 自救后允许重新走一次"第一次彩色"补触发
                            _click_enter_seen_t = 0.0     # 自救后重新等底部「点击进入」
                            _click_enter_checked_t = 0.0
                            _entering_game = False        # 自救后重新按新流程判定
                            _entering_since = 0.0
                            if _click_thread and _click_thread.is_alive():
                                _click_stop.set()
                                _click_thread.join(timeout=2)
                                _click_thread = None
                    # 识别模块缺失时的旧策略兜底（白→彩>=2 且无加载按钮）
                    if (vote is None and not HAS_UWJ and white_to_color_count >= 2
                            and phase_frame_count >= 12 and not _check_loading_button(arr)):
                        time.sleep(2)
                        log_func("游戏已进入（旧策略：白→彩≥2 且无加载按钮）")
                        if _click_thread and _click_thread.is_alive():
                            _click_stop.set()
                            _click_thread.join(timeout=2)
                        return True

        except Exception as e:
            log_func(f"截图异常：{e}")

        # --- 加载上限：第二次白屏后仍进不去，基本只有停服/断网两种可能 ---
        # 这时重启 BetterGI 没用（网络/服务器不通），只会把整轮拖成反复重启。
        if (_entering_game and _entering_since
                and (time.time() - _entering_since) > enter_game_timeout_sec):
            log_func(f"[!] 第二次白屏后已加载 {int(time.time() - _entering_since)} 秒仍无法进入游戏，"
                     f"疑似停服或网络异常，不再重启 BetterGI，判定本账号无法进入")
            if _click_thread and _click_thread.is_alive():
                _click_stop.set()
                _click_thread.join(timeout=2)
                _click_thread = None
            return False

        # --- 重启判据：底部「点击进入」已出现，过了宽限秒数仍没进游戏 ---
        # 旧实现从"第一次彩色"起算 15 秒，加载慢（大版本更新/资源修复）时会误判
        # BetterGI 失败、反复重启；改以底部「点击进入」标识为计时起点。
        if (not _entering_game
                and _click_enter_seen_t
                and (time.time() - _click_enter_seen_t) > click_enter_grace_sec
                and _click_enter_restarts < max_stuck_restarts):
            _waited = int(time.time() - _click_enter_seen_t)
            _click_enter_restarts += 1
            _last_restart_t = time.time()
            log_func(f"[!] 底部「点击进入」已出现 {_waited} 秒仍未进入游戏，"
                     f"疑似 BetterGI 未自动点进，重启 BetterGI"
                     f"（第 {_click_enter_restarts}/{max_stuck_restarts} 次）")
            if _click_thread and _click_thread.is_alive():
                _click_stop.set()
                _click_thread.join(timeout=2)
                _click_thread = None
            # 重置相位与标识状态：重启后重新走一遍白→彩与「点击进入」检测
            white_to_color_count = 0
            _first_color_done = False
            _click_start_time = 0.0
            _click_enter_seen_t = 0.0
            _click_enter_checked_t = 0.0
            current_phase = None
            pending_phase = None
            pending_count = 0
            phase_frame_count = 0
            _deadline = max(_deadline, time.time() + restart_grace_sec)
            if on_click_timeout:
                try:
                    on_click_timeout()
                except Exception as e:
                    log_func(f"on_click_timeout 回调异常：{e}")

        # 起步阶段加密采样（0.15s），提高抓住首屏白屏的概率；其余阶段 0.3s
        time.sleep(0.15 if _boot_window else 0.3)

    log_func("[!] 截图检测超时")
    if _click_thread and _click_thread.is_alive():
        _click_stop.set()
        _click_thread.join(timeout=2)
    return False




def _run_checkin(log_func=None, stop_event=None, pause_event=None):
    """通过 TeyvatGuide 执行多账号米游社签到（CDP WebSocket 注入方案）。

    流程：启动 TeyvatGuide → 等待 CDP 端口 → 连接 WebSocket →
          通过 Runtime.evaluate 导航到实用脚本 → 点击一键执行全部账号

    参数:
        log_func: 日志回调函数
        stop_event: threading.Event，set 时中断签到流程并返回 False
        pause_event: threading.Event，set=运行 / clear=暂停
    返回 True/False。
    """
    def log(msg):
        if log_func:
            log_func(msg)

    def _should_stop():
        return stop_event and stop_event.is_set()

    def _sleep(seconds):
        """可中断的 sleep：每 0.5 秒检查 stop_event 和 pause_event"""
        for _ in range(int(seconds * 2)):
            if _should_stop():
                return True
            if pause_event:
                pause_event.wait(0.5)
            time.sleep(0.5)
        return False

    # ---- CDP 辅助函数 ----
    try:
        import websocket
    except ImportError:
        log("[签到] [!] 缺少 websocket-client 组件，需要先安装")
        return False

    try:
        import requests as _requests
    except ImportError:
        log("[签到] [!] requests 未安装，请执行：pip install requests")
        return False

    def _cdp_get_targets(timeout=10):
        """获取所有 CDP 调试目标。

        0.14.3 起 WebView2 双栈分工（Clash Verge 占 127.0.0.1、TG 占 [::1]），
        只查 127.0.0.1 会拿到别的 Tauri 应用，这里两个回环地址都查并去重。
        """
        merged, seen = [], set()
        for base in TG_CDP_BASES:
            resp = _tg_cdp_get(_requests, base + "/json", timeout=timeout)
            if resp is None or getattr(resp, "status_code", 0) != 200:
                continue
            try:
                for t in resp.json():
                    k = t.get("webSocketDebuggerUrl") or ""
                    if k and k not in seen:
                        seen.add(k)
                        merged.append(t)
            except Exception:
                continue
        return merged

    def _cdp_send(ws_conn, method, params=None, timeout=20):
        """发送 CDP 命令并等待匹配 id 的响应。"""
        msg_id = int(time.time() * 1000) % 999999
        msg = json.dumps({"id": msg_id, "method": method, "params": params or {}})
        try:
            ws_conn.send(msg)
        except Exception as e:
            log(f"[签到] [!] 向页面发送指令失败：{e}")
            return None

        deadline = time.time() + timeout
        while time.time() < deadline:
            if _should_stop():
                return None
            try:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                ws_conn.settimeout(remaining)
                raw = ws_conn.recv()
                resp = json.loads(raw)
                if resp.get("id") == msg_id:
                    return resp.get("result")
            except websocket.WebSocketTimeoutException:
                break
            except OSError:
                break
            except Exception as e:
                log(f"[签到] [!] 读取页面返回结果出错：{e}")
                break
        return None

    def _cdp_evaluate(ws_conn, expression, timeout=20):
        """执行 JavaScript 表达式并返回结果。"""
        result = _cdp_send(ws_conn, "Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
        }, timeout=timeout)
        if result is None:
            return None
        return result.get("result", {}).get("value")

    def _drain_events(ws_conn, duration=1.0):
        """排空 WebSocket 缓冲中的残留事件。"""
        deadline = time.time() + duration
        try:
            ws_conn.settimeout(0.3)
            while time.time() < deadline:
                try:
                    ws_conn.recv()
                except websocket.WebSocketTimeoutException:
                    break
                except Exception:
                    break
        except Exception:
            pass

    def _cdp_collect_console(ws_conn, duration=10.0):
        """收集指定时间内 Runtime.consoleAPICalled 事件中的控制台消息。"""
        messages = []
        deadline = time.time() + duration
        try:
            ws_conn.settimeout(0.5)
        except Exception:
            pass
        while time.time() < deadline:
            if _should_stop():
                break
            try:
                remaining = max(0.1, deadline - time.time())
                ws_conn.settimeout(min(remaining, 1.0))
                raw = ws_conn.recv()
                msg = json.loads(raw)
                if msg.get("method") == "Runtime.consoleAPICalled":
                    args = msg.get("params", {}).get("args", [])
                    texts = []
                    for a in (args or []):
                        if a.get("type") == "string":
                            texts.append(a.get("value", ""))
                        else:
                            desc = a.get("description", "")
                            if desc:
                                texts.append(desc)
                    if texts:
                        messages.append(" ".join(texts))
            except websocket.WebSocketTimeoutException:
                continue
            except OSError:
                break
            except Exception:
                continue
        return messages

    # ============================================================
    # 主流程
    # ============================================================
    # ---- 启动 TeyvatGuide（防重复）----
    if find_proc("TeyvatGuide.exe"):
        log("[签到] TeyvatGuide 已在运行，跳过启动")
        hwnd = find_and_activate_window_by_process("TeyvatGuide.exe")
        if hwnd:
            log("[签到] TeyvatGuide 窗口已置顶")
        else:
            log("[签到] 未找到 TeyvatGuide 窗口（可能已最小化到托盘）")
    else:
        log("[签到] 正在启动 TeyvatGuide...")
        tg_app_id = get_teyvatguide_app_id()
        try:
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{tg_app_id}"],
                **_no_window_kwargs(),
            )
        except Exception as e:
            log(f"[签到] [!] 启动 TeyvatGuide 失败：{e}")
            return False

    if _should_stop():
        log("[签到] 用户取消，签到终止")
        return False

    # ---- 等待 CDP 端口就绪（IPv6/IPv4 双栈）----
    log("[签到] 等待调试端口（[::1] / 127.0.0.1，最多 120 秒）...")
    cdp_ready = False
    for attempt in range(60):
        if _should_stop():
            log("[签到] 用户取消，签到终止")
            return False
        for base in TG_CDP_BASES:
            resp = _tg_cdp_get(_requests, base + "/json/version", timeout=2)
            if resp is not None and getattr(resp, "status_code", 0) == 200:
                cdp_ready = True
                break
        if cdp_ready:
            log(f"[签到] 调试端口就绪 (第 {attempt+1} 次尝试)")
            break
        _sleep(2)

    if not cdp_ready:
        log("[签到] [!] 调试端口 9222 超时未就绪（120 秒）")
        log("[签到] 请确认已设置环境变量：WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9222 --remote-allow-origins=*")
        log("[签到] 或以管理员身份运行：setx WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS \"--remote-debugging-port=9222 --remote-allow-origins=*\"")
        return False

    # 等待 TeyvatGuide 完全加载（WebView2 初始化需要时间）
    log("[签到] 等待 TeyvatGuide 界面加载完成...")
    _sleep(5)

    if _should_stop():
        log("[签到] 用户取消，签到终止")
        return False

    # ---- 查找 TeyvatGuide 页面 ----
    log("[签到] 查找 TeyvatGuide 的网页页面...")
    ws_url = None
    for retry in range(10):
        if _should_stop():
            return False
        try:
            targets = _cdp_get_targets(timeout=5)
            for t in targets:
                if t.get("type") != "page":
                    continue
                if "tauri.localhost" not in (t.get("url") or ""):
                    continue
                # 同一个端口上可能还挂着别的 Tauri 应用（例如 Clash Verge），
                # 必须按页面标题二次确认，否则会往错误的应用里注入脚本。
                if "teyvat" not in str(t.get("title") or "").lower():
                    continue
                ws_url = t["webSocketDebuggerUrl"]
                log(f"[签到] 找到 TeyvatGuide 页面：{t.get('title')} / {t['url']}")
                break
            if ws_url:
                break
            log(f"[签到] 未找到 TeyvatGuide 的网页页面（第 {retry+1} 次，共 10 次），页面数：{len(targets)}")
        except Exception as e:
            log(f"[签到] 查询 网页页面异常：{e} （第 {retry+1} 次，共 10 次）")
        _sleep(2)
    else:
        log("[签到] [!] 未找到 TeyvatGuide 页面，请确认 TeyvatGuide 已启动并处于前台")
        return False

    # ---- 连接 WebSocket ----
    log("[签到] 连接 TeyvatGuide 页面...")
    ws = _ws_connect_with_retry(ws_url, log_func=log, tries=3, timeout=15, tag="[签到]")
    if ws is None:
        return False

    try:
        # 启用 Runtime 域
        log("[签到] 启用页面脚本执行能力...")
        if _cdp_send(ws, "Runtime.enable") is None:
            log("[签到] [!] 启用页面脚本执行能力失败（页面没有返回成功）")
            ws.close()
            return False

        # 排空初始化事件
        _drain_events(ws, 1.5)

        # ---- Step 1: 导航到「实用脚本」 ----
        log("[签到] 导航到「实用脚本」页面...")
        _cdp_evaluate(ws, 'window.location.href = "/user/scripts"', timeout=10)

        # 等待 SPA 路由切换 + 页面渲染
        for _ in range(15):  # 最多等 30 秒
            if _should_stop():
                ws.close()
                return False
            _sleep(2)
            url_val = _cdp_evaluate(ws, "window.location.href", timeout=5)
            if url_val and "/user/scripts" in str(url_val):
                log(f"[签到] 已到达：{url_val}")
                break
        else:
            log("[签到] [!] 导航到实用脚本页面超时")
            ws.close()
            return False

        if _should_stop():
            ws.close()
            return False

        # ---- Step 2: 点击「一键执行全部账号」 ----
        log("[签到] 查找「一键执行全部账号」按钮...")

        click_js = """(function() {
    var buttons = document.querySelectorAll('button');
    for (var i = 0; i < buttons.length; i++) {
        var text = (buttons[i].textContent || '').trim();
        if (text === '一键执行全部账号') {
            buttons[i].click();
            return JSON.stringify({clicked: true, text: text});
        }
    }
    return JSON.stringify({clicked: false, buttonCount: buttons.length});
})()"""

        click_result = _cdp_evaluate(ws, click_js, timeout=20)
        log(f"[签到] 点击按钮结果：{click_result}")

        if click_result:
            try:
                click_data = json.loads(click_result)
                if not click_data.get("clicked"):
                    log(f"[签到] [!] 未找到「一键执行全部账号」按钮 (找到 {click_data.get('buttonCount', 0)} 个按钮)")
                    ws.close()
                    return False
            except json.JSONDecodeError:
                pass

        log("[签到] 已点击「一键执行全部账号」")

        if _should_stop():
            ws.close()
            return False

        # ---- Step 3: 轮询 DOM 日志区确认签到真正完成 ----
        log("[签到] 等待签到完成（反复读取页面上的日志区，最多 180 秒）...")

        def _cdp_poll_completion(ws_conn, timeout=180, quiet_time=30):
            """轮询 DOM 日志区 + 控制台，等待签到真正完成。

            检测策略（任一满足即判定完成）：
            1. DOM 日志区（.tuso-log）出现「所有账号已执行完毕」
            2. DOM 日志区出现「全量执行 END」（兜底检测）
            3. 连续 quiet_time 秒无新的 [TGHttps] 控制台消息（最终兜底）
            返回 (completed, reason)。
            """
            check_interval = 3
            last_activity = time.time()
            has_seen_activity = False
            total_rounds = timeout // check_interval

            for i in range(total_rounds):
                if _should_stop():
                    return False, "用户取消"

                # 检查 DOM 日志区
                signal = _cdp_evaluate(ws_conn, """
                (function(){
                    var logs = document.querySelectorAll('.tuso-log');
                    for(var i=0; i<logs.length; i++){
                        var tc = logs[i].textContent;
                        if(tc.indexOf('所有账号已执行完毕') >= 0) return 'all_done';
                        if(tc.indexOf('全量执行 END') >= 0) return 'end';
                    }
                    return '';
                })()
                """, timeout=5)

                if signal == 'all_done':
                    return True, "检测到「所有账号已执行完毕」"
                elif signal == 'end':
                    return True, "检测到「全量执行 END」"

                # 收集控制台消息
                console_msgs = _cdp_collect_console(ws_conn, check_interval)
                signin_count = sum(1 for m in console_msgs if "[TGHttps]" in m)

                if signin_count > 0:
                    has_seen_activity = True
                    last_activity = time.time()

                # 检查静默超时（有活动后连续无活动 → 完成）
                if has_seen_activity and time.time() - last_activity > quiet_time:
                    return True, f"签到 API 已静默 {quiet_time} 秒"

                # 进度日志
                if i > 0 and i % 10 == 0:
                    elapsed = (i + 1) * check_interval
                    log(f"[签到] 等待中... ({elapsed}s/{timeout}s)")

            # 超时
            if has_seen_activity:
                return True, "超时（检测到签到活动，判定完成）"
            return True, "超时（未检测到明确完成信号，判定完成）"

        completed, reason = _cdp_poll_completion(ws)
        log(f"[签到] {reason}")
        if not completed:
            ws.close()
            return False

        # ---- 读取 TeyvatGuide 本地日志（若已配置路径） ----
        _cfg = load_config()
        tg_log_path = _cfg.get("teyvatguide", {}).get("log_path", "")
        if tg_log_path and os.path.isdir(tg_log_path):
            from datetime import datetime
            today_str = datetime.now().strftime("%Y-%m-%d")
            log_file = os.path.join(tg_log_path, f"{today_str}.log")
            if os.path.isfile(log_file):
                log("[签到] --- TG 本地日志验证 ---")
                try:
                    with open(log_file, "r", encoding="utf-8", errors="ignore") as f:
                        lines = f.readlines()
                    # 只取本次签到相关的行（倒序查找最后一次"全量执行"后的内容）
                    relevant = []
                    in_last_run = False
                    for line in reversed(lines):
                        if "全量执行 END" in line:
                            in_last_run = True
                            continue
                        if "全量执行 START" in line:
                            break
                        if in_last_run:
                            relevant.append(line.strip())
                    if relevant:
                        relevant.reverse()
                        for line in relevant:
                            _clean = _strip_tg_source_tag(line)
                            if not _clean:
                                continue
                            log(f"[TeyvatGuide] {_clean}")
                    else:
                        log("[签到] TG 日志未找到本次签到记录")
                except Exception as e:
                    log(f"[签到] 读取 TG 日志异常：{e}")
            else:
                log(f"[签到] TG 日志文件不存在：{log_file}")
            log("[签到] --- TG 本地日志验证结束 ---")

        ws.close()
        return True

    except Exception as e:
        log(f"[签到] [!] 页面操作出错：{e}")
        import traceback
        log(f"[签到] 详细：{traceback.format_exc()}")
        try:
            ws.close()
        except Exception:
            pass
        return False


# TeyvatGuide 日志行里的脚本来源标记，形如
#   [webview::e.Script@http://tauri.localhost/assets/TGHttps-t7Nw3BDJ.js:3:50398]
# 对使用者没有信息量且极长，转发到本项目日志前统一剥离：只删标记本身，
# 时间、级别、正文原样保留。
_TG_SRC_TAG_RE = re.compile(r"\[webview::[^\]]*\]\s*")
_TG_SRC_TAG_LOOSE_RE = re.compile(r"\[[^\]]*@https?://tauri\.localhost[^\]]*\]\s*")
# 剥完只剩时间/级别标签的行（如 "[2026-11-19][11:08:48][INFO]"），没有正文可看
_TG_ONLY_TAGS_RE = re.compile(r"(?:\[[^\]]*\]\s*)+")


def _strip_tg_source_tag(line):
    """剥离 TeyvatGuide 日志中的脚本来源标记（webview::xxx@tauri.localhost/...:行:列）。

    剥完只剩标签没有正文时返回空串，调用方据此跳过该行；其余内容原样保留。
    """
    if not line:
        return ""
    s = _TG_SRC_TAG_RE.sub("", line)
    if s == line:
        # 兜底：不带 webview:: 前缀、但同样挂着 tauri.localhost 地址的变体
        s = _TG_SRC_TAG_LOOSE_RE.sub("", s)
    s = s.strip()
    if not s or _TG_ONLY_TAGS_RE.fullmatch(s):
        return ""
    return s


def _run_hutao_checkin(log_func=None, stop_event=None, accounts=None, pause_event=None,
                       result_out=None, keep_genshin_minimized=False):
    """胡桃工具箱签到（UIA 方式）：逐个账号切换并签到

    内部顺序即「打开胡桃 → 等加载 → 检查账号（不匹配则切号）→ 回首页 → 执行签到」。

    result_out: 可选 dict，签到成功时回填本次链路已确认的状态，供紧随其后的
                「启动游戏」直接衔接使用，避免再做一遍窗口激活与账号轮询：
                  {"account": 最后确认的账号名, "hwnd": 胡桃窗口句柄}
                账号名是签到前经 wait_hutao_account_ready / 切号校验确认过的目标账号，
                未确认成功时不写入，调用方据此回落完整核验。
    keep_genshin_minimized: True 时签到全程不把原神窗口还原成可见（调用方已先最小化
                游戏、并会在签到结束后统一恢复）。默认 False 维持老行为。
    """
    import time
    import uiautomation as auto
    import pythoncom
    pythoncom.CoInitialize()

    def log(msg):
        if log_func:
            log_func(msg)

    def _should_stop():
        return stop_event and stop_event.is_set()

    def _sleep(seconds):
        """可中断的 sleep：每 0.5 秒检查 stop_event 和 pause_event"""
        for _ in range(int(seconds * 2)):
            if _should_stop():
                return True
            if pause_event:
                pause_event.wait(0.5)
            time.sleep(0.5)
        return False

    def _find_checkin_button(window):
        """在当前窗口中精确查找 name='签到' 的 ButtonControl，返回 (control, is_enabled) 或 None"""
        try:
            # 先定位内容区 PaneControl (DesktopChildSiteBridge)
            content_pane = None
            for child in window.GetChildren():
                if child.ClassName == "Microsoft.UI.Content.DesktopChildSiteBridge":
                    content_pane = child
                    break
            search_root = content_pane if content_pane else window
            _cands = []
            for control, depth in auto.WalkControl(search_root, maxDepth=12):
                if control.ControlTypeName == "ButtonControl":
                    name = control.Name or ""
                    if name == "签到":
                        _cands.append(control)
                        if len(_cands) >= 4:
                            break
            if _cands:
                # 同名控件可能存在不可见占位残留（rect 全 0、IsEnabled=False），
                # 优先挑选可见且有实际面积的那个，避免 Invoke 打空
                control = _uia_pick_best(_cands)
                is_enabled = True
                try:
                    is_enabled = control.IsEnabled
                except Exception:
                    pass
                return control, is_enabled
        except Exception as e:
            log(f"  [界面] _find_checkin_button 异常：{e}")
        return None

    def _click_home_button(window):
        """在左侧边栏中找 name='主页' 的项并点击，返回是否成功"""
        try:
            # 先定位内容区 PaneControl (DesktopChildSiteBridge)
            content_pane = None
            for child in window.GetChildren():
                if child.ClassName == "Microsoft.UI.Content.DesktopChildSiteBridge":
                    content_pane = child
                    break
            if content_pane:
                # 从内容区搜索主页按钮
                _hits = []
                for control, depth in auto.WalkControl(content_pane, maxDepth=10):
                    name = control.Name or ""
                    if name == "主页":
                        _hits.append(control)
                        # 够 _uia_pick_best 挑就停：整棵树走完纯属白等
                        if len(_hits) >= 4:
                            break
                if _hits:
                    control = _uia_pick_best(_hits)
                    # 纯 UIA 优先：主页导航项通常支持 SelectionItemPattern
                    if _uia_try_select(control, log, "回主页"):
                        return True
                    if _uia_try_invoke(control, log, "回主页", allow_parent=False):
                        return True
                    # 回落：原物理点击
                    control.Click()
                    return True
        except Exception as e:
            log(f"  [界面] _click_home_button 异常：{e}")
        log("  调试：未找到主页按钮，打印 界面结构前 3 层...")
        try:
            search_root = content_pane if content_pane else window
            for control, d in auto.WalkControl(search_root, maxDepth=4):
                if d > 3:
                    continue
                ct = control.ControlTypeName
                name = control.Name or ""
                if name.strip():
                    indent = "  " * d
                    log(f"  {indent}[{ct}] name='{name}'")
        except Exception as e:
            log(f"  [界面] _click_home_button 异常：{e}")
        return False

    if not accounts:
        log("胡桃签到：无账号需要签到")
        pythoncom.CoUninitialize()
        return False

    log(f"=== 胡桃签到开始，共 {len(accounts)} 个账号 ===")

    # 已知账号昵称集合（配置里的账号 + 本次目标账号）：用于判别 UIA 读到的是
    # 真账号名还是侧栏菜单文本，两个分支（启动/已在运行）都要用
    _known_names = _hutao_known_account_names(accounts)

    # 0. 环境前提：全部最小化，再启动/拉起胡桃（避免弹出→缩回→又打开）
    #    keep_genshin_minimized=True 时原神保持最小化，签到结束由调用方统一恢复，
    #    避免「游戏刚最小化又被这里还原」导致签到期间游戏画面反复冒出来
    _minimize_all_windows(keep_genshin_hidden=keep_genshin_minimized)

    # 1. 启动/查找胡桃窗口
    hutao_win = find_hutao_window()
    need_launch = not hutao_win

    if need_launch:
        log("胡桃未运行，正在启动...")
        cfg = load_config()
        hutao_app_id = cfg.get("snap_hutao", {}).get("app_id", "")
        hutao_exe = cfg.get("snap_hutao", {}).get("exe", "")
        if hutao_app_id:
            start_msix_app(hutao_app_id)
        elif hutao_exe:
            start_exe(hutao_exe)
        else:
            log("错误：未配置胡桃启动路径")
            pythoncom.CoUninitialize()
            return False

        # 等待窗口出现
        for i in range(45):
            if _should_stop():
                log("签到已停止")
                pythoncom.CoUninitialize()
                return False
            hutao_win = find_hutao_window()
            if hutao_win:
                break
            time.sleep(0.3)

        if not hutao_win:
            log("出错：等胡桃窗口启动超时")
            pythoncom.CoUninitialize()
            return False

        log("等待胡桃初始化...")
        # 等待账号加载完成（未登录时 TextControl 显示"尚未登录"）。
        # 窗口先出现、WebView2 内容后渲染，必须轮询等到账号名控件真正就绪，
        # 否则后面「定位不到账号控件 → 跳过切换」会把签到跑到错误账号上。
        hutao_win, _ready_ctrl, _ready_name = wait_hutao_account_ready(
            log, _should_stop, timeout=45.0, name_whitelist=_known_names)
        if _should_stop():
            log("签到已停止")
            pythoncom.CoUninitialize()
            return False
        if _ready_ctrl:
            log(f"  胡桃已加载，当前账号：{_ready_name}")
        else:
            log("警告：等待 45 秒仍未加载出胡桃账号名，将继续尝试定位")
    else:
        log("胡桃已在运行")

    activate_hutao_window()
    if _sleep(0.5):
        log("签到已停止")
        pythoncom.CoUninitialize()
        return False

    # 检测更新弹窗：关闭以便正常执行任务
    hutao_win = find_hutao_window()
    if hutao_win:
        try:
            _detect_and_dismiss_update_dialog(hutao_win, log)
        except Exception as e:
            # 更新弹窗检测只是前置可选步骤，UIA 遍历偶发 COMError 时不能中断
            # 后面的「切换账号 → 签到」流程，否则会表现为不看账号直接往下走
            log(f"  [更新检测] 异常，跳过：{e}")

    # 2. 逐个账号签到
    success_count = 0
    fail_count = 0
    # 供 result_out 回传：最近一次「已确认在该目标账号上且签到完成」的状态
    confirmed_account = ""
    confirmed_hwnd = None

    for i, target_account in enumerate(accounts):
        if _should_stop():
            log("签到已停止")
            break

        log(f"[{i+1}/{len(accounts)}] 签到账号：{target_account}")

        # 3a. 检查当前账号，必要时切换
        # 每次进入本段都等账号名控件就绪（切号后界面会短暂重渲染）：
        # 定位不到就等待，不能拿 None 当成“已跳过”，否则签到/启动会串到别的账号
        hutao_win, acct_ctrl, current_name = wait_hutao_account_ready(
            log, _should_stop, timeout=30.0, name_whitelist=_known_names)
        if _should_stop():
            log("签到已停止")
            break
        log(f"  当前账号：{current_name}")

        if not _hutao_name_match(current_name, target_account):
            if not hutao_win:
                log(f"  错误：胡桃窗口未找到，无法切换账号 '{target_account}'")
                fail_count += 1
                continue
            if not acct_ctrl:
                log(f"  错误：等待 30 秒仍未定位到当前账号控件，无法打开切换列表")
                fail_count += 1
                continue
            log(f"  正在切换账号...")
            # 打开账号切换列表
            # 纯 UIA：账号名 TextControl 的上一级父控件就是账号切换按钮
            # （ButtonControl + InvokePattern，已实测），直接 Invoke 父级按钮，不做物理点击。
            opened_by_uia = _uia_try_invoke(acct_ctrl, log, "打开账号切换列表", allow_parent=True)
            if not opened_by_uia:
                log(f"  错误：未能通过 界面 打开账号切换列表，跳过账号 '{target_account}'")
                fail_count += 1
                continue
            time.sleep(0.2)
            success = _click_hutao_account_popup(hutao_win, target_account, log)
            if not success:
                # 仍走 UIA：重新 Invoke 一次，不点鼠标
                log("  [界面] 切换列表未出现，再点一次")
                _uia_try_invoke(acct_ctrl, log, "重试打开账号切换列表", allow_parent=True)
                time.sleep(0.2)
                success = _click_hutao_account_popup(hutao_win, target_account, log)
            if not success:
                log(f"  错误：未找到账号 '{target_account}' 在弹出列表中")
                fail_count += 1
                continue

            # 关弹窗 → 回主页（与启动链路共用同一套：确认弹窗 UIA + ESC + 空白点击兜底）
            hutao_win2 = find_hutao_window()
            if hutao_win2:
                window = auto.ControlFromHandle(hutao_win2["hwnd"])
                try:
                    # 切换动作里已等过 0.3 秒，这里直接 ESC 收起
                    _hutao_close_popup_and_blur(hutao_win2, log, window,
                                                do_confirm=False, fast=True)
                except Exception as e:
                    log(f"  [界面] 收起账号列表异常，回落空白点击：{e}")
                    rect = window.BoundingRectangle
                    auto.Click(rect.left + int(rect.width() * 0.7),
                               rect.top + int(rect.height() * 0.5))
                if _sleep(0.2):
                    log("签到已停止")
                    break
                # 回到主页
                if not _click_home_button(window):
                    log("  警告：无法确认在主页")
                if _sleep(0.4):
                    log("签到已停止")
                    break

            # 验证切换结果：目标账号一出现即通过；读到的仍是非目标账号且
            # 稳定 2 秒不变则立即判失败，不做固定时长空等。
            hutao_win, _vctrl, current_account = wait_hutao_account_ready(
                log, _should_stop, timeout=10.0, expect_name=target_account)
            if not _hutao_name_match(current_account, target_account):
                log(f"  警告：切换后账号为 '{current_account}'，期望 '{target_account}'，重试切换一次")
                _retry_win, _retry_ctrl, _ = wait_hutao_account_ready(
                    log, _should_stop, timeout=6.0)
                _retried = False
                if _retry_ctrl:
                    _uia_try_invoke(_retry_ctrl, log, "重试打开账号切换列表",
                                    allow_parent=True)
                    _sleep(0.4)
                    _retried = _click_hutao_account_popup(
                        _retry_win or hutao_win, target_account, log)
                    if _retried:
                        hutao_win, _vctrl2, current_account = wait_hutao_account_ready(
                            log, _should_stop, timeout=6.0, expect_name=target_account)
                if not _hutao_name_match(current_account, target_account):
                    log(f"  错误：切换失败，当前账号 '{current_account}' 非目标 '{target_account}'，"
                        f"本账号不再继续（避免串号）")
                    fail_count += 1
                    continue

        # 3b. 等待页面刷新（WebView2 渲染有延迟）——短暂让出后交给 3c 轮询
        if _sleep(0.5):
            log("签到已停止")
            break

        # 3c. 查找签到按钮
        hutao_win = find_hutao_window()
        if not hutao_win:
            log("  错误：胡桃窗口丢失")
            fail_count += 1
            continue

        window = auto.ControlFromHandle(hutao_win["hwnd"])

        # 确保在主页
        if not _click_home_button(window):
            log("  警告：无法确认在主页，直接搜索签到按钮...")
        # 轮询取代写死等 3 秒：按钮一出现就走，界面慢也最多等 3 秒
        sign_result = None
        for _ in range(10):
            if _should_stop():
                break
            try:
                window = auto.ControlFromHandle(hutao_win["hwnd"])
            except Exception:
                pass
            sign_result = _find_checkin_button(window)
            if sign_result:
                break
            time.sleep(0.3)
        if _should_stop():
            log("签到已停止")
            break
        if not sign_result:
            log("  没找到签到按钮，可能不在主页或界面异常")
            fail_count += 1
            continue

        sign_btn, is_enabled = sign_result
        log(f"  找到签到按钮，是否可用：{is_enabled}")

        if not is_enabled:
            log(f"  已签到（按钮灰色不可点击），跳过")
            success_count += 1
            confirmed_account = target_account
            confirmed_hwnd = (hutao_win or {}).get("hwnd")
            continue

        # 点击签到按钮
        try:
            invoke = sign_btn.GetInvokePattern()
            invoke.Invoke()
            log("  已点击签到按钮（点击），等待服务器响应...")
        except Exception:
            try:
                rect = sign_btn.BoundingRectangle
                cx = rect.left + rect.width() // 2
                cy = rect.top + rect.height() // 2
                auto.Click(cx, cy)
                log("  已点击签到按钮（物理坐标），等待服务器响应...")
            except Exception as e:
                log(f"  点击签到按钮失败：{e}")
                fail_count += 1
                continue

        # 等待服务器处理：每 0.3 秒读一次按钮状态，变灰就立刻往下走（最多 3 秒）
        _grey = False
        for _ in range(10):
            if _should_stop():
                break
            time.sleep(0.3)
            _w_now = find_hutao_window()
            if not _w_now:
                continue
            _sr = _find_checkin_button(auto.ControlFromHandle(_w_now["hwnd"]))
            if _sr and not _sr[1]:
                _grey = True          # 已确认变灰，下面直接采信，省一次全树复查
                break
        if _should_stop():
            log("签到已停止")
            break

        if _grey:
            log(f"  签到成功（按钮已变灰）")
            success_count += 1
            confirmed_account = target_account
            confirmed_hwnd = (hutao_win or {}).get("hwnd")
            if _sleep(0.3):
                log("签到已停止")
                break
            continue

        # 重新获取窗口句柄，避免 UIA 树过期
        hutao_win = find_hutao_window()
        if not hutao_win:
            log("  无法验证签到结果，胡桃窗口丢失")
            fail_count += 1
            continue
        window = auto.ControlFromHandle(hutao_win["hwnd"])

        # 验证签到结果：按钮应变为不可点击
        sign_result2 = _find_checkin_button(window)
        if sign_result2:
            _, is_enabled2 = sign_result2
            if not is_enabled2:
                log(f"  签到成功（按钮已变灰）")
                success_count += 1
                confirmed_account = target_account
                confirmed_hwnd = (hutao_win or {}).get("hwnd")
            else:
                log(f"  签到可能失败（按钮仍可点击），计入失败")
                fail_count += 1
        else:
            log(f"  无法验证签到结果，按钮已消失")
            fail_count += 1

        if _sleep(0.3):
            log("签到已停止")
            break

    log(f"=== 胡桃签到结束：成功 {success_count}/{len(accounts)} 个，失败 {fail_count} 个 ===")
    if result_out is not None and success_count > 0 and confirmed_account:
        try:
            result_out["account"] = confirmed_account
            result_out["hwnd"] = confirmed_hwnd
        except Exception:
            pass
    pythoncom.CoUninitialize()
    return success_count > 0


# ==========================================================================
# 胡桃工具箱「启动即自动签到」
# 胡桃新版自带「启动后自动签到」：只要把胡桃打开，它自己会把账号签完。项目设置页
# 打开「胡桃启动即自动签到」后，任务链路在最开始只打开一次胡桃、等它签完，之后
# 不再逐账号走 UIA 点击签到；开关关闭时保持原有 UIA 逐个签到方式不变。
# ==========================================================================
# 默认 0：打开胡桃后不等待签到结果，直接让后续流程继续（胡桃工具箱启动后会自己
# 把账号签完，刻意等它反而把整条任务链卡住）。需要「等签完再往下走」时，在配置
# settings.hutao_auto_sign_wait 里填秒数即可恢复等待模式。
_HUTAO_AUTOSIGN_DEFAULT_WAIT = 0.0
_HUTAO_AUTOSIGN_UNDETERMINED_WAIT = 15.0  # 读不到签到按钮状态时的短等上限
_HUTAO_AUTOSIGN_WINDOW_WAIT = 12.0        # 冷启动只做短确认：等主窗口出现的上限（超时不阻塞）


def _hutao_home_sign_state(hwnd):
    """只读探测胡桃主页「签到」按钮状态（绝不做任何点击）。

    True  = 按钮已变灰（自动签到已完成）
    False = 按钮仍可点击（尚未签完）
    None  = 页面未就绪 / 找不到按钮（无法判定）
    """
    if not hwnd:
        return None
    try:
        import uiautomation as auto
        import pythoncom
        pythoncom.CoInitialize()
        win = auto.ControlFromHandle(int(hwnd))
        if not win:
            return None
        content_pane = None
        try:
            for child in win.GetChildren():
                if child.ClassName == "Microsoft.UI.Content.DesktopChildSiteBridge":
                    content_pane = child
                    break
        except Exception:
            content_pane = None
        root = content_pane if content_pane else win
        _cands = []
        for control, _depth in auto.WalkControl(root, maxDepth=12):
            if control.ControlTypeName == "ButtonControl" and (control.Name or "") == "签到":
                _cands.append(control)
                if len(_cands) >= 4:
                    break
        if not _cands:
            return None
        best = _uia_pick_best(_cands)
        if best is None:
            return None
        try:
            return not bool(best.IsEnabled)
        except Exception:
            return None
    except Exception:
        return None


# 胡桃主进程 + 其 FullTrust 辅助进程：重启时两个都要清掉，避免旧辅助进程影响新实例。
_HUTAO_PROC_NAMES = ("Snap.Hutao.Remastered.exe", "Snap.Hutao.Remastered.FullTrust.exe")


def _restart_hutao_for_autosign(log_func=None, stop_event=None):
    """结束正在运行的胡桃，为「重新启动以触发启动时自动签到」做准备。

    返回 True  = 旧实例已确认退出（调用方随后走冷启动流程即可）；
         False = 杀不掉 / 被停止，调用方应沿用现有实例，不要卡住后续任务。
    """
    log = log_func or (lambda *_: None)
    if PROCESS_EXIT_LOCKED:
        return False
    for pn in _HUTAO_PROC_NAMES:
        try:
            kill_proc(pn, log_func=log, stop_event=stop_event, wait_exit=8, graceful=True)
        except Exception as e:
            log(f"[胡桃自动签到] 结束 {pn} 异常：{e}")
    # 主进程是最终判据：主进程退出即视为重启准备完成。
    if wait_proc_gone("Snap.Hutao.Remastered.exe", 10.0, log, stop_event=stop_event):
        return True
    log("[胡桃自动签到] 等待胡桃进程退出超时")
    return False


def hutao_auto_sign_start(log_func=None, stop_event=None, cfg=None, pause_event=None):
    """胡桃工具箱「启动即自动签到」：打开一次胡桃，让它自己把账号签完。

    本函数不点击任何签到按钮（前置条件：胡桃工具箱内已开启「启动时自动签到」），
    只负责拉起胡桃、按主页「签到」按钮状态只读判定是否签完，随后最小化窗口并
    恢复游戏前台，避免遮挡后续任务。

    返回 True  = 已确保胡桃打开并（至少尝试）完成签到，调用方可跳过逐账号 UIA 签到；
         False = 启动失败或被用户停止，调用方应回落原 UIA 签到方式。
    """
    def log(msg):
        if log_func:
            log_func(msg)

    def _should_stop():
        return bool(stop_event and stop_event.is_set())

    def _sleep(seconds):
        """可中断的 sleep：每 0.25 秒检查一次停止信号"""
        end = time.time() + max(0.0, float(seconds))
        while time.time() < end:
            if _should_stop():
                return True
            time.sleep(0.25)
        return False

    cfg = cfg if isinstance(cfg, dict) else load_config()
    hutao_cfg = cfg.get("snap_hutao") or {}
    sh_exe = str(hutao_cfg.get("exe") or "")
    sh_app_id = str(hutao_cfg.get("app_id") or "")
    settings = cfg.get("settings") or {}
    try:
        wait_sec = float(settings.get("hutao_auto_sign_wait") or _HUTAO_AUTOSIGN_DEFAULT_WAIT)
    except Exception:
        wait_sec = _HUTAO_AUTOSIGN_DEFAULT_WAIT
    wait_sec = min(max(wait_sec, 0.0), 600.0)   # 0 = 只打开胡桃，不等签到结果

    if find_proc("Snap.Hutao.Remastered.exe"):
        # 已在运行：一律重启。
        # 胡桃的「启动时自动签到」只在进程启动那一刻触发一次；若它昨天开到现在没关，
        # 今天的自动签到就不会再跑。所以先结束旧进程，再按冷启动流程重新拉起，
        # 保证本次任务里胡桃的自动签到确实是今天新触发的。
        log("=== 胡桃自动签到：胡桃工具箱已在运行，重启一次以保证本次触发它的启动时自动签到 ===")
        if not _restart_hutao_for_autosign(log_func=log, stop_event=stop_event):
            log("[胡桃自动签到] 未能结束现有胡桃进程，沿用当前实例继续"
                "（其自动签到可能已过期），不阻塞后续流程")
            return True
        log("[胡桃自动签到] 旧胡桃进程已退出，重新启动以触发自动签到")
    else:
        log("=== 胡桃自动签到：打开胡桃工具箱（启动即签），之后不再逐账号 UIA 签到 ===")

    _minimize_all_windows()
    started = start_msix_app(sh_app_id) if sh_app_id else start_exe(sh_exe)
    if not started:
        log("[胡桃自动签到] 胡桃启动失败")
        return False
    log("[胡桃自动签到] 胡桃工具箱已打开（启动即自动签到），不等待，直接继续后续流程")

    # 1) 只做短确认：等主窗口出现，确认这次确实点起来了。超时也不阻塞后续流程——
    #    「打开胡桃」这个动作发出即可，胡桃会自己在后台把账号签完；此前这里等窗口
    #    60 秒 + 等签到 45 秒，用户看到的就是「开关打开后任务卡住不动」。
    hw = None
    deadline = time.time() + _HUTAO_AUTOSIGN_WINDOW_WAIT
    while time.time() < deadline:
        if _should_stop():
            log("[胡桃自动签到] 用户停止")
            return True   # 启动指令已发出，不算失败
        hw = find_hutao_window()
        if hw:
            break
        if _sleep(1.0):
            log("[胡桃自动签到] 用户停止")
            return True
    hwnd = (hw or {}).get("hwnd")
    if hwnd:
        log("[胡桃自动签到] 胡桃工具箱已打开"
            + ("" if wait_sec <= 0 else f"，最多等待 {int(wait_sec)} 秒签到结果..."))

    if wait_sec <= 0:
        # 默认模式：窗口弹出来就收起，立刻接续后续任务（不等签到，胡桃自己签完）
        if hwnd:
            ht_hwnd = minimize_hutao_windows(log)
            log("[胡桃自动签到] 已收起胡桃窗口，接续后续任务" if ht_hwnd
                else "[胡桃自动签到] 胡桃窗口未命中可最小化的句柄，接续后续任务")
        else:
            log("[胡桃自动签到] 暂未探测到胡桃窗口，不等待，接续后续任务")
    else:
        # 等待模式（settings.hutao_auto_sign_wait > 0）：等主页「签到」按钮变灰再走
        if not hwnd:
            log("[胡桃自动签到] 未探测到胡桃窗口，跳过等待，接续后续任务")
        else:
            _undetermined_deadline = time.time() + min(wait_sec, _HUTAO_AUTOSIGN_UNDETERMINED_WAIT)
            deadline = time.time() + wait_sec
            while True:
                if _should_stop():
                    log("[胡桃自动签到] 用户停止")
                    return True
                _st = _hutao_home_sign_state(hwnd)
                if _st is True:
                    log("[胡桃自动签到] 已检测到签到完成（主页签到按钮已变灰）")
                    break
                _now = time.time()
                if _st is False and _now >= deadline:
                    log(f"[胡桃自动签到] 等待 {int(wait_sec)} 秒后签到按钮仍可点击"
                        "（可能签到较慢或需在胡桃内手动处理），继续执行任务")
                    break
                if _st is None and _now >= _undetermined_deadline:
                    log("[胡桃自动签到] 无法读取签到按钮状态（页面未就绪或不在主页），"
                        "不再等待，继续执行任务")
                    break
                if _sleep(1.5):
                    log("[胡桃自动签到] 用户停止")
                    return True

            ht_hwnd = minimize_hutao_windows(log)
            log("胡桃自动签到结束，已最小化胡桃窗口" if ht_hwnd
                else "胡桃自动签到结束（未找到胡桃窗口，跳过最小化）")
    if find_proc(str((cfg.get("genshin") or {}).get("process_name") or "YuanShen.exe")):
        log("[胡桃自动签到] 恢复原神窗口前台...")
        try:
            _restore_genshin_window()
        except Exception as e:
            log(f"[胡桃自动签到] 恢复原神窗口失败：{e}")
    return True


# ==========================================================================
# 账号密码自动登录（自研登录识别，移植自 v5.6 及之前的 _auto_login_if_needed）
# 用途：用「账号编辑」里的 游戏账号/游戏密码（account/password，兼容
#       gi_account/gi_password）在启动游戏时识别登录界面并自动填写登录，
#       不再依赖 BetterGI LoginAccount JS 脚本里单独维护的账号。
# ==========================================================================
def run_account_auto_login(acc, cfg, log_func, stop_event, pause_event=None,
                          timeout=180):
    """按账号配置执行一次「启动时登录识别 + 自动登录」。

    acc:   账号配置 dict（account/password 或 gi_account/gi_password）
    返回:  True = 已登录 / 无需登录 / 未配置账号密码（不阻塞主流程）；
           False = 登录失败（由调用方决定是否继续核验）
    """
    try:
        user, pwd = account_login_credentials(acc)
        if not user or not pwd:
            log_func("[自动登录] 账号未配置游戏账号/密码，沿用 BetterGI 自带登录")
            return True
        tpl = login_templates_dir(cfg)
        if not tpl:
            log_func("[自动登录] 未找到 BetterGI 登录识别模板目录，跳过自研登录")
            return True
        log_func("[自动登录] 使用账号密码自动登录：%s（模板目录：%s）"
                 % (user, tpl))
        ok = auto_login_if_needed(user, pwd, log_func, stop_event, tpl,
                                  timeout=timeout, pause_event=pause_event,
                                  cfg=cfg)
        log_func("[自动登录] 结果：%s" % ("已登录" if ok else "未确认登录成功"))
        return bool(ok)
    except Exception as e:
        try:
            log_func("[自动登录] 出错，跳过自研登录：%s" % e)
        except Exception:
            pass
        return True

# -*- coding: utf-8 -*-
# ============================================================
# 内置自动登录（移植自 v5.6 及之前 src/main.py 的 _auto_login_if_needed）
# ------------------------------------------------------------
# 触发条件：账号编辑里配了「游戏账号 / 游戏密码」（account / password，
#           兼容旧字段 gi_account / gi_password），且 BetterGI 的
#           LoginAccount 模板目录存在。
# 与原实现的差异（零新增第三方依赖）：
#   cv2.matchTemplate        -> 纯 numpy 归一化互相关（降采样粗定位 + 局部精匹配）
#   pyperclip                -> ctypes 直接写剪贴板（CF_UNICODETEXT）
#   win32gui/pywin32         -> ctypes user32
#   pytesseract              -> subprocess 调用项目自带 tesseract-ocr/tesseract.exe
# ============================================================

import os
import sys
import time
import re as _re
import subprocess as _subprocess

# 登录界面 / 二次确认等模板文件名（BetterGI LoginAccount/Assets/RecognitionObject）
LG_TPL_PHONE = "input_phone_or_email.png"
LG_TPL_INTL = "input_email_username.png"
LG_TPL_PASSWORD = "input_password.png"
LG_TPL_PAIMON = "paimon_menu.png"
LG_TPL_LOGOUT = "login_out_account.png"
LG_TPL_OUT = "out_account.png"
LG_TPL_SAVE = "save_login_info.png"
LG_TPL_CHECKBOX = "checkbox_unchecked.png"
LG_TPL_ENTER = "enter_game_btn.png"

_LG_VK = {
    "NumPad0": 0x60, "NumPad1": 0x61, "NumPad2": 0x62, "NumPad3": 0x63,
    "NumPad4": 0x64, "NumPad5": 0x65, "NumPad6": 0x66, "NumPad7": 0x67,
    "NumPad8": 0x68, "NumPad9": 0x69,
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
    "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
    # 主键盘数字 / 字母（BetterGI 热键允许任意键，不能只认 F 区和小键盘）
    "0": 0x30, "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34,
    "5": 0x35, "6": 0x36, "7": 0x37, "8": 0x38, "9": 0x39,
    "A": 0x41, "B": 0x42, "C": 0x43, "D": 0x44, "E": 0x45, "F": 0x46,
    "G": 0x47, "H": 0x48, "I": 0x49, "J": 0x4A, "K": 0x4B, "L": 0x4C,
    "M": 0x4D, "N": 0x4E, "O": 0x4F, "P": 0x50, "Q": 0x51, "R": 0x52,
    "S": 0x53, "T": 0x54, "U": 0x55, "V": 0x56, "W": 0x57, "X": 0x58,
    "Y": 0x59, "Z": 0x5A,
    "Space": 0x20, "Tab": 0x09, "Enter": 0x0D, "Esc": 0x1B,
    "Insert": 0x2D, "Delete": 0x2E, "Home": 0x24, "End": 0x23,
    "PageUp": 0x21, "PageDown": 0x22,
    "Up": 0x26, "Down": 0x28, "Left": 0x25, "Right": 0x27,
    "Oem3": 0xC0, "OemMinus": 0xBD, "Oemplus": 0xBB,
}

# 组合键修饰符（支持 Ctrl/Alt/Shift/Win + 主键，如 "Alt+F11"）
_LG_MOD_VK = {
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
}

_LG_VK_LOWER = {k.lower(): v for k, v in _LG_VK.items()}
_LG_VK_LOWER.update({"escape": 0x1B, "del": 0x2E, "ins": 0x2D,
                     "numpad0": 0x60, "numpad1": 0x61, "numpad2": 0x62,
                     "numpad3": 0x63, "numpad4": 0x64, "numpad5": 0x65,
                     "numpad6": 0x66, "numpad7": 0x67, "numpad8": 0x68,
                     "numpad9": 0x69})


def _lg_vk_of(token):
    """单键名 → 虚拟键码（大小写/别名不敏感）；无法识别返回 None。"""
    t = str(token or "").strip()
    if not t:
        return None
    # "VK_F11" / "Key.F11" 之类前缀统一剥掉
    for pre in ("vk_", "vk.", "key.", "key_"):
        if t.lower().startswith(pre):
            t = t[len(pre):]
    return _LG_VK_LOWER.get(t.lower())


def _lg_parse_hotkey(name):
    """热键字符串 → 虚拟键码序列（修饰键在前）；无法识别返回 []。

    兼容写法：F11 / f11 / NumPad2 / numpad2 / Alt+F11 / Ctrl+Shift+F1。
    BetterGI 的键位字符串（Windows Forms Keys）基本落在这个集合内。
    """
    raw = str(name or "").strip()
    if not raw:
        return []
    raw = raw.replace(" ", "").replace("＋", "+")
    main_vk = None
    mods = []
    for part in (p for p in raw.split("+") if p):
        low = part.lower()
        if low in _LG_MOD_VK:
            mods.append(_LG_MOD_VK[low])
            continue
        vk = _lg_vk_of(part)
        if vk is None:
            return []
        main_vk = vk
    return (mods + [main_vk]) if main_vk is not None else []


def bettergi_install_dir(cfg=None):
    """推导 BetterGI 安装根目录（即包含 User 子目录的那一层）。失败返回 ""。

    顺序：bettergi/exe 的父目录 → install_path → bettergi/config 反推。
    bettergi/config 兼容两种写法：<BetterGI>\\User\\config.json 与 <BetterGI>\\config。
    只做路径推导与存在性校验，不写任何文件。"""
    cfg = cfg if isinstance(cfg, dict) else load_config()
    bgi = cfg.get("bettergi") or {}
    cands = []
    exe = str(bgi.get("exe") or "").strip()
    if exe:
        base = os.path.dirname(os.path.abspath(exe))
        cands.extend([base, os.path.join(base, "BetterGI")])
    ip = str(bgi.get("install_path") or "").strip()
    if ip:
        cands.extend([ip, os.path.join(ip, "BetterGI")])
    cfgpath = str(bgi.get("config") or "").strip()
    if cfgpath:
        d = os.path.abspath(cfgpath)
        if d.lower().endswith(".json") or os.path.isfile(d):
            d = os.path.dirname(d)          # -> <BetterGI>\User
        if os.path.basename(d).lower() == "user":
            cands.append(os.path.dirname(d))
        else:
            cands.extend([d, os.path.dirname(d)])
    seen, uniq = set(), []
    for d in cands:
        if d and d not in seen:
            seen.add(d)
            uniq.append(d)
    # 优先选真正带 User 子目录的那一层（BetterGI 新版结构）
    for d in uniq:
        if os.path.isdir(os.path.join(d, "User")):
            return d
    for d in uniq:
        if os.path.isdir(d):
            return d
    return ""


def bettergi_onedragon_dir(cfg=None):
    """定位 BetterGI 一条龙配置目录（<BetterGI>\\User\\OneDragon）。找不到返回 ""。"""
    base = bettergi_install_dir(cfg)
    if not base:
        return ""
    for d in (os.path.join(base, "User", "OneDragon"),
              os.path.join(base, "OneDragon")):
        if os.path.isdir(d):
            return d
    user_dir = os.path.join(base, "User")
    if os.path.isdir(user_dir):
        return os.path.join(user_dir, "OneDragon")
    return ""


def login_templates_dir(cfg=None):
    """定位 BetterGI LoginAccount 模板目录（RecognitionObject）。失败返回 ""。"""
    cfg = cfg if isinstance(cfg, dict) else load_config()
    bgi = cfg.get("bettergi") or {}
    # 兼容新旧脚本目录名：新名 BetterGI-LoginAccount，旧名 LoginAccount
    _names = ("BetterGI-LoginAccount", "LoginAccount")
    _sub = os.path.join("Assets", "RecognitionObject")
    _rels = [os.path.join("User", "JsScript", nm, _sub) for nm in _names]
    cands = []
    exe = str(bgi.get("exe") or "").strip()
    if exe:
        base = os.path.dirname(exe)
        for rel in _rels:
            cands.append(os.path.join(base, rel))
            cands.append(os.path.join(base, "BetterGI", rel))
    ip = str(bgi.get("install_path") or "").strip()
    if ip:
        for rel in _rels:
            cands.append(os.path.join(ip, "BetterGI", rel))
            cands.append(os.path.join(ip, rel))
    src = os.path.dirname(os.path.abspath(__file__))
    for nm in _names:
        cands.append(os.path.join(src, nm, _sub))
        cands.append(os.path.join(os.path.dirname(src), nm, _sub))
    for d in cands:
        if d and os.path.isfile(os.path.join(d, LG_TPL_PHONE)):
            return d
    for d in cands:
        if d and os.path.isdir(d):
            return d
    return ""


def account_login_credentials(acc):
    """从账号配置取游戏账号/密码（account/password，兼容 gi_account/gi_password）。"""
    if not isinstance(acc, dict):
        return "", ""
    user = str(acc.get("account") or acc.get("gi_account") or "").strip()
    pwd = str(acc.get("password") or acc.get("gi_password") or "").strip()
    return user, pwd


def _lg_tesseract_exe(cfg=None):
    """登录页 OCR 用的 tesseract.exe 解析。

    口径必须与 _init_tesseract 一致：设置页「Tesseract OCR 路径」允许填目录
    （便携版常见填法）或完整 exe 路径。此处旧实现只把配置值当文件判断，
    填目录时本函数直接返回 ""，表现为「主流程 OCR 正常、登录页识别全空」。
    """
    cfg = cfg if isinstance(cfg, dict) else load_config()
    t_path = str((cfg.get("tesseract") or {}).get("path") or "").strip()
    if t_path:
        for c in (t_path, os.path.join(t_path, "tesseract.exe")):
            if os.path.isfile(c) and _tesseract_works(c):
                return c
    # 配置未命中时走统一解析（便携版 > 系统安装路径），同样带可运行性探测
    return _init_tesseract(cfg)


def _lg_ocr(img_rgb, rect=None, lang="chi_sim", psm=6, cfg=None):
    """对 numpy RGB 图的指定区域做 OCR，返回去掉空白的文本。失败返回 ""。"""
    if img_rgb is None:
        return ""
    exe = _lg_tesseract_exe(cfg)
    if not exe:
        return ""
    try:
        from PIL import Image
    except ImportError:
        return ""
    H, W = img_rgb.shape[:2]
    x, y, w, h = rect if rect else (0, 0, W, H)
    x, y = max(0, int(x)), max(0, int(y))
    w, h = min(int(w), W - x), min(int(h), H - y)
    if w <= 4 or h <= 4:
        return ""
    crop = img_rgb[y:y + h, x:x + w]
    tmpdir = os.path.join(_DATA_DIR, "ocr_tmp")
    fp = ""
    try:
        os.makedirs(tmpdir, exist_ok=True)
        pil = Image.fromarray(crop).convert("L")
        if pil.width < 420:
            pil = pil.resize((pil.width * 2, pil.height * 2), Image.LANCZOS)
        fp = os.path.join(tmpdir, "lg_%d_%d.png" % (os.getpid(), int(time.time() * 1000) % 1000000))
        pil.save(fp)
        cmd = [exe, fp, "stdout", "-l", lang, "--psm", str(psm)]
        td = os.path.join(os.path.dirname(exe), "tessdata")
        if os.path.isdir(td):
            cmd += ["--tessdata-dir", td]
        flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW
        p = _subprocess.run(cmd, capture_output=True, timeout=25,
                            creationflags=flags)
        out = (p.stdout or b"").decode("utf-8", "ignore")
        return out.replace(" ", "").replace("\n", "").strip()
    except Exception:
        return ""
    finally:
        if fp and os.path.isfile(fp):
            try:
                os.remove(fp)
            except Exception:
                pass


def _lg_ocr_find_text_pos(img_rgb, x, y, w, h, keyword, win_left=0, win_top=0, cfg=None):
    """在指定区域 OCR 定位关键字，返回**屏幕坐标** (sx, sy, tw, th)；失败 None。"""
    if img_rgb is None or not keyword:
        return None
    exe = _lg_tesseract_exe(cfg)
    if not exe:
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    H, W = img_rgb.shape[:2]
    x, y = max(0, int(x)), max(0, int(y))
    w, h = min(int(w), W - x), min(int(h), H - y)
    if w <= 8 or h <= 8:
        return None
    crop = img_rgb[y:y + h, x:x + w]
    tmpdir = os.path.join(_DATA_DIR, "ocr_tmp")
    fp = ""
    try:
        os.makedirs(tmpdir, exist_ok=True)
        pil = Image.fromarray(crop).convert("L")
        up = 1.0
        if pil.width < 420:
            up = 2.0
            pil = pil.resize((pil.width * 2, pil.height * 2), Image.LANCZOS)
        fp = os.path.join(tmpdir, "lgt_%d_%d.png" % (os.getpid(), int(time.time() * 1000) % 1000000))
        pil.save(fp)
        cmd = [exe, fp, "stdout", "-l", "chi_sim", "--psm", "6", "tsv"]
        td = os.path.join(os.path.dirname(exe), "tessdata")
        if os.path.isdir(td):
            cmd += ["--tessdata-dir", td]
        flags = 0x08000000 if os.name == "nt" else 0
        p = _subprocess.run(cmd, capture_output=True, timeout=25, creationflags=flags)
        lines = (p.stdout or b"").decode("utf-8", "ignore").splitlines()
        best = None
        for ln in lines[1:]:
            cols = ln.split("\t")
            if len(cols) < 12:
                continue
            txt = cols[11].strip()
            if not txt or keyword not in txt:
                continue
            try:
                l_, t_, w_, h_ = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
            except ValueError:
                continue
            tw_, th_ = int(w_ / up), int(h_ / up)
            sx = win_left + x + int(l_ / up) + tw_ // 2
            sy = win_top + y + int(t_ / up) + th_ // 2
            if best is None or th_ > best[3]:
                best = (sx, sy, tw_, th_)
        return best
    except Exception:
        return None
    finally:
        if fp and os.path.isfile(fp):
            try:
                os.remove(fp)
            except Exception:
                pass


# ---------------------------------------------------------------- 窗口截图
def _lg_win_rect(hwnd):
    """返回窗口屏幕矩形 (left, top, w, h)；失败 None。"""
    try:
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        w, h = r.right - r.left, r.bottom - r.top
        if w < 320 or h < 240:
            return None
        return (int(r.left), int(r.top), int(w), int(h))
    except Exception:
        return None


def _lg_grab(hwnd, log_func=None):
    """截取游戏窗口画面，返回 (numpy RGB uint8, rect)；失败 (None, rect)。"""
    import numpy as np
    rect = _lg_win_rect(hwnd)
    if not rect:
        return None, None
    img = None
    if HAS_PA:
        try:
            shot = pyautogui.screenshot(region=rect)
            img = np.array(shot.convert("RGB"), dtype=np.uint8)
        except Exception:
            img = None
    if img is None:
        try:
            from PIL import ImageGrab
            shot = ImageGrab.grab(bbox=(rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]))
            img = np.array(shot.convert("RGB"), dtype=np.uint8)
        except Exception:
            img = None
    if img is None:
        # mss 兜底：DirectX 独占全屏、DWM 缩放异常或 pyautogui 缺失时，
        # 前两级常直接失败或抓到黑帧，mss 走 GDI 抓取成功率高，装了就用
        try:
            import mss as _mss
            with _mss.mss() as _sct:
                _shot = _sct.grab({"left": rect[0], "top": rect[1],
                                   "width": rect[2], "height": rect[3]})
                img = np.array(_shot, dtype=np.uint8)[:, :, :3][:, :, ::-1]
        except Exception:
            img = None
    if img is None:
        return None, rect
    # 全黑/近黑帧（DirectX 渲染间隙或被遮挡）视为失败，交由调用方重试
    try:
        if float(img.mean()) < 6.0:
            return None, rect
    except Exception:
        pass
    return img, rect


# ---------------------------------------------------------------- 模板匹配（numpy NCC）
def _lg_gray(img_rgb):
    """RGB uint8 -> 灰度 float32。"""
    import numpy as np
    a = img_rgb.astype(np.float32)
    return 0.299 * a[:, :, 0] + 0.587 * a[:, :, 1] + 0.114 * a[:, :, 2]


def _lg_resize_gray(g, size):
    """灰度 float32 -> 指定 (w, h)。"""
    import numpy as np
    from PIL import Image
    im = Image.fromarray(np.clip(g, 0, 255).astype(np.uint8))
    return np.array(im.resize((max(1, int(size[0])), max(1, int(size[1]))), Image.BILINEAR),
                    dtype=np.float32)


def _lg_ncc_map(img, tpl):
    """归一化互相关得分图（valid 区域），返回 float32 (H-h+1, W-w+1)；失败 None。"""
    import numpy as np
    H, W = img.shape
    h, w = tpl.shape
    if h > H or w > W or h < 4 or w < 4:
        return None
    tz = tpl - float(tpl.mean())
    tn = float(np.sqrt(float((tz * tz).sum())))
    if tn < 1e-6:
        return None
    fy = 1 << int(np.ceil(np.log2(H + h - 1)))
    fx = 1 << int(np.ceil(np.log2(W + w - 1)))
    Fi = np.fft.rfft2(img, (fy, fx))
    Ft = np.fft.rfft2(tz[::-1, ::-1], (fy, fx))
    corr = np.fft.irfft2(Fi * Ft, (fy, fx))
    num = corr[h - 1:h - 1 + (H - h + 1), w - 1:w - 1 + (W - w + 1)]
    ii = np.pad(img, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    s1 = ii[h:, w:] - ii[:-h, w:] - ii[h:, :-w] + ii[:-h, :-w]
    pp = np.pad(img * img, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    s2 = pp[h:, w:] - pp[:-h, w:] - pp[h:, :-w] + pp[:-h, :-w]
    n = float(h * w)
    var = s2 - s1 * s1 / n
    np.maximum(var, 1e-6, out=var)
    score = num / (np.sqrt(var) * tn)
    return score.astype(np.float32)


def _lg_ncc_brute(img, tpl):
    """小区域暴力 NCC，返回 (score, x, y)；失败 None。"""
    import numpy as np
    H, W = img.shape
    h, w = tpl.shape
    if h > H or w > W or h < 4 or w < 4:
        return None
    tz = tpl - float(tpl.mean())
    tn = float(np.sqrt(float((tz * tz).sum())))
    if tn < 1e-6:
        return None
    win = np.lib.stride_tricks.sliding_window_view(img, (h, w))
    num = np.einsum("ijkl,kl->ij", win, tz, optimize=True)
    n = float(h * w)
    s1 = win.sum(axis=(2, 3))
    s2 = (win * win).sum(axis=(2, 3))
    var = s2 - s1 * s1 / n
    np.maximum(var, 1e-6, out=var)
    score = num / (np.sqrt(var) * tn)
    idx = int(np.argmax(score))
    best = float(score.ravel()[idx])
    yy, xx = divmod(idx, score.shape[1])
    return best, int(xx), int(yy)


def _lg_match(game_rgb, tpl_path, threshold=0.65, log_func=None, base_h=1080):
    """在整窗画面里找模板，返回图内像素坐标 (x, y, w, h, score)；未命中 None。"""
    import numpy as np
    if game_rgb is None or not tpl_path or not os.path.isfile(tpl_path):
        return None
    try:
        from PIL import Image
        tpl_img = Image.open(tpl_path).convert("L")
    except Exception:
        return None
    H, W = game_rgb.shape[:2]
    tpl0 = np.array(tpl_img, dtype=np.float32)
    th0, tw0 = tpl0.shape[:2]
    if th0 < 4 or tw0 < 4:
        return None
    game = _lg_gray(game_rgb)
    # 原神 UI 按 1080p 基准等比缩放，主尺度用高度比，另加容错档
    s0 = H / float(base_h)
    scales = []
    for s in (s0, s0 * 1.1, s0 * 0.9, s0 * 0.8, s0 * 1.2):
        if s > 0.05 and all(abs(s - x) > 0.02 for x in scales):
            scales.append(s)
    # 粗定位：画面降采样到宽 <= 800
    factor = max(1, int(W // 800))
    for s in scales:
        tw, th = int(round(tw0 * s)), int(round(th0 * s))
        if tw < 6 or th < 6 or tw >= W or th >= H:
            continue
        tpl = _lg_resize_gray(tpl0, (tw, th))
        sm_img = game
        sm_tpl = tpl
        if factor > 1:
            sm_img = _lg_resize_gray(game, (W // factor, H // factor))
            sm_tpl = _lg_resize_gray(tpl, (tw // factor, th // factor))
        sm = _lg_ncc_map(sm_img, sm_tpl)
        if sm is None:
            continue
        idx = int(np.argmax(sm))
        peak = float(sm.ravel()[idx])
        if peak < max(0.30, threshold - 0.30):
            continue
        sy, sx = divmod(idx, sm.shape[1])
        cx, cy = int(sx * factor), int(sy * factor)
        pad = max(6, factor * 2 + 8)
        x0 = max(0, cx - pad)
        y0 = max(0, cy - pad)
        x1 = min(W, cx + tw + pad)
        y1 = min(H, cy + th + pad)
        roi = game[y0:y1, x0:x1]
        fine = _lg_ncc_brute(roi, tpl)
        if fine is None:
            continue
        fscore, fx, fy = fine
        if fscore >= threshold:
            return (x0 + fx, y0 + fy, tw, th, round(fscore, 4))
    return None


def _lg_scan_all(game_rgb, tpl_path, threshold=0.75, region=(0.0, 0.45, 0.50, 0.68),
                 nms_dist=10, max_hits=8, base_h=1080):
    """扫描区域内所有命中（复选框等），返回 [(x, y, w, h, score)]，按 y 升序。"""
    import numpy as np
    if game_rgb is None or not tpl_path or not os.path.isfile(tpl_path):
        return []
    try:
        from PIL import Image
        tpl_img = Image.open(tpl_path).convert("L")
    except Exception:
        return []
    H, W = game_rgb.shape[:2]
    tpl0 = np.array(tpl_img, dtype=np.float32)
    th0, tw0 = tpl0.shape[:2]
    s = H / float(base_h)
    tw, th = int(round(tw0 * s)), int(round(th0 * s))
    if tw < 6 or th < 6 or tw >= W or th >= H:
        return []
    game = _lg_gray(game_rgb)
    tpl = _lg_resize_gray(tpl0, (tw, th))
    rx0, ry0, rx1, ry1 = region
    x0, y0 = int(W * rx0), int(H * ry0)
    x1, y1 = min(W, int(W * rx1) + tw), min(H, int(H * ry1) + th)
    roi = game[y0:y1, x0:x1]
    sm = _lg_ncc_map(roi, tpl)
    if sm is None:
        return []
    ys, xs = np.where(sm >= threshold)
    if len(xs) == 0:
        return []
    order = np.argsort(-sm[ys, xs])
    hits = []
    for k in order:
        hx, hy = int(xs[k]), int(ys[k])
        if any(abs(hx - a) < nms_dist and abs(hy - b) < nms_dist for a, b, _, _, _ in hits):
            continue
        hits.append((hx, hy, tw, th, float(sm[hy, hx])))
        if len(hits) >= max_hits:
            break
    hits = [(hx + x0, hy + y0, w, h, sc) for hx, hy, w, h, sc in hits]
    hits.sort(key=lambda m: m[1])
    return hits


# ---------------------------------------------------------------- 键鼠 / 剪贴板
def _lg_click(px, py, log_func=None, desc=""):
    """鼠标左键点击屏幕绝对坐标。"""
    try:
        import ctypes
        ctypes.windll.user32.SetCursorPos(int(px), int(py))
        time.sleep(0.02)
        ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)
        time.sleep(0.03)
        ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)
        if log_func and desc:
            log_func(" 点击 %s（%d, %d）" % (desc, int(px), int(py)))
        time.sleep(0.4)
        return True
    except Exception:
        return False


def _lg_key_down_up(vk, hold=0.04):
    try:
        import ctypes
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        time.sleep(hold)
        ctypes.windll.user32.keybd_event(vk, 0, 0x0002, 0)
        return True
    except Exception:
        return False


def _lg_ctrl_a():
    try:
        import ctypes
        u = ctypes.windll.user32
        u.keybd_event(0x11, 0, 0, 0)
        u.keybd_event(0x41, 0, 0, 0)
        time.sleep(0.03)
        u.keybd_event(0x41, 0, 0x0002, 0)
        u.keybd_event(0x11, 0, 0x0002, 0)
        return True
    except Exception:
        return False


def _lg_clip_set(text):
    """ctypes 写入剪贴板（CF_UNICODETEXT），无需 pyperclip/pywin32。"""
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        data = str(text)
        size = (len(data) + 1) * 2
        for _ in range(10):
            if u.OpenClipboard(None):
                break
            time.sleep(0.1)
        else:
            return False
        try:
            u.EmptyClipboard()
            k.GlobalAlloc.restype = wintypes.HGLOBAL
            h = k.GlobalAlloc(GMEM_MOVEABLE, size)
            if not h:
                return False
            k.GlobalLock.restype = ctypes.c_void_p
            ptr = k.GlobalLock(h)
            if not ptr:
                return False
            try:
                ctypes.memmove(ptr, ctypes.create_unicode_buffer(data), size)
            finally:
                k.GlobalUnlock(h)
            if not u.SetClipboardData(CF_UNICODETEXT, h):
                return False
            return True
        finally:
            u.CloseClipboard()
    except Exception:
        return False


def _lg_paste(text, log_func=None):
    """清空后粘贴文本（账号/密码输入用）。"""
    if not _lg_clip_set(text):
        if log_func:
            log_func(" [!] 剪贴板写入失败，改用逐个字符直接键入")
        try:
            import ctypes
            for ch in str(text):
                ctypes.windll.user32.SendMessageW(0xFFFF, 0x0102, ord(ch), 0)  # WM_CHAR
                time.sleep(0.01)
            return True
        except Exception:
            return False
    time.sleep(0.1)
    try:
        import ctypes
        u = ctypes.windll.user32
        u.keybd_event(0x11, 0, 0, 0)
        time.sleep(0.03)
        u.keybd_event(0x56, 0, 0, 0)
        time.sleep(0.03)
        u.keybd_event(0x56, 0, 0x0002, 0)
        time.sleep(0.03)
        u.keybd_event(0x11, 0, 0x0002, 0)
        time.sleep(0.1)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- BetterGI 暂停/恢复
def _lg_hotkey_cfg_files(cfg):
    """列出可能存放 BetterGI 热键配置的 config.json 路径（去重、保序）。"""
    bgi = cfg.get("bettergi") or {}
    cands = []
    exe = str(bgi.get("exe") or "").strip()
    if exe:
        base = os.path.dirname(exe)
        cands += [os.path.join(base, "User", "config.json"),
                  os.path.join(base, "config.json")]
    cp = str(bgi.get("config") or "").strip()
    if cp:
        if cp.lower().endswith(".json"):
            cands.insert(0, cp)
        else:
            cands += [os.path.join(cp, "config.json"),
                      os.path.join(cp, "User", "config.json")]
    out = []
    for p in cands:
        if p and p not in out:
            out.append(p)
    return out


def _lg_bettergi_hotkey_from_config(cfg=None):
    """只扫 BetterGI 自身配置，返回 (热键名, 配置键名, 配置文件路径)。

    优先 bgiEnabledHotkey（启用/暂停 toggle），没有再取 suspendHotkey、
    cancelTaskHotkey。找不到返回 ("", "", "")。
    """
    cfg = cfg if isinstance(cfg, dict) else load_config()
    for ucfg in _lg_hotkey_cfg_files(cfg):
        if not os.path.isfile(ucfg):
            continue
        try:
            with open(ucfg, "r", encoding="utf-8-sig", errors="ignore") as f:
                txt = f.read()
        except Exception:
            continue
        for key in ("bgiEnabledHotkey", "suspendHotkey", "cancelTaskHotkey"):
            m = _re.search(r'"%s"\s*:\s*"([^"]*)"' % key, txt)
            if m and m.group(1).strip():
                return m.group(1).strip(), key, ucfg
    return "", "", ""


def _lg_bettergi_hotkey(cfg=None):
    """取 BetterGI 启用/暂停热键，返回 (热键名, 来源)。

    一律自动读 BetterGI 自身配置（User/config.json 的 bgiEnabledHotkey，
    缺失时依次回落 suspendHotkey / cancelTaskHotkey），不再有设置项：
    BetterGI 每月/每版都可能换键，跟着它自己的配置走最稳，用户无需配置。
    返回 ("", "") 表示没读到，调用方应跳过按键而不是瞎按。
    """
    cfg = cfg if isinstance(cfg, dict) else load_config()
    hk, _k, _f = _lg_bettergi_hotkey_from_config(cfg)
    return (hk, "bettergi") if hk else ("", "")


def _lg_send_hotkey(name):
    """按下并释放一个热键（支持 "Alt+F11" 这类组合键）。成功返回 True。"""
    vks = _lg_parse_hotkey(name)
    if not vks:
        return False
    try:
        import ctypes
        u = ctypes.windll.user32
        for vk in vks:
            u.keybd_event(vk, 0, 0, 0)
            time.sleep(0.02)
        time.sleep(0.06)
        for vk in reversed(vks):
            u.keybd_event(vk, 0, 0x0002, 0)
            time.sleep(0.02)
        return True
    except Exception:
        return False


def _lg_pause_bettergi(log_func=None, cfg=None):
    """登录期间屏蔽 BetterGI 识别，避免两套逻辑互相抢点击。返回是否已暂停。"""
    hk, src = _lg_bettergi_hotkey(cfg)
    if not hk:
        return False
    if log_func:
        log_func("暂停 BetterGI 识别（热键 %s，来源：%s）..."
                 % (hk, "设置" if src == "settings" else "BetterGI配置"))
    ok = _lg_send_hotkey(hk)
    time.sleep(0.3)
    return ok


def _lg_resume_bettergi(log_func=None, cfg=None):
    """恢复 BetterGI 识别。"""
    hk, src = _lg_bettergi_hotkey(cfg)
    if not hk:
        return False
    if log_func:
        log_func("恢复 BetterGI 识别（热键 %s，来源：%s）..."
                 % (hk, "设置" if src == "settings" else "BetterGI配置"))
    ok = _lg_send_hotkey(hk)
    time.sleep(0.3)
    return ok


# ---------------------------------------------------------------- 主流程
def auto_login_if_needed(account, password, log_func, stop_event, templates_dir,
                         timeout=120, pause_event=None, cfg=None):
    """检测登录界面并自动登录。

    account/password: 账号编辑中的「游戏账号 / 游戏密码」
    templates_dir:    BetterGI LoginAccount/Assets/RecognitionObject
    pause_event:      threading.Event，set=运行 / clear=暂停
    返回: True=登录成功或无需登录；False=失败
    """
    import numpy as np
    account = str(account or "").strip()
    password = str(password or "").strip()
    if not account or not password:
        log_func("未配置游戏账号/密码，跳过自动登录")
        return True
    if not templates_dir or not os.path.isdir(templates_dir):
        log_func("未找到登录模板目录，跳过自动登录")
        return True

    _cfg = cfg if isinstance(cfg, dict) else None
    phone_tpl = os.path.join(templates_dir, LG_TPL_PHONE)
    intl_tpl = os.path.join(templates_dir, LG_TPL_INTL)
    pwd_tpl = os.path.join(templates_dir, LG_TPL_PASSWORD)
    paimon_tpl = os.path.join(templates_dir, LG_TPL_PAIMON)
    logout_tpl = os.path.join(templates_dir, LG_TPL_LOGOUT)
    out_tpl = os.path.join(templates_dir, LG_TPL_OUT)
    save_tpl = os.path.join(templates_dir, LG_TPL_SAVE)
    enter_tpl = os.path.join(templates_dir, LG_TPL_ENTER)
    cb_tpl = os.path.join(templates_dir, LG_TPL_CHECKBOX)
    if not os.path.isfile(cb_tpl):
        alt = os.path.join(os.path.dirname(os.path.abspath(__file__)), LG_TPL_CHECKBOX)
        cb_tpl = alt if os.path.isfile(alt) else ""

    log_func("启动时登录检测...")

    # 等待游戏窗口出现
    hwnd = None
    for _ in range(30):
        if stop_event is not None and stop_event.is_set():
            return False
        hs = _genshin_hwnds()
        if hs:
            hwnd = hs[0]
            break
        time.sleep(2)
    if not hwnd:
        log_func("未检测到原神窗口，跳过登录")
        return True

    win_left = win_top = 0
    last_log_t = 0.0
    fail_count = 0
    start_t = time.time()

    def _rel(rect, x_px, y_px):
        return rect[0] + int(x_px), rect[1] + int(y_px)

    # BetterGI 是否已被本流程暂停：启停热键（自动读 BetterGI 配置）是 toggle
    # 语义，未暂停过就不能"恢复"，否则反而把 BetterGI 关掉、后续一条龙全不跑
    _paused_bg = {"bg": False}

    def _resume_bg():
        if _paused_bg["bg"]:
            _lg_resume_bettergi(log_func, _cfg)
            _paused_bg["bg"] = False

    while time.time() - start_t < timeout:
        if stop_event is not None and stop_event.is_set():
            return False
        if pause_event is not None and not pause_event.is_set():
            pause_event.wait(1.0)
            continue

        if not hwnd or not _lg_win_rect(hwnd):
            hs = _genshin_hwnds()
            if not hs:
                log_func("原神窗口消失，跳过登录")
                return True
            hwnd = hs[0]
        img, rect = _lg_grab(hwnd, log_func)
        if img is None:
            fail_count += 1
            now = time.time()
            if now - last_log_t >= 15:
                log_func("截图失败（已重试 %d 次），等待窗口渲染..." % fail_count)
                last_log_t = now
            try:
                if HAS_GW:
                    for w in gw.getWindowsWithTitle("原神"):
                        if "bettergi" not in (w.title or "").lower():
                            try:
                                w.activate()
                            except Exception:
                                pass
                            break
            except Exception:
                pass
            time.sleep(3)
            continue
        fail_count = 0
        win_left, win_top = rect[0], rect[1]
        H, W = img.shape[:2]

        now = time.time()
        if now - last_log_t >= 15:
            log_func("登录检测中...")
            last_log_t = now

        # 是否在登录界面
        m = _lg_match(img, phone_tpl, 0.65)
        if m is None:
            m = _lg_match(img, intl_tpl, 0.65)
        if m is None:
            if _lg_match(img, paimon_tpl, 0.60) is not None:
                log_func("已在游戏中，跳过登录")
                return True
            gate = _lg_ocr(img, (int(W * 0.30), int(H * 0.80), int(W * 0.40), int(H * 0.12)),
                           psm=6, cfg=_cfg)
            if gate and ("点击进入" in gate or "点击" in gate):
                log_func("已登录（大门界面），跳过登录流程")
                return True
            time.sleep(2)
            continue

        log_func("检测到登录界面，开始自动登录")

        # 短信登录 -> 切账号密码登录
        sms_txt = _lg_ocr(img, (int(W * 0.28), int(H * 0.82), int(W * 0.44), int(H * 0.10)),
                          psm=6, cfg=_cfg)
        if sms_txt and any(k in sms_txt for k in ("短信", "手机", "验证码")):
            log_func("当前为短信验证登录，切换至账号密码登录...")
            sx, sy = _rel(rect, W * 0.39, H * 0.86)
            _lg_click(sx, sy, log_func, "切换账号密码登录")
            time.sleep(1.5)
            img, rect = _lg_grab(hwnd, log_func)
            if img is None:
                log_func("[!] 截图失败，无法继续登录")
                _resume_bg()
                return False
            win_left, win_top = rect[0], rect[1]
            H, W = img.shape[:2]

        # 暂停 BetterGI，避免两套点击逻辑互相干扰
        if _lg_pause_bettergi(log_func, _cfg):
            _paused_bg["bg"] = True

        def _click_in(x_px, y_px, desc=""):
            sx, sy = _rel((win_left, win_top), x_px, y_px)
            _lg_click(sx, sy, log_func, desc)

        def _click_hit(hit, desc=""):
            _click_in(hit[0] + hit[2] / 2.0, hit[1] + hit[3] / 2.0, desc)

        try:
            # 步骤1：已登录账号 -> 退出
            lo = _lg_match(img, logout_tpl, 0.65)
            if lo is not None:
                log_func("检测到已登录账号，退出...")
                _click_hit(lo, "退出按钮")
                time.sleep(1.0)
                img2, rect2 = _lg_grab(hwnd, log_func)
                if img2 is not None:
                    win_left, win_top = rect2[0], rect2[1]
                    oa = _lg_match(img2, out_tpl, 0.65)
                    if oa is not None:
                        _click_hit(oa, "确认退出")
                        time.sleep(0.5)
                    img3, rect3 = _lg_grab(hwnd, log_func)
                    if img3 is not None:
                        win_left, win_top = rect3[0], rect3[1]
                        sv = _lg_match(img3, save_tpl, 0.65)
                        if sv is not None:
                            _click_hit(sv, "保留登录记录")
                            time.sleep(1.0)
                time.sleep(2.0)
                img, rect = _lg_grab(hwnd, log_func)
                if img is None:
                    log_func("[!] 截图失败，无法继续登录")
                    _resume_bg()
                    return False
                win_left, win_top = rect[0], rect[1]
                H, W = img.shape[:2]

            # 步骤2：账号输入框
            img, rect = _lg_grab(hwnd, log_func)
            if img is None:
                log_func("[!] 截图失败，无法继续登录")
                _resume_bg()
                return False
            win_left, win_top = rect[0], rect[1]
            H, W = img.shape[:2]
            box = _lg_match(img, phone_tpl, 0.60) or _lg_match(img, intl_tpl, 0.60)
            if box is not None:
                _click_hit(box, "账号输入框")
                time.sleep(0.3)
            else:
                _click_in(W * 0.5, H * 0.38, "账号区域(兜底)")
                time.sleep(0.3)
            _lg_ctrl_a()
            time.sleep(0.2)
            _lg_paste(account, log_func)
            time.sleep(0.5)
            log_func(" 已输入游戏账号")

            # 步骤3：密码输入框
            pwd_m = _lg_match(img, pwd_tpl, 0.60)
            if pwd_m is not None:
                _click_hit(pwd_m, "密码输入框")
            else:
                _click_in(W * 0.5, H * 0.48, "密码区域(兜底)")
            time.sleep(0.3)
            _lg_ctrl_a()
            time.sleep(0.2)
            _lg_paste(password, log_func)
            time.sleep(0.5)
            log_func(" 已输入游戏密码")

            # 步骤4：勾选全部未勾选框（上=保留登录记录，下=同意协议）
            if cb_tpl:
                img, rect = _lg_grab(hwnd, log_func)
                if img is not None:
                    win_left, win_top = rect[0], rect[1]
                    H = img.shape[0]
                    hits = _lg_scan_all(img, cb_tpl, 0.75)
                    log_func(" 未勾选框：%s" % [(int(h[0]), int(h[1])) for h in hits])
                    if len(hits) >= 2:
                        mid_y = (hits[0][1] + hits[-1][1]) / 2.0
                    else:
                        mid_y = H * 0.55

                    def _label(h):
                        return "保留" if h[1] < mid_y else "同意"

                    for h in hits:
                        lb = _label(h)
                        _click_hit(h, "%s复选框" % lb)
                        time.sleep(0.5)
                        img2, rect2 = _lg_grab(hwnd, log_func)
                        if img2 is None:
                            break
                        win_left, win_top = rect2[0], rect2[1]
                        remain = _lg_scan_all(img2, cb_tpl, 0.75)
                        if len(remain) >= len(hits):
                            log_func("  复选框 %s 没勾上，重试" % lb)
                            time.sleep(0.3)
                            _click_hit(h, "%s复选框（重试）" % lb)
                            time.sleep(0.5)
                        else:
                            log_func("  复选框 %s 已勾选" % lb)
                        hits = remain
                        if not hits:
                            break

            # 步骤5：进入游戏
            img, rect = _lg_grab(hwnd, log_func)
            if img is not None:
                win_left, win_top = rect[0], rect[1]
                H, W = img.shape[:2]
                pos = _lg_ocr_find_text_pos(img, int(W * 0.15), int(H * 0.57),
                                            int(W * 0.70), int(H * 0.30), "进入",
                                            win_left, win_top, cfg=_cfg)
                if pos:
                    _lg_click(pos[0], pos[1], log_func, "进入游戏")
                else:
                    ent = _lg_match(img, enter_tpl, 0.60)
                    if ent is not None:
                        _click_hit(ent, "进入游戏按钮")
                    else:
                        _click_in(W * 0.594, H * 0.81, "进入（兜底）")
            _lg_key_down_up(0x0D)   # Enter 确认

            # 步骤6：交还 BetterGI（_lg_resume_bettergi 已按同一热键 toggle 回启用，
            # 不能再补发一次 F11：热键是 toggle 语义，多发一次会重新禁用 BetterGI）
            _resume_bg()
            log_func("自动登录完成，交还相位检测")
            return True
        except Exception as e:
            log_func("[!] 自动登录出错：%s" % e)
            _resume_bg()
            return False

    log_func("登录检测超时")
    _resume_bg()
    return False


def find_account_by_task(t, cfg):
    """按任务名 / 一条龙配置名定位账号配置（task 里没带 account/password 时的兜底）。

    调度器链路构造的 tasks 只带 name/config_name/uid/mode，账号密码需回头查
    cfg["accounts"]：先按 name 精确匹配，再按 config_name 匹配（账号的 name 或
    其 bettergi/config_name 与之相等），避免任务名改写后取不到账号密码。
    """
    if not isinstance(cfg, dict):
        return {}
    t = t or {}
    name = str(t.get("name") or "").strip()
    cname = str(t.get("config_name") or "").strip()
    accounts = [a for a in (cfg.get("accounts") or []) if isinstance(a, dict)]
    if name:
        for acc in accounts:
            if str(acc.get("name") or "").strip() == name:
                return acc
    if cname:
        for acc in accounts:
            if str(acc.get("config_name") or "").strip() == cname:
                return acc
            # 键名是 bettergi_group（不是 bettergi）；写错的键在 accounts 里不存在，
            # 这段按配置名兜底找账号的分支会永远失配。
            if (str(acc.get("bettergi_group") or "").strip() == cname
                    or str(acc.get("config_name") or "").strip() == cname):
                return acc
    return {}
