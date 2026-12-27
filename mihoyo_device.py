# -*- coding: utf-8 -*-
"""本机设备身份（单一真源）。

问题背景
--------
旧实现里，登录链路的每个入口（App 扫码 / App 密码 / App 短信验证码 / Web 密码 /
Web 短信验证码 / HoYoLAB）都在调用前执行一次 ``str(uuid.uuid4()).upper()`` 生成
**全新的 device_id**，并用空 fp_file 调 getFp 生成**全新的 device_fp**；
签到链路 ``mihoyo_checkin.ensure_device`` 在账号里没有 device_id 时也是随机生成且
只存在内存里、不落盘。结果就是：同一台电脑每次登录在服务端看来都是"一台新设备"，
本机登录过的账号会被反复要求新设备验证。

本模块的做法
------------
整台电脑只有一份设备身份，持久化到 ``<data_dir>/device.json``：

    device_id / device_fp / seed_id / seed_time
    device_name / device_model / device_os / lifecycle_id

所有登录通道与所有业务接口（luna 原神签到、bbs 米游币签到、米游币任务、便签）
统一从这里取，缺什么补什么，**永不重新随机**。

首次初始化时优先从既有账号数据迁移（accounts/*.json 里的 device_id、
accounts/.fp_*.json 里的 seed/fp），保证老账号升级后仍是同一台设备。
"""
import json
import os
import random
import threading
import time
import uuid

_APP_DIR_NAME = "AutoPilotKit"
_LEGACY_APP_DIR_NAMES = ("GenshinMultiAccountTool",)
DEVICE_FILE_NAME = "device.json"
DEVICE_FP_FILE_NAME = ".device_fp.json"

# ---------------- 设备身份（完全对齐 TeyvatGuide getInitDeviceInfo）----------------
# TG 的做法：首次启动随机生成一套假设备并永久固化，之后只补一次真指纹。
#   device_id     = uuid v4
#   device_name   = 12 位随机「大写字母+数字」
#   product       = 6 位随机「大写字母+数字」
#   seed_id       = 16 位随机 hex
#   seed_time     = 毫秒时间戳
#   device_fp     = "0000000000000"（占位，启动后由 checkDeviceFp 补真指纹）
# 关键点：device_name / product 只在这里生成一次，getFp 的 ext_fields、请求头
# 全部从这里取，任何一项在运行期变化都会被服务端判成换设备。
UPPER_NUMBER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
HEX_LOWER = "0123456789abcdef"
FP_PLACEHOLDER = "0000000000000"

# 旧版固定值：仅用于识别并迁移历史 device.json，不再作为默认设备名使用
LEGACY_DEVICE_NAME = "Xiaomi MI 8 SE"
LEGACY_DEVICE_MODEL = "MI 8 SE"
DEFAULT_DEVICE_NAME = LEGACY_DEVICE_NAME
DEFAULT_DEVICE_MODEL = LEGACY_DEVICE_MODEL
DEFAULT_DEVICE_OS = "Windows 10 64-bit"


def _random_string(length: int, charset: str) -> str:
    """按 TG getRandomString 的字符集生成随机串。"""
    return "".join(random.choice(charset) for _ in range(length))


_LOCK = threading.RLock()
_CACHE = {}


# ---------------- 目录 ----------------
def data_dir() -> str:
    """与账号存储同一套目录（%APPDATA%\\AutoPilotKit）。"""
    try:
        from mihoyo_notes import _appdata_dir
        d = _appdata_dir()
        if d:
            return d
    except Exception:                            # noqa: BLE001
        pass
    base = os.environ.get("APPDATA", "")
    if not base:
        return ""
    new_dir = os.path.join(base, _APP_DIR_NAME)
    if os.path.isdir(new_dir):
        return new_dir
    for old in _LEGACY_APP_DIR_NAMES:
        old_dir = os.path.join(base, old)
        if os.path.isdir(old_dir):
            return old_dir
    return new_dir


def device_file() -> str:
    root = data_dir()
    return os.path.join(root, DEVICE_FILE_NAME) if root else ""


def fp_file() -> str:
    """本机设备指纹缓存文件（getFp 的 seed/fp 状态）。"""
    root = data_dir()
    return os.path.join(root, DEVICE_FP_FILE_NAME) if root else ""


# ---------------- 读写 ----------------
def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:                            # noqa: BLE001
        return {}


def _write_json(path: str, obj: dict) -> None:
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:                            # noqa: BLE001
        pass


def _read_account_json(path: str) -> dict:
    """读账号文件：优先走 mihoyo_notes 的 DPAPI 解密，失败再退回明文 JSON。"""
    try:
        from mihoyo_notes import load_account_json
        obj = load_account_json(path)
        if isinstance(obj, dict):
            return obj
    except Exception:                            # noqa: BLE001
        pass
    return _read_json(path)


# ---------------- 迁移：从既有账号数据推断本机设备 ----------------
def _migrate_from_accounts(root: str) -> tuple:
    """扫描 accounts 目录，返回 (device_id, fp_state)。

    device_id 取出现次数最多的那个（同一台电脑历史上用的就是同一个），
    fp_state 取任一有效指纹（同机指纹一致）。
    """
    acc_dir = os.path.join(root, "accounts") if root else ""
    if not acc_dir or not os.path.isdir(acc_dir):
        return "", {}
    votes = {}
    fp_state = {}
    try:
        names = os.listdir(acc_dir)
    except Exception:                            # noqa: BLE001
        return "", {}
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(acc_dir, name)
        # 账号文件是 DPAPI 密文（GMT_DPAPI1），必须走 mihoyo_notes 的解密入口；
        # 指纹文件 .fp_*.json 是明文 JSON。
        st = _read_json(path) if name.startswith(".fp_") else _read_account_json(path)
        if not st:
            continue
        if name.startswith(".fp_"):
            # 历史上有多个指纹文件时取 seed_time 最新的那份：
            # 那就是这台机器最近一次真实使用的指纹，直接沿用才不会判成新设备。
            if st.get("fp"):
                try:
                    newer = int(st.get("seed_time") or 0)
                except Exception:                # noqa: BLE001
                    newer = 0
                try:
                    cur = int(fp_state.get("seed_time") or 0)
                except Exception:                # noqa: BLE001
                    cur = 0
                if not fp_state.get("fp") or newer > cur:
                    fp_state = st
            continue
        did = str(st.get("device_id") or "").strip()
        if did:
            votes[did] = votes.get(did, 0) + 1
    best = ""
    if votes:
        best = max(votes.items(), key=lambda kv: kv[1])[0]
    return best, fp_state


# ---------------- 设备指纹 ----------------
def _ensure_fp(st: dict) -> str:
    """调 getFp 补真设备指纹（对应 TG 的 checkDeviceFp）；失败返回空串，绝不伪造。"""
    from mihoyo_notes import generate_fp
    target = fp_file()
    if not target or not st.get("device_id"):
        return ""
    if not os.path.exists(target):
        _write_json(target, {
            "device_id": str(st.get("device_id") or ""),
            "seed_id": str(st.get("seed_id") or ""),
            "seed_time": str(st.get("seed_time") or ""),
        })
    fp = generate_fp(str(st.get("device_id") or ""), "", target,
                     device_name=str(st.get("device_name") or ""),
                     product=str(st.get("product") or ""))
    state = _read_json(target)
    if state.get("seed_id"):
        st["seed_id"] = str(state.get("seed_id") or st.get("seed_id") or "")
        st["seed_time"] = str(state.get("seed_time") or st.get("seed_time") or "")
    return str(fp or "")


# ---------------- 对外入口 ----------------
def identity(force: bool = False) -> dict:
    """返回本机设备身份（首次调用时初始化并落盘）。"""
    with _LOCK:
        if _CACHE and not force:
            return dict(_CACHE)
        root = data_dir()
        path = device_file()
        st = _read_json(path) if path else {}

        if not st.get("device_id"):
            migrated_id, migrated_fp = _migrate_from_accounts(root)
            st = {
                # TG 用 uuid v4 原样（小写带连字符），不再转大写
                "device_id": migrated_id or str(uuid.uuid4()),
                "device_fp": str(migrated_fp.get("fp") or FP_PLACEHOLDER),
                "seed_id": (str(migrated_fp.get("seed_id") or "")
                            or _random_string(16, HEX_LOWER)),
                "seed_time": (str(migrated_fp.get("seed_time") or "")
                              or str(int(time.time() * 1000))),
                "device_name": _random_string(12, UPPER_NUMBER),
                "product": _random_string(6, UPPER_NUMBER),
                "device_model": "",
                "device_os": DEFAULT_DEVICE_OS,
                "lifecycle_id": uuid.uuid4().hex[:10],
                "created_at": int(time.time()),
                "source": "migrated" if migrated_id else "generated",
            }
            _write_json(path, st)

        # 兼容早期只写了部分字段的 device.json；
        # 旧版固定机型名（Xiaomi MI 8 SE / MI 8 SE）视为遗留，按 TG 重新生成随机串
        changed = False
        legacy_names = (LEGACY_DEVICE_NAME, LEGACY_DEVICE_MODEL)
        if not st.get("device_name") or str(st.get("device_name")) in legacy_names:
            st["device_name"] = _random_string(12, UPPER_NUMBER)
            changed = True
        if not st.get("product"):
            st["product"] = _random_string(6, UPPER_NUMBER)
            changed = True
        if not st.get("device_model") or str(st.get("device_model")) in legacy_names:
            st["device_model"] = st["product"]   # TG 的 device_model 取 product
            changed = True
        if not st.get("device_os"):
            st["device_os"] = DEFAULT_DEVICE_OS
            changed = True
        if not st.get("seed_id"):
            st["seed_id"] = _random_string(16, HEX_LOWER)
            changed = True
        if not st.get("seed_time"):
            st["seed_time"] = str(int(time.time() * 1000))
            changed = True
        if not st.get("lifecycle_id"):
            st["lifecycle_id"] = uuid.uuid4().hex[:10]
            changed = True

        # 与 TG checkDeviceFp 一致：指纹为空或仍是占位值时补一次真指纹；
        # 失败保留占位值 0000000000000，12 小时内不重复请求（避免每轮轮询打接口）
        if not st.get("device_fp") or str(st.get("device_fp")) == FP_PLACEHOLDER:
            last_try = float(st.get("fp_try_at") or 0)
            if time.time() - last_try > 12 * 3600:
                st["fp_try_at"] = int(time.time())
                changed = True
                fp = _ensure_fp(st)
                st["device_fp"] = fp or FP_PLACEHOLDER
                if fp:
                    st.pop("fp_try_at", None)
        if changed:
            _write_json(path, st)

        _CACHE.clear()
        _CACHE.update(st)
        return dict(st)


def device_id() -> str:
    """x-rpc-device_id：登录与业务请求一律使用这同一台设备。"""
    return str(identity().get("device_id") or "")


def device_fp() -> str:
    """x-rpc-device_fp：getFp 生成的长期设备指纹，同一台电脑永恒不变。"""
    return str(identity().get("device_fp") or "")


def device_name() -> str:
    return str(identity().get("device_name") or "")

def product() -> str:
    """getFp ext_fields 的 productName / display 前缀（TG 用 6 位随机串）。"""
    return str(identity().get("product") or "")


def device_model() -> str:
    return str(identity().get("device_model") or product() or "")


def device_os() -> str:
    return str(identity().get("device_os") or DEFAULT_DEVICE_OS)


def lifecycle_id() -> str:
    """Web 登录 x-rpc-lifecycle_id：固定值，避免每次登录被当成新会话/新设备。"""
    return str(identity().get("lifecycle_id") or "")


def stamp(cookies: dict) -> dict:
    """把本机 device_id 写进账号 Cookie（原地修改并返回）。"""
    if isinstance(cookies, dict) and not cookies.get("device_id"):
        did = device_id()
        if did:
            cookies["device_id"] = did
    return cookies


def summary() -> dict:
    """给 UI / 日志展示用的精简身份信息。"""
    st = identity()
    return {
        "device_id": st.get("device_id"),
        "device_fp": st.get("device_fp"),
        "device_name": st.get("device_name"),
        "product": st.get("product"),
        "device_model": st.get("device_model"),
        "device_os": st.get("device_os"),
        "source": st.get("source"),
        "file": device_file(),
    }


def reset() -> dict:
    """清空本机身份并重新初始化（仅在用户明确要换设备时调用）。"""
    with _LOCK:
        _CACHE.clear()
        for p in (device_file(), fp_file()):
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except Exception:                    # noqa: BLE001
                pass
        return identity(force=True)


if __name__ == "__main__":
    print(json.dumps(summary(), ensure_ascii=False, indent=2))
