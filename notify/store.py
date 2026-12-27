# -*- coding: utf-8 -*-
"""通知配置读写：profile / 渠道 / 事件订阅 / 账号绑定。

配置文件：``<数据目录>/notify_config.json``，与 note_config / call_config 等并列，
不动主程序 config.json，避免主程序和通知模块互相覆盖。

凭据安全：
  * 落盘前对渠道 secret 字段用 **Windows DPAPI**（当前用户主密钥）加密，
    存成 ``dpapi:<hex>``；读取时自动解密，上层拿到的始终是明文；
  * 换机器 / 换 Windows 账户后密文解不开 → 该字段当作空，让用户重填，
    而不是把乱码发出去。
"""

from __future__ import annotations

import base64
import copy
import ctypes
import json
import os
import threading
import time
from ctypes import wintypes as wt

_LOCK = threading.RLock()
_CACHE = {"mtime": 0.0, "cfg": None}

# 账号没绑 Profile 时的兜底策略：
#   "skip"    不发（默认）——消息只会落到它自己账号绑定的配置上，别人的账号
#             消息既不会发给别人，也不会掉进默认配置里凑一份
#   "default" 退回 default_profile（旧版行为，保留可切）
UNBOUND_POLICY_SKIP = "skip"
UNBOUND_POLICY_DEFAULT = "default"
UNBOUND_POLICIES = (UNBOUND_POLICY_SKIP, UNBOUND_POLICY_DEFAULT)

# 默认配置。新增字段一律给默认值，老配置文件缺键也能正常跑。
DEFAULT_CFG = {
    "version": 1,
    "enabled": True,
    # 静音时段：urgent 不受影响
    "quiet": {"enabled": False, "start": "23:00", "end": "07:00"},
    # 同 Profile × 同事件 × 同账号 的去重窗口（秒）
    "dedup_window": 60,
    # 合并发送：一轮动作攒成一条汇总，减少发送次数（加急与测试消息不攒）
    "digest_enabled": True,
    "digest_window": 90,
    # 注意：广播开关在 profile 内（p["broadcast"]），不是全局开关——只对开了的那个配置生效
    # 没有账号归属的消息（签到开始/结束汇总、程序自身告警）走哪个 Profile
    "default_profile": "default",
    # 账号没绑 Profile 时："skip" 不发（默认）/ "default" 退回 default_profile
    "unbound_policy": UNBOUND_POLICY_SKIP,
    "profiles": {},
    # {任务名(事件域): profile_id}  任务绑定优先于账号绑定
    "tasks": {},
    # {账号键(ltuid): profile_id}
    "accounts": {},
    # 「BetterGI 异常只发我自己」保守开关：日志归属靠启发式，默认不发给别人
    "bg_fail_self_only": True,
    # 发送日志（最近 200 条，页面下方展示）
    "log": [],
}


# ---------------------------------------------------------------- DPAPI
class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _blob_bytes(blob):
    return ctypes.string_at(blob.pbData, blob.cbData)


_CRYPT32 = None


def _crypt32():
    global _CRYPT32
    if _CRYPT32 is None:
        dll = ctypes.WinDLL("crypt32.dll", use_last_error=True)
        dll.CryptProtectData.argtypes = [ctypes.POINTER(_DataBlob), wt.LPCWSTR,
                                         ctypes.POINTER(_DataBlob), ctypes.c_void_p,
                                         ctypes.c_void_p, wt.DWORD,
                                         ctypes.POINTER(_DataBlob)]
        dll.CryptProtectData.restype = wt.BOOL
        dll.CryptUnprotectData.argtypes = [ctypes.POINTER(_DataBlob),
                                           ctypes.POINTER(wt.LPWSTR),
                                           ctypes.POINTER(_DataBlob), ctypes.c_void_p,
                                           ctypes.c_void_p, wt.DWORD,
                                           ctypes.POINTER(_DataBlob)]
        dll.CryptUnprotectData.restype = wt.BOOL
        # LocalFree 在 kernel32，不在 crypt32
        _kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        _kernel.LocalFree.argtypes = [ctypes.c_void_p]
        _kernel.LocalFree.restype = ctypes.c_void_p
        dll.LocalFree = _kernel.LocalFree
        _CRYPT32 = dll
    return _CRYPT32


def dpapi_encrypt(text):
    """明文 → "dpapi:<hex>"；加密不可用时退回明文，绝不丢配置。"""
    s = str(text or "")
    if not s:
        return ""
    try:
        dll = _crypt32()
        src, _keep = _blob(s.encode("utf-8"))
        out = _DataBlob()
        ok = dll.CryptProtectData(ctypes.byref(src), "AutoPilotKit-Notify", None,
                                  None, None, 0, ctypes.byref(out))
        if not ok:
            return s
        try:
            return "dpapi:" + _blob_bytes(out).hex()
        finally:
            dll.LocalFree(out.pbData)
    except Exception:
        return s


def dpapi_decrypt(val):
    """“dpapi:<hex>” → 明文；解不开返回空串（视为需要重填）。"""
    s = str(val or "")
    if not s.startswith("dpapi:"):
        return s
    try:
        raw = bytes.fromhex(s[6:])
    except ValueError:
        return ""
    try:
        dll = _crypt32()
        src, _keep = _blob(raw)
        out = _DataBlob()
        ok = dll.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0,
                                    ctypes.byref(out))
        if not ok:
            return ""
        try:
            return _blob_bytes(out).decode("utf-8", "replace")
        finally:
            dll.LocalFree(out.pbData)
    except Exception:
        return ""


# ---------------------------------------------------------------- 路径
def config_path():
    """配置文件路径：跟着项目管理的数据目录走（打包后是 exe 同级 data/）。"""
    try:
        import gmt_backend as _gbs
        base = getattr(_gbs, "_DATA_DIR", "") or ""
    except Exception:
        base = ""
    if not base:
        base = os.path.join(os.environ.get("APPDATA", ""), "AutoPilotKit")
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        pass
    return os.path.join(base, "notify_config.json")


# ---------------------------------------------------------------- 默认 Profile
def default_profile():
    """内置「默认」Profile：无渠道、广播关、订阅全部推荐事件。"""
    from . import events as _events
    return {
        "id": "default",
        "name": "默认配置",
        "enabled": True,
        # 广播：开 = 这条配置额外接收所有消息（不看账号/任务绑定）；关 = 只收绑给自己的
        "broadcast": False,
        "channels": [],
        "events": _events.default_subscription(),
    }


def _fill_defaults(cfg):
    """补齐缺键（只补顶层与 profile 内层，不覆盖用户已填的值）。"""
    out = copy.deepcopy(DEFAULT_CFG)
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            if k == "profiles":
                continue
            if k == "broadcast":
                # 旧版的全局广播键：现在广播跟着每条配置自己走，读到就直接丢弃
                continue
            out[k] = v
    profiles = {}
    raw_profiles = cfg.get("profiles") if isinstance(cfg, dict) else None
    if isinstance(raw_profiles, dict) and raw_profiles:
        for pid, p in raw_profiles.items():
            profiles[str(pid)] = _fill_profile(str(pid), p)
    if "default" not in profiles:
        profiles["default"] = default_profile()
    out["profiles"] = profiles
    if not isinstance(out.get("accounts"), dict):
        out["accounts"] = {}
    if not isinstance(out.get("tasks"), dict):
        out["tasks"] = {}
    if not str(out.get("default_profile") or "").strip():
        out["default_profile"] = "default"
    if out["default_profile"] not in profiles:
        out["default_profile"] = "default"
    if str(out.get("unbound_policy") or "").strip().lower() not in UNBOUND_POLICIES:
        out["unbound_policy"] = UNBOUND_POLICY_SKIP
    return out


def _fill_profile(pid, p):
    from . import events as _events
    base = default_profile()
    base["id"] = pid
    if isinstance(p, dict):
        base["name"] = str(p.get("name") or pid)
        base["enabled"] = bool(p.get("enabled", True))
        base["broadcast"] = bool(p.get("broadcast", False))
        chs = p.get("channels")
        if isinstance(chs, list):
            base["channels"] = [_fill_channel(c) for c in chs if isinstance(c, dict)]
        evs = p.get("events")
        if isinstance(evs, dict):
            merged = _events.default_subscription()
            for k, v in evs.items():
                if k in merged:
                    merged[k] = bool(v)
            base["events"] = merged
    return base


def _fill_channel(c):
    from .base import get_channel
    kind = str(c.get("kind") or "")
    ch = get_channel(kind)
    cfg = c.get("cfg") if isinstance(c.get("cfg"), dict) else {}
    out = {"kind": kind, "enabled": bool(c.get("enabled", True)), "cfg": {}}
    if ch is not None:
        for f in ch.FIELDS:
            val = cfg.get(f.key, f.default)
            if f.secret:
                val = dpapi_decrypt(val)
            out["cfg"][f.key] = "" if val is None else str(val)
    else:
        out["cfg"] = {str(k): str(v) for k, v in cfg.items()}
    return out


# ---------------------------------------------------------------- 读写
def load(force=False):
    """读配置（带 mtime 缓存，文件改动后自动重载）。"""
    path = config_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = 0.0
    with _LOCK:
        if not force and _CACHE["cfg"] is not None and mtime == _CACHE["mtime"]:
            return _CACHE["cfg"]
        raw = {}
        if mtime:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except Exception:
                raw = {}
        cfg = _fill_defaults(raw if isinstance(raw, dict) else {})
        _CACHE["cfg"] = cfg
        _CACHE["mtime"] = mtime
        return cfg


def _read_disk(path):
    """直接读磁盘上的配置（不经过缓存），用于写盘前合并。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _merge_into(data, disk, sections):
    """把磁盘上更新的内容并回来，避免旧快照覆盖掉别人刚存的改动。

    sections 支持的项：
      profiles / accounts / tasks：磁盘有、内存没有的键补进来（内存已有的一律不动）
      log：两边按 (ts, text, ok) 去重合并，只留最近 200 条
    """
    if not isinstance(disk, dict) or not sections:
        return data
    for key in ("profiles", "accounts", "tasks"):
        if key not in sections:
            continue
        d = disk.get(key)
        if not isinstance(d, dict):
            continue
        cur = data.get(key)
        if not isinstance(cur, dict):
            cur = {}
        for k, v in d.items():
            if k not in cur:
                cur[k] = copy.deepcopy(v)
        data[key] = cur
    if "log" in sections:
        data["log"] = _merge_log(disk.get("log") or [], data.get("log") or [])
    return data


def _merge_log(disk_log, mem_log):
    """两份发送日志按 (ts, text, ok) 去重合并，只留最近 200 条。"""
    merged, seen = [], set()
    for item in list(disk_log or []) + list(mem_log or []):
        if not isinstance(item, dict):
            continue
        try:
            ts = round(float(item.get("ts") or 0), 3)
        except Exception:
            ts = 0.0
        sig = (ts, str(item.get("text") or ""), bool(item.get("ok")))
        if sig in seen:
            continue
        seen.add(sig)
        merged.append(item)
    merged.sort(key=lambda x: float(x.get("ts") or 0) if isinstance(x, dict) else 0)
    return merged[-200:]


def save_log_only(cfg):
    """只把内存里的发送日志并回磁盘，其它段一律以磁盘为准。

    dispatcher 手里的可能是较早的配置快照（用户刚在界面改了渠道开关 / 账号绑定），
    整份回写会把用户的改动冲掉——发消息本身不该改配置，所以这条路径只合并 log。
    """
    path = config_path()
    with _LOCK:
        disk = _read_disk(path)
        data = _fill_defaults(disk if isinstance(disk, dict) else {})
        data["log"] = _merge_log((disk or {}).get("log") or [],
                                 (cfg or {}).get("log") or [])
    return save(data)


def save(cfg, merge=None):
    """原子写盘。secret 字段加密后落盘，返回写盘后的配置（失败返回 False）。

    merge：写盘前先跟磁盘现有内容合并的段，见 _merge_into。发消息线程写日志时
    要带上 ("profiles", "accounts", "tasks", "log")，否则它手里的旧快照会把用户
    刚在界面上存的新配置冲掉；界面保存时带 ("log",)，免得把发送记录覆盖回旧的。
    """
    path = config_path()
    with _LOCK:
        data = copy.deepcopy(cfg if isinstance(cfg, dict) else {})
        if merge:
            data = _merge_into(data, _read_disk(path), tuple(merge))
        profiles = data.get("profiles") if isinstance(data.get("profiles"), dict) else {}
        for p in profiles.values():
            if not isinstance(p, dict):
                continue
            chs = p.get("channels")
            if not isinstance(chs, list):
                continue
            for c in chs:
                if not isinstance(c, dict):
                    continue
                from .base import get_channel
                ch = get_channel(str(c.get("kind") or ""))
                cfgin = c.get("cfg") if isinstance(c.get("cfg"), dict) else {}
                if ch is None:
                    continue
                for f in ch.FIELDS:
                    if not f.secret:
                        continue
                    v = str(cfgin.get(f.key, "") or "")
                    # 已是密文则原样保留，避免二次加密把旧值毁掉
                    cfgin[f.key] = v if v.startswith("dpapi:") else dpapi_encrypt(v)
                c["cfg"] = cfgin
        # 发送日志只留最近 200 条
        log = data.get("log")
        if isinstance(log, list) and len(log) > 200:
            data["log"] = log[-200:]
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            return False
        try:
            _CACHE["mtime"] = os.path.getmtime(path)
        except OSError:
            _CACHE["mtime"] = time.time()
        _CACHE["cfg"] = _fill_defaults(data)
        return _CACHE["cfg"]


# ---------------------------------------------------------------- 查询
def get_unbound_policy(cfg=None, override=""):
    """当前「账号未绑定」策略：skip（默认，不发）/ default（退回默认配置）。"""
    cfg = cfg if isinstance(cfg, dict) else load()
    val = str(override or cfg.get("unbound_policy") or UNBOUND_POLICY_SKIP)
    val = val.strip().lower()
    return val if val in UNBOUND_POLICIES else UNBOUND_POLICY_SKIP


def _default_pair(cfg):
    """没有账号归属时的出口：default_profile。"""
    profiles = cfg.get("profiles") or {}
    pid = str(cfg.get("default_profile") or "default")
    if pid not in profiles:
        pid = "default"
    return pid, profiles.get(pid) or default_profile()


def _unbound_pair(cfg, override=""):
    """账号没绑 Profile（或绑的配置已被删）：按策略要么不发，要么退回默认配置。"""
    if get_unbound_policy(cfg, override) == UNBOUND_POLICY_DEFAULT:
        return _default_pair(cfg)
    # ("", None) = 这条消息不该发
    return "", None


def _lookup(mapping, key):
    """在 {键: profile_id} 里查，键不分大小写（兼容账号名 / ltuid 混用）。"""
    if not isinstance(mapping, dict) or not key:
        return ""
    pid = str(mapping.get(key) or "").strip()
    if pid:
        return pid
    low = key.lower()
    for k, v in mapping.items():
        if str(k).strip().lower() == low:
            return str(v or "").strip()
    return ""


def profile_for_account(account, cfg=None, unbound_policy=""):
    """账号 → Profile。

    账号键没绑配置时不发（返回 ("", None)），没账号的消息才走 default_profile。
    """
    cfg = cfg if isinstance(cfg, dict) else load()
    profiles = cfg.get("profiles") or {}
    key = str(account or "").strip()
    if not key:
        return _default_pair(cfg)
    pid = _lookup(cfg.get("accounts") or {}, key)
    if pid and pid in profiles:
        return pid, profiles[pid]
    return _unbound_pair(cfg, unbound_policy)


def task_of_event(event_key):
    """事件 → 所属任务（即事件域：签到 / 任务 / 桌面分身 / 程序 / 通用）。"""
    from . import events as _events
    d = _events.get_event(str(event_key or ""))
    return d.group if d is not None else ""


def profile_for_task(task, account="", cfg=None, unbound_policy=""):
    """账号 → Profile 优先，再看历史任务映射，都没有再兜底。

    通知收敛到「账号 = 消息源头」：跑的是哪个账号，就只发给该账号绑定的配置。
    账号没绑配置时**不再**退到任务映射、也不退到默认配置（除非策略切成 default），
    否则别人的账号消息会借任务绑定流进某个共用配置里。
    没有账号的消息（签到开始/结束汇总、程序告警）仍先查任务映射，再走 default。
    返回 ("", None) 表示这条消息不该发。
    """
    cfg = cfg if isinstance(cfg, dict) else load()
    profiles = cfg.get("profiles") or {}
    key = str(account or "").strip()
    if key:
        pid = _lookup(cfg.get("accounts") or {}, key)
        if pid and pid in profiles:
            return pid, profiles[pid]
        return _unbound_pair(cfg, unbound_policy)
    name = str(task or "").strip()
    if name:
        pid = _lookup(cfg.get("tasks") or {}, name)
        if pid and pid in profiles:
            return pid, profiles[pid]
    return _default_pair(cfg)


def profile_for_message(msg, cfg=None, unbound_policy=""):
    """一条消息该走哪套配置：显式指定 > 账号绑定 > 历史任务映射 > 默认。

    账号取消息的 account（绑定键，一般是 ltuid，也兼容账号名）；没有账号归属
    时再看 extra["task"]（形如 "auto:<一条龙任务名>"），仍没有才退回事件域。
    返回 ("", None) 表示这条消息不该发（账号没绑配置）。
    """
    cfg = cfg if isinstance(cfg, dict) else load()
    profiles = cfg.get("profiles") or {}
    extra = getattr(msg, "extra", None) or {}
    forced = str(extra.get("force_profile") or "").strip()
    if forced and forced in profiles:
        return forced, profiles[forced]
    task = str(extra.get("task") or "").strip() \
        or task_of_event(getattr(msg, "event", ""))
    return profile_for_task(task, getattr(msg, "account", ""), cfg, unbound_policy)


def in_quiet_span(cfg=None, now=None):
    """当前是否处于静音时段（跨零点正确处理）。"""
    cfg = cfg if isinstance(cfg, dict) else load()
    q = cfg.get("quiet") or {}
    if not q.get("enabled"):
        return False
    start = str(q.get("start") or "23:00")
    end = str(q.get("end") or "07:00")

    def _m(t):
        try:
            h, m = str(t).split(":")[:2]
            return int(h) * 60 + int(m)
        except (ValueError, TypeError):
            return -1
    s, e = _m(start), _m(end)
    if s < 0 or e < 0 or s == e:
        return False
    lt = time.localtime(now if now is not None else time.time())
    cur = lt.tm_hour * 60 + lt.tm_min
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e


def append_log(cfg, line, ok=True, extra=None):
    """往配置里追加一条发送日志（由 dispatcher 调用后统一 save）。"""
    entry = {"ts": time.time(), "text": str(line or "")[:300], "ok": bool(ok)}
    if isinstance(extra, dict):
        entry.update({k: extra[k] for k in ("channel", "detail") if k in extra})
    log = cfg.get("log")
    if not isinstance(log, list):
        log = []
    log.append(entry)
    cfg["log"] = log[-200:]
    return cfg
