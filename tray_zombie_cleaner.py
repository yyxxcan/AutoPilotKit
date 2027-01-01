# -*- coding: utf-8 -*-
"""Windows 10 / 11 系统托盘「僵尸图标」清理。

背景
----
某个程序被强制结束后，系统托盘仍残留它的图标记录（设置 -> 个性化 -> 任务栏 ->
其他系统托盘图标）。本模块从外部清理这条记录，且不硬编码 exe 路径。

三层策略（运行时探测分流，不按版本号硬编码）
--------------------------------------------
0. 静默层（首选）：跨进程枚举托盘 ToolbarWindow32，读出每个按钮归属的 exe，确认该
   进程已不存在后 TB_DELETEBUTTON 精确摘掉这一个按钮。不结束 explorer、不闪桌面、
   不动 TrayNotify 缓存、不重置整机布局。探测不到可解析的 ToolbarWindow32
   （Win11 溢出区是 XAML Island）就自动落到下一层。
   为避免误伤别的程序，本层有四道闸门：①归属路径必须是完整路径（残片一律丢弃）；
   ②按钮自带图标窗口 hWnd 经 IsWindow 仍有效 → 判定为活图标，永不删除；
   ③删除前后核对按钮总数，扫描期间数量变动即整轮放弃（索引错位会砍到相邻图标）；
   ④删完立即 TB_AUTOSIZE + 强制重绘，防止 explorer 图像列表槽位错位把残余图标
   画成透明方块。
1. Win11 精准层：HKCU\\Control Panel\\NotifyIconSettings 下每个数字子项是一条托盘
   记录，读其 ExecutablePath 与目标 exe 路径比对，命中则删除该子项。
   绝不删除 NotifyIconSettings 父键，否则清空全部程序的托盘布局。
2. Win10 兜底层：已永久停用。原实现删除 TrayNotify 下 IconStreams /
   PastIconsStream，副作用是重置整机所有托盘图标的显示/隐藏与排序，波及一切
   无关程序，明确不允许执行。

关键工程约束
------------
* 默认不重启 explorer。调用方显式开启 restart_explorer 时，也只在【本次真的
  删到了托盘按钮/记录】之后重启，且 30 分钟内最多一次：没有可删项就不重启，
  刚重启过也不重启，避免把桌面反复拆了重建。重启用 try/finally 兜住，
  结束失败就不会再拉起多余的 explorer 实例，成功结束则一定拉回来，不留裸桌面。
* Win11 上第一层未匹配时默认【不做】Win10 兜底，避免白白重置整机布局；
  现在进一步：任何系统上都不执行全局兜底，静默层处理不了就只报告原因退出。
* 清理范围固定为 MANAGED_PROC_NAMES 两个受管程序（BetterGI / TeyvatGuide），
  不再把当前进程自身（源码运行时即 python.exe）当目标。
  胡桃工具箱已不在范围内：用户不再使用它，多一个名字就多一分误清风险。
* 默认只做规范化绝对路径完全相等匹配；allow_name_match 仅比文件名，有误删风险。
* 删除前先备份：reg export 整个父键 + TrayNotify 原始字节(JSON/base64)，可回滚。

命令行
------
    python tray_zombie_cleaner.py --dry-run             # 预演，只列出将删除的条目
    python tray_zombie_cleaner.py                       # 真删（仅静默层，不重启 explorer）
    python tray_zombie_cleaner.py --no-silent           # 禁用静默层，直接走注册表路径
    python tray_zombie_cleaner.py --no-restart          # 兼容旧用法，现已无实际作用
    python tray_zombie_cleaner.py --fallback-win10      # 已停用：全局兜底不再执行
    python tray_zombie_cleaner.py --name-match          # 允许同文件名宽松匹配
    python tray_zombie_cleaner.py --exe D:\\App\\a.exe   # 清理指定程序的残留

集成用法（不改动既有流程）
--------------------------
    import tray_zombie_cleaner as tzc

    rep = tzc.clean_tray_zombies(dry_run=True)          # 只读预演
    if rep.matched or rep.fallback_used:
        rep = tzc.clean_tray_zombies()                  # 真正执行
        print(rep.summary())
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import subprocess
import sys
import time
import winreg
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------- 常量

# Win11 托盘记录父键（相对 HKCU）
NOTIFY_ICON_SETTINGS = r"Control Panel\NotifyIconSettings"

# TrayNotify：新路径（Win8+ 实际使用）与旧路径（Win7 遗留），一并兼容
TRAYNOTIFY_NEW = (r"Software\Classes\Local Settings\Software\Microsoft"
                  r"\Windows\CurrentVersion\TrayNotify")
TRAYNOTIFY_OLD = r"Software\Microsoft\Windows\CurrentVersion\Explorer\TrayNotify"

# 需要删除的缓存值；删除后 explorer 按实际图标重建（代价是布局重置）
TRAYNOTIFY_VALUES = ("IconStreams", "PastIconsStream")

# 64 位视图：HKCU\Control Panel 无重定向，显式指定更稳
_WOW64 = getattr(winreg, "KEY_WOW64_64KEY", 0)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

_EXE_NAME = "explorer.exe"

# Win11 起始 build
_WIN11_BUILD = 22000

# 重启资源管理器的最小间隔（秒）。收尾时即使真删到了僵尸按钮，
# 距上次重启不足这个时间也不再重启：桌面被反复拆掉重建对用户是纯打扰。
# 30 分钟对「清理托盘残留」这种低频维护动作足够，手动刷新不受此限制。
RESTART_MIN_INTERVAL = 1800.0

# 受管第三方程序的进程名白名单（全小写）。
# 这些程序由本工具/宿主程序启动并结束，它们残留的托盘图标必须能清理，
# 且调用方常常拿不到它们的真实 exe 路径（Store 版胡桃注册的是
# "{6D809377-...}\WindowsApps\...\Snap.Hutao.Remastered.exe" 这种 GUID 路径），
# 只靠「exe 全路径完全相等」永远匹配不上，僵尸图标会一直留着。
# 白名单只影响这几个明确名字，比 allow_name_match（任意同名 exe）安全得多。
MANAGED_PROC_NAMES = frozenset({
    "bettergi.exe",
    "teyvatguide.exe",
})

# 系统外壳进程，任何情况下都不许当成清理目标。
# 桌面/任务栏/输入法这些进程自己就挂托盘，一旦被误判成僵尸，用户看到的是
# 「系统托盘整块没了」，代价远大于留一个僵尸图标。
SYSTEM_PROC_NAMES = frozenset({
    "explorer.exe",
    "shellexperiencehost.exe",
    "searchapp.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "textinputhost.exe",
    "runtimebroker.exe",
    "applicationframehost.exe",
    "dwm.exe",
    "sihost.exe",
    "ctfmon.exe",
})

# 存活保护开关的默认值：进程还活着 → 它的托盘图标就是活图标，一律不动。
# 僵尸图标的定义是「进程已经退出、图标还留着」，所以「进程在跑」本身就是
# 最强的一条反向判据，两个清理层都必须先过这一关再谈匹配。
PROTECT_RUNNING_DEFAULT = True


# --------------------------------------------------------------------- 数据结构

@dataclass
class NotifyEntry:
    """NotifyIconSettings 下的一条托盘记录。"""

    subkey: str            # 数字子项名
    raw_path: str          # ExecutablePath 原始值
    norm_path: str         # 规范化路径；空表示不可用于匹配
    reason: str = ""       # 不可匹配原因：empty / guid / no-ExecutablePath / ...


@dataclass
class CleanReport:
    """清理结果，供 CLI 打印或 GUI 展示。"""

    is_win11: bool = False
    key_exists: bool = False
    dry_run: bool = False
    scanned: int = 0
    matched: List[Tuple[str, str]] = field(default_factory=list)
    deleted: List[Tuple[str, str]] = field(default_factory=list)
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    backup_reg: Optional[str] = None
    fallback_used: bool = False
    traynotify_removed: List[str] = field(default_factory=list)
    traynotify_backup: Optional[str] = None
    explorer_restarted: bool = False
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    # 静默层（跨进程删按钮，不重启 explorer）结果
    silent_probed: int = 0
    silent_scanned: int = 0
    silent_zombies: List[Tuple[str, str]] = field(default_factory=list)
    silent_deleted: List[Tuple[str, str]] = field(default_factory=list)
    silent_live: int = 0
    silent_unresolved: int = 0
    silent_error: Optional[str] = None

    @property
    def changed(self) -> bool:
        """本次是否真的动过托盘（删按钮或删注册表记录都算）。"""
        return bool(self.deleted or self.traynotify_removed or self.silent_deleted)

    def summary(self) -> str:
        lines = ["=== 托盘僵尸图标清理报告 ==="]
        lines.append("系统: %s%s" % (
            "Windows 11" if self.is_win11 else "Windows 10 或更早",
            "（预演模式，未做任何修改）" if self.dry_run else ""))
        lines.append("NotifyIconSettings: %s，扫描子项 %d 个" % (
            "存在" if self.key_exists else "不存在", self.scanned))
        if self.matched:
            lines.append("匹配到 %d 条:" % len(self.matched))
            for sub, exe in self.matched:
                lines.append("  - [%s] %s" % (sub, exe))
        else:
            lines.append("匹配到 0 条")
        if self.skipped:
            lines.append("跳过 %d 条:" % len(self.skipped))
            for sub, why in self.skipped:
                lines.append("  - [%s] %s" % (sub, why))
        if self.backup_reg:
            lines.append("注册表备份: %s" % self.backup_reg)
        if self.fallback_used:
            lines.append("Win10 兜底: 删除 %d 个缓存值 %s" % (
                len(self.traynotify_removed), self.traynotify_removed))
            if self.traynotify_backup:
                lines.append("缓存字节备份: %s" % self.traynotify_backup)
        if self.silent_error:
            lines.append("静默层: 不可用（%s）" % self.silent_error)
        elif self.silent_probed:
            lines.append("静默层: 工具栏 %d 个，按钮 %d 个，僵尸 %d 个，已删 %d 个"
                         "（不重启 explorer、托盘布局不变）" % (
                             self.silent_probed, self.silent_scanned,
                             len(self.silent_zombies), len(self.silent_deleted)))
            for area, exe in self.silent_deleted:
                lines.append("  - [%s] %s" % (area, exe))
            if self.silent_live:
                lines.append("  进程仍存活的按钮 %d 个（保留）" % self.silent_live)
            if self.silent_unresolved:
                lines.append("  归属解析失败的按钮 %d 个（保守跳过，不删）" % self.silent_unresolved)
        lines.append("已删除子项: %d 个" % len(self.deleted))
        lines.append("Explorer 重启: %s" % ("是" if self.explorer_restarted else "否"))
        for n in self.notes:
            lines.append("提示: %s" % n)
        for e in self.errors:
            lines.append("错误: %s" % e)
        return "\n".join(lines)


# --------------------------------------------------------------------- 路径工具

def _norm_path(path: str) -> str:
    """规范化 exe 路径用于比对。

    去引号 -> 展开环境变量（%SystemRoot% 形式）-> normpath -> normcase。
    normcase 在 Windows 上等价于「转小写 + 斜杠统一为反斜杠」，正好满足
    「忽略大小写、统一斜杠方向」的要求。
    """
    if not path or not isinstance(path, str):
        return ""
    p = path.strip().strip('"').strip()
    if not p:
        return ""
    p = os.path.expandvars(p)
    try:
        p = os.path.normpath(p)
    except (OSError, ValueError):
        return ""
    p = os.path.normcase(p)
    if len(p) > 3:                 # 保留盘符根 "c:\\"
        p = p.rstrip("\\")
    return p


def collect_target_exes(extra: Optional[Sequence[str]] = None) -> List[str]:
    """收集显式指定的目标 exe 路径，绝不自作主张扩充范围。

    历史上这里会自动把 sys.executable 与当前进程映像路径塞进目标集合，
    源码运行时那等于 python.exe——机器上任何用同一解释器跑的托盘程序都会
    被当成清理目标，属于明确的误清。现在只认调用方显式传入的路径；
    真正的清理范围由 MANAGED_PROC_NAMES 两个受管程序名决定。
    """
    raw: List[str] = [p for p in (extra or []) if p]

    out: List[str] = []
    seen = set()
    for p in raw:
        key = _norm_path(p)
        if key and key not in seen:
            seen.add(key)
            out.append(p)
    return out


def is_windows_11() -> bool:
    """build >= 22000 视为 Win11。判断失败按 Win10 处理（更保守）。"""
    try:
        return sys.getwindowsversion().build >= _WIN11_BUILD
    except Exception:
        return False


def default_backup_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AutoPilotKit", "TrayIconBackup")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _restart_gate() -> Tuple[bool, str]:
    """重启 explorer 的时间闸门：RESTART_MIN_INTERVAL 内只放行一次。

    返回 (是否放行, 说明)。放行时会立刻写入时间戳，避免并发子进程同时重启。
    时间戳落在备份目录下，跨进程共享（收尾清理跑在独立子进程里，
    进程内变量记不住上一次是什么时候）。
    """
    stamp = os.path.join(default_backup_dir(), ".explorer_restart_stamp")
    now = time.time()
    try:
        if now - os.path.getmtime(stamp) < RESTART_MIN_INTERVAL:
            left = int(RESTART_MIN_INTERVAL - (now - os.path.getmtime(stamp)))
            return False, "距上次重启资源管理器不足 %d 分钟（还需 %d 分钟），本次跳过重启" % (
                int(RESTART_MIN_INTERVAL // 60), max(1, left // 60))
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        with open(stamp, "a", encoding="utf-8"):
            pass
        os.utime(stamp, (now, now))
    except OSError:
        # 记不下来时间戳就保守放行：宁可重启一次，也不要让该做的清理长期不生效
        return True, ""
    return True, ""


# --------------------------------------------------------------------- 注册表：Win11 层

def _open_notify_key(sam: int):
    return winreg.OpenKey(winreg.HKEY_CURRENT_USER, NOTIFY_ICON_SETTINGS, 0,
                          sam | _WOW64)


def list_notify_entries() -> Optional[List[NotifyEntry]]:
    """枚举 NotifyIconSettings 下所有数字子项。

    返回 None 表示父键不存在（Win10 或从未产生托盘记录）。
    单个子项读取失败只记录原因，不中断整轮扫描。
    """
    try:
        hkey = _open_notify_key(winreg.KEY_READ)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError("打开 NotifyIconSettings 失败: %s" % exc) from exc

    entries: List[NotifyEntry] = []
    try:
        idx = 0
        while True:
            try:
                sub = winreg.EnumKey(hkey, idx)      # 只能靠异常收尾，不能用计数
            except OSError:
                break
            idx += 1
            if not sub.isdigit():
                continue

            try:
                sub_key = winreg.OpenKey(hkey, sub, 0, winreg.KEY_READ)
            except OSError as exc:
                entries.append(NotifyEntry(sub, "", "", "open-failed: %s" % exc))
                continue
            try:
                try:
                    raw, _typ = winreg.QueryValueEx(sub_key, "ExecutablePath")
                except FileNotFoundError:
                    entries.append(NotifyEntry(sub, "", "", "no-ExecutablePath"))
                    continue
                except OSError as exc:
                    entries.append(NotifyEntry(sub, "", "", "read-failed: %s" % exc))
                    continue
            finally:
                winreg.CloseKey(sub_key)

            if not isinstance(raw, str):
                entries.append(NotifyEntry(sub, "", "", "non-string-value"))
                continue
            raw = raw.strip()
            if not raw:
                entries.append(NotifyEntry(sub, raw, "", "empty"))
                continue
            if raw.startswith("{"):
                # KNOWNFOLDERID 形式（如 {6D809377-...}\x.exe）：先尝试展开成真实路径，
                # 展开不了才跳过。MSIX / Store 版应用普遍写这种形式，不展开就永远清不到。
                expanded = _expand_known_folder(raw)
                if not expanded or expanded == raw:
                    entries.append(NotifyEntry(sub, raw, "",
                                               "known-folder-unresolved"))
                    continue
                norm = _norm_path(expanded)
                if not norm:
                    entries.append(NotifyEntry(sub, expanded, "",
                                               "known-folder-unparsable"))
                    continue
                entries.append(NotifyEntry(sub, raw, norm, ""))
                continue
            norm = _norm_path(raw)
            if not norm:
                entries.append(NotifyEntry(sub, raw, "", "unparsable"))
                continue
            entries.append(NotifyEntry(sub, raw, norm, ""))
    finally:
        winreg.CloseKey(hkey)

    return entries


def _match_reason(entry: NotifyEntry, targets: set, names: set,
                  allow_name_match: bool, live: Optional[set] = None,
                  protect_running: bool = PROTECT_RUNNING_DEFAULT) -> str:
    """判断一条托盘记录该不该删，返回判定原因（空串 = 不是清理目标）。

    返回值语义：
      ""        不是目标程序，不碰
      "running" 路径命中目标，但该程序当前还在运行 → 图标是活的，必须保留
      "path"    路径命中目标且程序已退出 → 这就是僵尸记录，可删

    「进程还在跑就保留」是这一层的硬护栏。旧实现只比路径不看存活，
    于是 BetterGI / TeyvatGuide 正在正常使用的时候，它们的托盘记录
    也会被整条删掉，用户看到的就是「清理把别的软件的图标一起清了」。
    僵尸图标本来就是「进程已退出、图标还留着」，进程在跑就不可能是僵尸。
    """
    if not entry.norm_path:
        return ""
    base = os.path.basename(entry.norm_path).lower()
    hit = (entry.norm_path in targets
           or base in MANAGED_PROC_NAMES
           or (allow_name_match and base in names))
    if not hit:
        return ""
    if base in SYSTEM_PROC_NAMES:
        return ""                     # 系统外壳进程：永远不碰
    if protect_running and live and base in live:
        return "running"
    return "path"


def _match_entry(entry: NotifyEntry, targets: set, names: set,
                 allow_name_match: bool, live: Optional[set] = None,
                 protect_running: bool = PROTECT_RUNNING_DEFAULT) -> bool:
    """匹配规则：默认只认规范化全路径完全相等。"""
    return _match_reason(entry, targets, names, allow_name_match,
                         live, protect_running) == "path"


def _delete_notify_subkey(sub: str) -> None:
    hkey = _open_notify_key(winreg.KEY_ALL_ACCESS)
    try:
        winreg.DeleteKey(hkey, sub)      # 只删子项，父键永远不动
    finally:
        winreg.CloseKey(hkey)


def _notify_subkey_exists(sub: str) -> bool:
    """删完回读：判断子项是否还在。

    Win11 22H2+ 的托盘状态由 explorer 进程内的 XAML 模型持有，删掉子项后
    它可能在毫秒级把状态写回去。不回读就报"已清理"等于假成功。
    """
    try:
        hkey = _open_notify_key(winreg.KEY_READ)
    except OSError:
        return False
    try:
        try:
            winreg.OpenKey(hkey, sub, 0, winreg.KEY_READ)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True
    finally:
        winreg.CloseKey(hkey)



# --------------------------------------------------------------------- 注册表：Win10 层

def _read_value(sub_path: str, name: str):
    try:
        hkey = winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub_path, 0,
                              winreg.KEY_READ | _WOW64)
    except OSError:
        return None
    try:
        return winreg.QueryValueEx(hkey, name)
    except OSError:
        return None
    finally:
        winreg.CloseKey(hkey)


def _delete_value(sub_path: str, name: str) -> bool:
    # 硬门禁：IconStreams / PastIconsStream 是 explorer 维护的整机托盘共享缓存，
    # 删掉会把所有程序（含与本次毫无关系的程序）的托盘图标显示/隐藏、溢出区归属、
    # 排序全部重置为默认。无论上游参数怎么变，这两个值一律拒绝删除。
    if sub_path in (TRAYNOTIFY_NEW, TRAYNOTIFY_OLD) and name in TRAYNOTIFY_VALUES:
        return False
    try:
        hkey = winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub_path, 0,
                              winreg.KEY_SET_VALUE | _WOW64)
    except OSError:
        return False
    try:
        winreg.DeleteValue(hkey, name)
        return True
    except OSError:
        return False
    finally:
        winreg.CloseKey(hkey)


def _backup_traynotify(dest_dir: str) -> Optional[str]:
    """把 IconStreams / PastIconsStream 的原始字节存成 JSON(base64)，便于回滚。"""
    items = []
    for sub in (TRAYNOTIFY_NEW, TRAYNOTIFY_OLD):
        for name in TRAYNOTIFY_VALUES:
            got = _read_value(sub, name)
            if not got:
                continue
            data, typ = got
            if not isinstance(data, bytes):
                continue
            items.append({
                "sub": sub,
                "name": name,
                "type": int(typ),
                "data_b64": base64.b64encode(data).decode("ascii"),
            })
    if not items:
        return None
    try:
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, "TrayNotify_%s.json" % _stamp())
        with open(path, "w", encoding="utf-8") as fp:
            json.dump({"items": items}, fp, ensure_ascii=False, indent=2)
        return path
    except OSError:
        return None


def restore_traynotify(backup_json: str) -> Tuple[bool, str]:
    """把备份的 TrayNotify 缓存写回注册表（回滚用）。建议配合重启 explorer。"""
    try:
        with open(backup_json, "r", encoding="utf-8") as fp:
            payload = json.load(fp)
        items = payload.get("items") or []
    except (OSError, ValueError) as exc:
        return False, "读取备份失败: %s" % exc

    done = []
    for it in items:
        sub = it.get("sub")
        name = it.get("name")
        try:
            data = base64.b64decode(it.get("data_b64") or "")
        except Exception:
            continue
        if not sub or not name or not data:
            continue
        try:
            hkey = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, sub, 0,
                                      winreg.KEY_SET_VALUE | _WOW64)
        except OSError as exc:
            return False, "打开 %s 失败: %s" % (sub, exc)
        try:
            winreg.SetValueEx(hkey, name, 0, winreg.REG_BINARY, data)
            done.append("%s\\%s" % (sub, name))
        except OSError as exc:
            return False, "写回 %s\\%s 失败: %s" % (sub, name, exc)
        finally:
            winreg.CloseKey(hkey)
    return True, "已写回 %d 个值: %s" % (len(done), done)


# ------------------------------------------------------- 静默层：精确删托盘按钮
# 为什么不按系统版本号硬编码：Win10 / Win11 的差别是「托盘结构差」而不是「版本差」，
# 少数环境的版本号与结构并不对应。所以这里检测的是「能不能跨进程枚举托盘
# ToolbarWindow32 并解析出每个按钮归属的 exe」：
#   * 能 -> TB_DELETEBUTTON 摘掉僵尸按钮，工具栏立即重绘，不结束 explorer、不闪桌面、
#     不动 TrayNotify 缓存、不重置整机布局（Win10 走这条）。
#   * 不能（Win11 溢出区是 XAML Island，没有 ToolbarWindow32）-> 返回 False，
#     由调用方回落到注册表精准层。
# 删除三重闸门，任一不满足都不删：
#   1. 按钮能解析出 exe 路径；2. 该路径命中目标程序；3. 同名进程当前确实已不存在。

_TB_BUTTONCOUNT = 0x0418
_TB_GETBUTTON = 0x0417
_TB_DELETEBUTTON = 0x0416
_TB_AUTOSIZE = 0x0419
_TBBUTTON_SIZE = 32        # x64：iBitmap4 + idCommand4 + fsState1 + fsStyle1 + reserved6 + dwData8 + iString8
_TBBUTTON_DWDATA = 16      # dwData 在 TBBUTTON 内的偏移
_TB_REMOTE_BTN = 256
_TB_REMOTE_TXT = 2048

_PROC_VM_OPERATION = 0x0008
_PROC_VM_READ = 0x0010
_PROC_VM_WRITE = 0x0020
_PROC_QUERY_INFORMATION = 0x0400
_MEM_COMMIT = 0x1000
_MEM_RESERVE = 0x2000
_MEM_RELEASE = 0x8000
_PAGE_READWRITE = 0x04
_TH32CS_SNAPPROCESS = 0x00000002


def _class_windows(cls_name: str) -> List[int]:
    """枚举指定类名的顶层窗口（含不可见的溢出区窗口）。"""
    u32 = ctypes.windll.user32
    out: List[int] = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(hwnd, buf, 256)
        if buf.value == cls_name:
            out.append(hwnd)
        return True

    u32.EnumWindows(proto(_cb), 0)
    return out


def _class_children(parent: int, cls_name: str) -> List[int]:
    """枚举指定父窗口下该类名的子窗口。"""
    u32 = ctypes.windll.user32
    out: List[int] = []
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _cb(hwnd, _lparam):
        buf = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(hwnd, buf, 256)
        if buf.value == cls_name:
            out.append(hwnd)
        return True

    u32.EnumChildWindows(parent, proto(_cb), 0)
    return out


def _ancestor_classes(hwnd: int, limit: int = 6) -> set:
    """取窗口的祖先类名集合，用来确认它确实位于托盘图标区。"""
    u32 = ctypes.windll.user32
    out = set()
    cur = hwnd
    for _ in range(limit):
        cur = u32.GetParent(cur)
        if not cur:
            break
        buf = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(cur, buf, 256)
        out.add(buf.value)
    return out


# 只有挂在 SysPager / TrayNotifyWnd 下的 ToolbarWindow32 才是托盘图标区。任务栏上
# 还有 TrayDummySearchControl 等同类窗口，那里不是图标，必须排除，避免误删。
_TRAY_ANCESTORS = ("SysPager", "TrayNotifyWnd")


def tray_toolbars() -> List[Tuple[str, int]]:
    """收集托盘图标工具栏：可见区（Shell_TrayWnd）与溢出区（NotifyIconOverflowWindow）。

    返回 [(所在区域, 工具栏句柄)]。空列表表示当前系统没有可枚举的原生 ToolbarWindow32。
    """
    found: List[Tuple[str, int]] = []
    seen = set()
    wanted = set(_TRAY_ANCESTORS)

    def _add(area: str, hwnd: int) -> None:
        if hwnd and hwnd not in seen:
            seen.add(hwnd)
            found.append((area, hwnd))

    for top in _class_windows("Shell_TrayWnd"):
        for tb in _class_children(top, "ToolbarWindow32"):
            if _ancestor_classes(tb) & wanted:
                _add("可见区", tb)
    for top in _class_windows("NotifyIconOverflowWindow"):
        for tb in _class_children(top, "ToolbarWindow32"):
            _add("溢出区", tb)
    return found


def xaml_tray_active() -> bool:
    """Win11 22H2+ 是否在用 XAML 版任务栏/托盘（此时没有 Win32 托盘按钮可删）。

    判断依据：新任务栏会创建 XamlExplorerHostIslandWindow，
    溢出面板换成 TopLevelWindowForOverflowXamlIsland。两者出现即说明
    托盘不再由 ToolbarWindow32 承载，静默层注定拿不到按钮。
    """
    u32 = ctypes.windll.user32
    for cls in ("TopLevelWindowForOverflowXamlIsland",
                "XamlExplorerHostIslandWindow"):
        try:
            if u32.FindWindowW(cls, None):
                return True
        except Exception:
            continue
    return False


def _expand_known_folder(path: str) -> str:
    """把 {KnownFolder-GUID}\\... 形式的前缀展开成真实目录。

    Store 应用（如新版胡桃）注册托盘图标时给的是
    "{6D809377-...}\\WindowsApps\\...\\xx.exe" 这种形式，不展开就跟目标路径比对不上，
    僵尸图标会永远漏掉。
    """
    if not path or not path.startswith("{"):
        return path
    end = path.find("}")
    if end < 0:
        return path
    guid_str = path[:end + 1]
    rest = path[end + 1:].lstrip("\\")
    try:
        clsid = ctypes.create_string_buffer(16)
        if ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(guid_str), clsid) != 0:
            return path
        pw = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        shell32.SHGetKnownFolderPath.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                                 ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(clsid), 0, None, ctypes.byref(pw))
        if hr != 0 or not pw.value:
            return path
        base = pw.value
        ctypes.windll.ole32.CoTaskMemFree(pw)
        return os.path.join(base, rest) if rest else base
    except Exception:
        return path


def _window_pid(hwnd: int) -> int:
    pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _read_remote(handle, addr: int, size: int) -> bytes:
    if not addr:
        return b""
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    ok = ctypes.windll.kernel32.ReadProcessMemory(
        handle, ctypes.c_void_p(addr), buf, size, ctypes.byref(got))
    return buf.raw[:got.value] if ok else b""


def _valid_exe_path(text: str) -> str:
    """判断扫描出的字符串是不是一条『完整』的可执行文件路径。

    扫描是按 2 字节步长滑动的，同一个路径串会被匹配出很多份，且大量是
    从中间截断的残片（如 "38BF404-1D43-42F2-...\\explorer.exe" 丢了开头的
    "{F"）。残片归一化后的 basename 仍然是 explorer.exe，一旦落到白名单比对
    就会莫名其妙命中，所以这里只认三种合法开头：
      * "{KnownFolder-GUID}\\..."  Store 应用注册的形式
      * "X:\\..."                  盘符绝对路径
      * "\\\\server\\share\\..."    UNC 路径
    返回规范化前的原始串；不合法返回空串（调用方据此跳过该按钮）。
    """
    if not text:
        return ""
    t = text.strip()
    if t.startswith("{"):
        return t
    if len(t) > 3 and t[1] == ":" and t[2] in ("\\", "/") and t[0].isalpha():
        return t
    if t.startswith("\\\\") and len(t) > 5:
        return t
    return ""


def _scan_wide_exe(raw: bytes) -> List[Tuple[int, str]]:
    """在原始字节里找 UTF-16-LE 形式的 exe 路径。

    dwData 指向的私有结构没有跨版本稳定的固定偏移，只能扫描定位，
    这也是本层宁可「扫不到就不删」的原因。扫描结果必须再经 _valid_exe_path
    过滤，只保留完整路径，残片一律丢弃。
    """
    hits: List[Tuple[int, str]] = []
    for off in range(0, max(0, len(raw) - 8), 2):
        text = raw[off:off + 520].decode("utf-16-le", "ignore").split("\x00")[0]
        if len(text) > 6 and ".exe" in text.lower() and "\\" in text:
            good = _valid_exe_path(text)
            if good:
                hits.append((off, good))
    seen, out = set(), []
    for off, text in hits:            # 去重，保留首次出现
        key = text.lower()
        if key not in seen:
            seen.add(key)
            out.append((off, text))
    return out


def _pick_entry_exe(paths: Sequence[Tuple[int, str]], targets: set, names: set,
                    allow_name_match: bool) -> str:
    """从一枚托盘按钮的 TRAYDATA 扫描结果里挑出「唯一可信」的归属 exe。

    旧实现直接取 paths[0]，等于按内存扫到的第一条字符串认归属：那条既可能
    是残片，也可能是 szTip 之类字段里夹带的文字，更可能这枚按钮的 dwData
    在当前 Windows 版本上压根不是标准 TRAYDATA。按第一条猜归属，结果就是
    「清理别人的图标」。这里只在扫描结果里找命中目标集合的路径，并要求命中
    的目标文件名只有一种；命中两种以上或一种都没有，返回空串让调用方跳过。
    """
    hits = {}
    for _off, raw in paths:
        exe = _expand_known_folder(raw)
        norm = _norm_path(exe)
        if not norm:
            continue
        base = os.path.basename(norm).lower()
        if base in SYSTEM_PROC_NAMES:
            continue
        if not (norm in targets or base in MANAGED_PROC_NAMES
                or (allow_name_match and base in names)):
            continue
        hits.setdefault(base, exe)
    if len(hits) == 1:
        return next(iter(hits.values()))
    return ""


def live_process_names() -> set:
    """当前存活进程的 exe 文件名集合（小写）。

    走 Toolhelp 快照而不是 psutil，少一个依赖；失败返回空集合，
    调用方据此放弃静默层（没有进程名单就判不了僵尸，宁可不动）。
    """
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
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
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]

    names = set()
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return names
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile:
                names.add(entry.szExeFile.lower())
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return names


def _plan_victims(candidates: Sequence[Tuple[int, str, str, bool]],
                  live: set, protect_running: bool = PROTECT_RUNNING_DEFAULT
                  ) -> Tuple[List[Tuple[int, str]], int, int]:
    """把候选按钮分成「可以删」与「保留」，删除判定全部集中在这里。

    candidates 每项是 (按钮序号, 归属 exe, 归一化文件名, 图标窗口是否有效)。

    判定顺序：
    1. 图标窗口仍然有效 → 这是程序正在用的图标，永远不删。
    2. 程序已经退出 → 僵尸按钮，删。
    3. 程序还在跑，但同一程序另有一枚健康图标 → 删这枚失效的。
       这就是用户说的「透明、点了没反应的图标」：程序重启过一次，旧按钮的
       托盘窗口销毁了，按钮本身还挂在工具栏上。
    4. 程序还在跑，又找不到它的健康图标 → 判不清是谁的，保留不动。

    返回 (可删列表, 因判不清而保留的数量, 重启残留数量)。
    """
    alive_icons: dict = {}
    for _i, _exe, base, alive in candidates:
        if alive:
            alive_icons[base] = alive_icons.get(base, 0) + 1

    victims: List[Tuple[int, str]] = []
    kept_live = 0
    dup_stale = 0
    for i, exe, base, alive in candidates:
        if alive:
            continue
        if base in live:
            if alive_icons.get(base, 0) > 0:
                dup_stale += 1
            elif protect_running:
                kept_live += 1
                continue
            else:
                dup_stale += 1
        victims.append((i, exe))
    return victims, kept_live, dup_stale


def _silent_layer(report: CleanReport, targets: set, names: set,
                  allow_name_match: bool = False, dry_run: bool = False,
                  protect_running: bool = PROTECT_RUNNING_DEFAULT) -> bool:
    """跨进程精确删除僵尸托盘按钮，不结束 explorer。

    返回 True 表示「静默层可用且已处理」——上层必须跳过注册表删子项与 explorer 重启；
    返回 False 表示当前系统没有可解析的托盘工具栏（如 Win11 XAML Island），
    上层应回落到注册表精准层。dry_run=True 时只探测、绝不删除。
    """
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    u32.SendMessageW.restype = ctypes.c_ssize_t
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
    k32.VirtualAllocEx.restype = ctypes.c_void_p
    k32.VirtualAllocEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.c_ulong, ctypes.c_ulong]
    k32.VirtualFreeEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]
    k32.ReadProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]

    toolbars = tray_toolbars()
    report.silent_probed = len(toolbars)
    if not toolbars:
        if xaml_tray_active():
            report.silent_error = (
                "Win11 22H2+ 新任务栏：托盘已 XAML 化，没有可操作的 "
                "ToolbarWindow32，静默层不可用（改走注册表精准层）")
        else:
            report.silent_error = "没有可枚举的托盘 ToolbarWindow32（托盘未就绪）"
        return False

    live = live_process_names()
    if not live:
        report.silent_error = "进程列表枚举失败，静默层放弃（判不了僵尸，避免误删）"
        return False

    access = _PROC_VM_OPERATION | _PROC_VM_READ | _PROC_VM_WRITE | _PROC_QUERY_INFORMATION
    dup_stale = 0
    for area, tb in toolbars:
        # 系统图标区（SysPager 下的工具栏＝音量/网络/电源）永不操作：
        # 动了它会导致托盘结构塌缩（系统图标不绘制、应用图标宽度归零）。
        if "SysPager" in _ancestor_classes(tb):
            report.notes.append("跳过系统图标区工具栏（音量/网络/电源），永不操作")
            continue
        victims: List[Tuple[int, str]] = []
        pid = _window_pid(tb)
        handle = k32.OpenProcess(access, False, pid)
        if not handle:
            report.silent_error = "%s工具栏 OpenProcess 失败（pid=%d）" % (area, pid)
            continue
        remote_btn = 0
        remote_txt = 0
        try:
            total = int(u32.SendMessageW(tb, _TB_BUTTONCOUNT, 0, 0))
            report.silent_scanned += max(0, total)
            remote_btn = k32.VirtualAllocEx(handle, None, _TB_REMOTE_BTN,
                                            _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE)
            remote_txt = k32.VirtualAllocEx(handle, None, _TB_REMOTE_TXT,
                                            _MEM_COMMIT | _MEM_RESERVE, _PAGE_READWRITE)
            if not remote_btn:
                report.silent_error = "%s工具栏申请远程内存失败" % area
                continue
            candidates: List[Tuple[int, str, str, bool]] = []
            for i in range(total):
                if not u32.SendMessageW(tb, _TB_GETBUTTON, i, ctypes.c_void_p(remote_btn)):
                    report.silent_unresolved += 1
                    continue
                raw_btn = _read_remote(handle, remote_btn, _TBBUTTON_SIZE)
                if len(raw_btn) < _TBBUTTON_SIZE:
                    report.silent_unresolved += 1
                    continue
                dwdata = int.from_bytes(raw_btn[_TBBUTTON_DWDATA:_TBBUTTON_DWDATA + 8], "little")
                # 硬护栏 1：dwData 指向的 TRAYDATA 前 8 字节就是该图标的隐藏窗口
                # 句柄。窗口还在（IsWindow 为真）＝图标仍然有效，不管它的 exe 名字
                # 多像受管程序，一律不删。这是「不动别人图标」的第一道也是最硬的
                # 一道判据：实测托盘上每个活图标的这个句柄都能通过 IsWindow。
                hwnd_raw = _read_remote(handle, dwdata, 8) if dwdata else b""
                tray_hwnd = int.from_bytes(hwnd_raw, "little") if len(hwnd_raw) >= 8 else 0
                alive_icon = bool(tray_hwnd and u32.IsWindow(tray_hwnd))
                paths = _scan_wide_exe(_read_remote(handle, dwdata, 1024)) if dwdata else []
                exe = _pick_entry_exe(paths, targets, names, allow_name_match) if paths else ""
                if not exe:
                    if alive_icon:
                        report.silent_live += 1       # 活图标：认不出归属也不删
                    else:
                        report.silent_unresolved += 1  # 窗口已销毁又认不出归属，保守跳过
                    continue
                base = os.path.basename(_norm_path(exe)).lower()
                if base in SYSTEM_PROC_NAMES:
                    continue                          # 系统外壳进程，永不碰
                candidates.append((i, exe, base, alive_icon))
                if alive_icon:
                    report.silent_live += 1

            planned, _kept, _dup = _plan_victims(candidates, live, protect_running)
            dup_stale += _dup
            report.silent_live += _kept
            for i, exe in planned:
                victims.append((i, exe))
                report.silent_zombies.append((area, exe))
        finally:
            if remote_btn:
                k32.VirtualFreeEx(handle, ctypes.c_void_p(remote_btn), 0, _MEM_RELEASE)
            if remote_txt:
                k32.VirtualFreeEx(handle, ctypes.c_void_p(remote_txt), 0, _MEM_RELEASE)
            k32.CloseHandle(handle)

        # 倒序删，避免删掉前面的按钮导致后面的索引漂移
        if victims and not dry_run:
            # 硬护栏 2：动手前重新读一次按钮总数。托盘图标增删极其频繁（切歌、
            # QQ 消息、杀软弹窗、代理状态变化都会瞬时增删一个按钮），只要扫描
            # 到删除这段时间里数量变过，枚举出来的索引就整体错位，TB_DELETEBUTTON
            # 会把相邻的、别人家的图标砍掉。数量对不上就整轮放弃。
            now_total = int(u32.SendMessageW(tb, _TB_BUTTONCOUNT, 0, 0))
            if now_total != total:
                report.notes.append(
                    "%s工具栏扫描期间按钮数由 %d 变为 %d，本轮放弃删除（避免删错图标）"
                    % (area, total, now_total))
                continue
        removed = 0
        for idx, exe in sorted(victims, reverse=True):
            if dry_run:
                continue
            if u32.SendMessageW(tb, _TB_DELETEBUTTON, idx, 0):
                report.silent_deleted.append((area, exe))
                removed += 1
                # 每删一条核对总数是否如预期递减：explorer 若自行重排了按钮，
                # 后面的索引就不可信了，必须立刻停手，绝不硬删。
                expect = total - removed
                if int(u32.SendMessageW(tb, _TB_BUTTONCOUNT, 0, 0)) != expect:
                    report.notes.append(
                        "%s工具栏删除后按钮数异常（期望 %d），停止后续删除" % (area, expect))
                    break
            else:
                report.errors.append("删除%s托盘按钮 #%d 失败: %s" % (area, idx, exe))
        if removed:
            # 硬护栏 3：删完立刻重排并强制重绘。只删按钮不通知工具栏重排，
            # 会留下「按钮数组变了、图像列表槽位没回收」的错位状态，explorer
            # 下一次自行刷新时按错位的 iBitmap 取图，残余图标就画成透明方块。
            u32.SendMessageW(tb, _TB_AUTOSIZE, 0, 0)
            u32.InvalidateRect(tb, None, True)
            u32.UpdateWindow(tb)
            time.sleep(0.15)                      # 让 explorer 把布局稳住，再处理下一个工具栏

    if dup_stale:
        report.notes.append(
            "程序重启后留下的失效按钮 %d 个：该程序另有健康图标在用，"
            "这些失效按钮按僵尸处理" % dup_stale)

    if report.silent_scanned <= 0:
        report.silent_error = "托盘工具栏按钮数为 0（托盘结构未就绪）"
        return False
    if report.silent_scanned - report.silent_unresolved <= 0:
        report.silent_error = "按钮归属全部解析失败（结构不匹配），静默层放弃"
        return False
    return True


# --------------------------------------------------------------------- Explorer 控制

def _explorer_running() -> bool:
    try:
        proc = subprocess.run(
            ["tasklist", "/fi", "imagename eq %s" % _EXE_NAME, "/nh"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, creationflags=_NO_WINDOW)
        return _EXE_NAME in (proc.stdout or "").lower()
    except Exception:
        return True      # 判断不了就保守认为在运行


def kill_explorer() -> bool:
    """强制结束 explorer；返回是否确认已结束。普通用户权限即可。"""
    try:
        subprocess.run(["taskkill", "/f", "/im", _EXE_NAME],
                       capture_output=True, timeout=20, creationflags=_NO_WINDOW)
    except Exception:
        return False
    for _ in range(30):                     # 最多等 3 秒
        if not _explorer_running():
            return True
        time.sleep(0.1)
    return not _explorer_running()


def start_explorer() -> bool:
    """拉起 explorer。失败是致命情况，必须让调用方知道。"""
    for _ in range(3):
        try:
            subprocess.Popen([_EXE_NAME], close_fds=True,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0x8))
        except OSError:
            time.sleep(0.5)
            continue
        time.sleep(0.8)
        if _explorer_running():
            return True
    return _explorer_running()


@contextmanager
def _explorer_stopped(report: CleanReport, enabled: bool) -> Iterator[None]:
    """结束 explorer 执行改动，无论成败都在 finally 里把它拉起来。"""
    if not enabled:
        yield
        return
    killed = kill_explorer()
    if not killed:
        report.errors.append("结束 explorer 失败，注册表改动可能被缓存回写；"
                             "建议手动重启资源管理器后再试")
    try:
        yield
    finally:
        # 只有真的把 explorer 结束掉才需要拉起；kill 失败时它仍在运行，
        # 再 Popen 一个 explorer.exe 只会多弹一个窗口，不会修复任何东西。
        if killed:
            report.explorer_restarted = start_explorer()
            if not report.explorer_restarted:
                report.errors.append("explorer 未能自动启动，请手动运行 explorer.exe"
                                     "（Ctrl+Shift+Esc -> 文件 -> 运行新任务）")


# --------------------------------------------------------------------- 主流程

def _backup_reg_export(dest_dir: str) -> Tuple[Optional[str], Optional[str]]:
    """reg export 整个 NotifyIconSettings 父键（含 IconSnapshot 等二进制值）。"""
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except OSError as exc:
        return None, "创建备份目录失败: %s" % exc
    path = os.path.join(dest_dir, "NotifyIconSettings_%s.reg" % _stamp())
    try:
        proc = subprocess.run(
            ["reg", "export", "HKEY_CURRENT_USER\\" + NOTIFY_ICON_SETTINGS, path, "/y"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, creationflags=_NO_WINDOW)
    except Exception as exc:
        return None, "reg export 执行失败: %s" % exc
    if proc.returncode != 0 or not os.path.exists(path):
        return None, (proc.stderr or proc.stdout or "").strip() or "reg export 返回 %d" % proc.returncode
    return path, None


def clean_tray_zombies(exe_paths: Optional[Sequence[str]] = None, *,
                       allow_name_match: bool = False,
                       allow_win10_fallback: bool = False,
                       restart_explorer: bool = False,
                       force_restart: bool = False,
                       dry_run: bool = False,
                       backup_dir: Optional[str] = None,
                       silent: bool = True,
                       protect_running: bool = PROTECT_RUNNING_DEFAULT) -> CleanReport:
    """清理托盘僵尸图标。

    清理范围：MANAGED_PROC_NAMES 两个受管程序（BetterGI / TeyvatGuide）
    已退出后残留的托盘按钮、以及这两个程序重启后留下的失效按钮，
    外加调用方显式传入的 exe。
    其它程序、系统图标区、整机托盘布局一律不动。

    参数
    ----
    exe_paths: 附加比对的 exe 路径，通常不需要传。
    allow_name_match: 允许仅文件名相同即匹配，默认关闭（同名 exe 可能误删）。
    allow_win10_fallback: 已废弃；全局兜底（删 TrayNotify 缓存）永久停用。
    restart_explorer: 是否在清理后重启 explorer，默认 False。开启时也不是每次都重启：
        只有本次真的删到了东西、且距上次重启超过 RESTART_MIN_INTERVAL 才重启一次。
    force_restart: 手动刷新语义，跳过上面两道判断（没东西可删也刷新、也不看间隔），
        供用户主动执行「立即刷新托盘」时使用；自动收尾流程不要开。
    dry_run: 预演，只扫描不修改。
    backup_dir: 备份目录，默认 %LOCALAPPDATA%\\AutoPilotKit\\TrayIconBackup。
    silent: 是否先走静默层（跨进程删按钮，不重启 explorer），默认 True。
    protect_running: 存活保护，默认 True。只清理「程序已经退出」留下的图标；
        目标程序当前还活着就一律保留它的图标与注册表记录。关掉它等于回到
        「只比路径不看存活」的旧行为，只在明确要清同名旧实例残留时才用。
    """
    rep = CleanReport(dry_run=dry_run)

    raw_exes = collect_target_exes(exe_paths)
    targets = {_norm_path(p) for p in raw_exes} - {""}
    names = {os.path.basename(t) for t in targets}
    rep.notes.append("清理范围（受管程序名）: %s"
                     % ", ".join(sorted(MANAGED_PROC_NAMES)))
    if targets:
        rep.notes.append("附加目标 exe: %s" % ", ".join(sorted(targets)))

    rep.is_win11 = is_windows_11()

    # --- 第一层：Win11 精准层
    try:
        entries = list_notify_entries()
    except RuntimeError as exc:
        rep.errors.append(str(exc))
        entries = None
    if entries is None:
        rep.key_exists = False
        entries = []
        rep.notes.append("NotifyIconSettings 键不存在（Win10 或从未产生过托盘记录）")
    else:
        rep.key_exists = True
    rep.scanned = len(entries)

    # 存活名单整轮只取一次：注册表层以前完全不看进程状态，只要路径像目标就删，
    # 于是 BetterGI / TeyvatGuide 正在运行时它们的托盘记录照样被清掉。
    # 现在先取一份存活进程名，命中目标但进程还在跑的一律保留。
    live = live_process_names() if protect_running else set()
    live_ok = bool(live)
    if protect_running and not live_ok:
        rep.notes.append("进程列表枚举失败：注册表层本轮放弃删除"
                         "（判不了存活就不动手，宁可留僵尸）")

    for entry in entries:
        if entry.reason:
            rep.skipped.append((entry.subkey, entry.reason))
            continue
        why = _match_reason(entry, targets, names, allow_name_match,
                            live, protect_running)
        if why == "path":
            if protect_running and not live_ok:
                rep.skipped.append(
                    (entry.subkey, "live-list-failed: %s" % entry.raw_path))
            else:
                rep.matched.append((entry.subkey, entry.raw_path))
        elif why == "running":
            rep.skipped.append((entry.subkey, "running-keep: %s" % entry.raw_path))
        else:
            rep.skipped.append((entry.subkey, "path-mismatch: %s" % entry.raw_path))
    if any(why.startswith("running-keep") for _sub, why in rep.skipped):
        rep.notes.append("有目标程序当前仍在运行：它的托盘记录已保留，不做任何删除")

    # --- 静默层：能解析出托盘按钮归属就走这条，删完即返回，不碰注册表、不重启 explorer
    silent_ok = False
    if silent:
        try:
            silent_ok = _silent_layer(rep, targets, names, allow_name_match,
                                      dry_run, protect_running=protect_running)
        except Exception as exc:              # 静默层任何异常都不许影响后面的分流
            rep.silent_error = "静默层异常: %s" % exc
            silent_ok = False
    if silent_ok:
        if dry_run:
            rep.notes.append("预演模式：静默层已探测，未删除任何按钮")
            return rep
        rep.notes.append("静默层完成：未结束 explorer、未改 TrayNotify 缓存，托盘布局保持不变")
        # 手动刷新语义（force_restart）下不能在这里返回：用户要的就是「重启一次
        # 重建托盘」，静默层删完按钮直接 return 会让刷新请求被静默吞掉，
        # 已经被删坏的透明图标也就一直没人修。放行到下面的重启分支。
        if not (restart_explorer and force_restart):
            return rep

    # --- 第二层全局兜底永久停用
    # 旧实现：Win10 上一律 need_fallback=True，于是每次收尾都会删掉 TrayNotify 下的
    # IconStreams / PastIconsStream —— 那是整机托盘图标的显示/隐藏与排序缓存，
    # 删一次等于把所有无关程序的托盘布局重置成默认，属于「清一个僵尸、波及一片」。
    # 现在任何系统都不再执行，静默层处理不了就如实报告原因后退出。
    need_fallback = False
    rep.notes.append("未执行全局兜底：不清 TrayNotify 缓存、不结束 explorer，"
                     "整机托盘布局保持原样")
    rep.fallback_used = need_fallback

    if dry_run:
        rep.notes.append("预演模式：未修改注册表、未重启 explorer")
        return rep

    if not rep.matched and not need_fallback:
        # 没有可清理项：默认什么都不做，更不重启桌面。
        # 只有手动刷新（force_restart）才做一次纯重启，用于修复透明的托盘图标。
        if restart_explorer and force_restart:
            rep.notes.append("无可清理项：按要求仅重启资源管理器刷新托盘")
            with _explorer_stopped(rep, True):
                pass
        else:
            rep.notes.append("无可清理项：未重启 explorer")
        return rep

    # --- 备份
    bdir = backup_dir or default_backup_dir()
    if rep.matched:
        rep.backup_reg, err = _backup_reg_export(bdir)
        if err:
            rep.errors.append("注册表备份失败（继续执行）: %s" % err)
    if need_fallback:
        rep.traynotify_backup = _backup_traynotify(bdir)
        if not rep.traynotify_backup:
            rep.notes.append("TrayNotify 无既有缓存可备份（值本就不存在）")

    # --- 是否重启 explorer：这里已经确定要删东西了，才考虑重启；
    #     再叠一道时间闸门，避免一天多轮收尾把桌面反复拆掉重建。
    do_restart = False
    if restart_explorer:
        if force_restart:
            do_restart = True
            rep.notes.append("手动刷新：立即重启资源管理器")
        else:
            _ok, _why = _restart_gate()
            if _ok:
                do_restart = True
            else:
                rep.notes.append(_why)
    if not do_restart:
        rep.notes.append("未重启 explorer：托盘布局保持原样")

    # --- 备份 -> 结束 explorer -> 改动 -> 启动 explorer
    with _explorer_stopped(rep, do_restart):
        for sub, exe in rep.matched:
            try:
                _delete_notify_subkey(sub)
            except OSError as exc:
                rep.errors.append("删除子项 %s 失败: %s" % (sub, exc))
                continue
            # 不重启 explorer 的前提下，必须回读确认子项真的没了：
            # 否则 explorer 把状态写回去，报告说清干净了、实际还躺着一条。
            if _notify_subkey_exists(sub):
                time.sleep(0.2)
                try:
                    _delete_notify_subkey(sub)
                except OSError:
                    pass
            if _notify_subkey_exists(sub):
                rep.notes.append(
                    "子项 %s（%s）删除后被系统重新写入：该图标记录由 explorer "
                    "实时持有，下次进入桌面后不再出现" % (sub, exe))
            else:
                rep.deleted.append((sub, exe))

        if need_fallback:
            for sub in (TRAYNOTIFY_NEW, TRAYNOTIFY_OLD):
                for name in TRAYNOTIFY_VALUES:
                    if _delete_value(sub, name):
                        rep.traynotify_removed.append("%s\\%s" % (sub, name))

    return rep


# --------------------------------------------------------------------- CLI

def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        description="清理 Windows 10/11 系统托盘僵尸图标（仅作用于当前用户）")
    parser.add_argument("--dry-run", action="store_true", help="预演，只列出将删除的条目")
    parser.add_argument("--no-restart", action="store_true",
                        help="已无作用：本模块默认就不结束也不重启 explorer")
    parser.add_argument("--restart-explorer", action="store_true",
                        help="清完后重启资源管理器刷新托盘（默认关闭；"
                             "只有真删到东西且 30 分钟内没重启过才执行一次）")
    parser.add_argument("--force-restart", action="store_true",
                        help="手动刷新：跳过『有无删项』和『30 分钟间隔』两道判断，"
                             "立即重启一次资源管理器（供用户主动刷新托盘时用）")
    parser.add_argument("--no-silent", action="store_true",
                        help="禁用静默层（跨进程删按钮），直接走注册表路径")
    parser.add_argument("--fallback-win10", action="store_true",
                        help="已停用：全局兜底不再执行（保留仅为兼容旧调用）")
    parser.add_argument("--name-match", action="store_true",
                        help="允许仅文件名相同的宽松匹配（有误删风险）")
    parser.add_argument("--exe", action="append", default=[], metavar="PATH",
                        help="指定要比对的 exe，可重复；默认当前程序")
    parser.add_argument("--backup-dir", metavar="DIR", help="备份目录")
    parser.add_argument("--restore-traynotify", metavar="JSON",
                        help="从备份 JSON 写回 TrayNotify 缓存（回滚）")
    parser.add_argument("--force-running", action="store_true",
                        help="关闭存活保护（只比路径、不看进程是否在跑；"
                             "会清掉正在运行程序的图标，仅在明确要清同名旧实例残留时用）")
    args = parser.parse_args(argv)

    if args.restore_traynotify:
        ok, msg = restore_traynotify(args.restore_traynotify)
        print(msg)
        return 0 if ok else 1

    rep = clean_tray_zombies(
        args.exe or None,
        allow_name_match=args.name_match,
        allow_win10_fallback=args.fallback_win10,
        restart_explorer=bool(args.restart_explorer),   # 默认 False，需显式开启
        force_restart=bool(args.force_restart),
        dry_run=args.dry_run,
        backup_dir=args.backup_dir,
        silent=not args.no_silent,
        protect_running=not args.force_running,
    )
    print(rep.summary())
    if rep.errors:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
