# -*- coding: utf-8 -*-
"""
米游社实时便签检测模块（AutoPilotKit 专用，纯标准库，无第三方依赖）

功能：
- 便签账号 Cookie 存储：<data_dir>/accounts/<ltuid>.json（cookie 字典 + device_id）
- 每账号独立设备指纹：<data_dir>/accounts/.fp_<ltuid>.json
- 拉取单账号实时便签（体力/每日委托/探索派遣/洞天宝钱/参质变仪）
- 四状态判定：每日委托已领 / 探索派遣完成 / 洞天宝钱满 / 参质变仪可用
- 体力恢复倒计时（8 分钟/点，到上限恢复满时间）

来源：复用 multi_core.py + mihoyo_verify.py 的便签/指纹/DS 实现，
去除 GUI/验证弹窗依赖，改为纯 HTTP + 日志错误提示，便于在主程序后台线程轮询。
"""
import base64
import ctypes
import datetime
import hashlib
import html
import json
import os
import random
import re
import sys
import time
import urllib.request
import uuid

# ---------------- 米游社 app 请求常量 ----------------
SALT = "xV8v4Qu54lUKrEYFZkJhB8cuOh9Asafs"
VER = "2.75.1"

APP_HEADERS = {
    "x-rpc-app_version": VER,
    "User-Agent": f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) miHoYoBBS/{VER}",
    "x-rpc-client_type": "5",
    "x-rpc-sys_version": "17.1",
    "x-rpc-tool_version": "v5.0.1-ys",
    "x-rpc-device_name": "Android",
    "Origin": "https://webstatic.mihoyo.com",
    "X-Requested-With": "com.mihoyo.hyperion",
    "x-rpc-page": "v5.0.1-ys_#/ys/daily",
    "x-rpc-language": "zh-cn",
    "Referer": "https://webstatic.mihoyo.com/",
    "sec-fetch-dest": "empty",
    "sec-fetch-site": "same-site",
}

DAILY_NOTE_URL = ("https://api-takumi-record.mihoyo.com/"
                  "game_record/genshin/api/dailyNote")
# 实时便签小组件接口：战绩详情接口 dailyNote 会撞米游社人机验证（retcode=1034，
# 必须过极验才放行），而这条小组件通路走 stoken 直连、不经过该风控。
# 树脂 / 委托 / 宝钱 / 派遣 / 励行修远都齐；参量质变仪与周本减免它不返回。
WIDGET_NOTE_URL = ("https://api-takumi-record.mihoyo.com/"
                   "game_record/app/genshin/aapi/widget/v2?game_id=2")
# 小组件接口配套的签名盐（X6，与 x-rpc-client_type=2 配对使用）
SALT_X6 = "t0qEgfub6cvueAPgR5m9aQWWVciEer7v"
ACT_CALENDAR_URL = ("https://api-takumi-record.mihoyo.com/"
                    "game_record/genshin/api/act_calendar")
ACT_CALENDAR_URL_APP = ("https://api-takumi-record.mihoyo.com/"
                        "game_record/app/genshin/api/act_calendar")
BINDING_URL = ("https://api-takumi.mihoyo.com/binding/api/"
               "getUserGameRolesByCookie?game_biz=hk4e_cn")
FP_URL = "https://public-data-api.mihoyo.com/device-fp/api/getFp"

# 官方公告接口（hk4e-api，无需 Cookie / DS 签名，uid 可填任意合法值）
# 用途：act_calendar 的 start_time 是「公告发布时刻」（实测地脉移涌公告 12-05 12:00
# 发布，正文活动 12/07 04:00 才开，早约 2 天），不能当活动开始时间用；活动真实
# 起止只能从公告正文「〓活动时间〓」段取，故补这两个接口。
ANN_LIST_URL = ("https://hk4e-api.mihoyo.com/common/hk4e_cn/"
                "announcement/api/getAnnList")
ANN_CONTENT_URL = ("https://hk4e-api.mihoyo.com/common/hk4e_cn/"
                   "announcement/api/getAnnContent")
ANN_QUERY = ("game=hk4e&game_biz=hk4e_cn&lang=zh-cn&bundle_id=hk4e_cn"
             "&platform=pc&region=cn_gf01&level=60&uid=100000000")

# 体力恢复：每 8 分钟恢复 1 点
RESIN_PER_MIN = 8


# ==================== DPAPI 账号文件加密（Windows CryptProtectData）====================
# 账号 cookie 落盘前先用 DPAPI 加密（当前用户+本机可解），消除明文泄露风险。
# 文件格式：魔数 GMT_DPAPI1 开头 + base64(CryptProtectData(json))；
# 旧版明文文件无魔数，读取时自动兼容。
_DPAPI_MAGIC = b"GMT_DPAPI1\n"


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong),
                ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _dpapi_encrypt(raw: bytes) -> bytes:
    """CryptProtectData 加密（当前用户 + 本机范围，CRYPTPROTECT_UI_FORBIDDEN）。"""
    if sys.platform != "win32":
        return raw  # 非 Windows 环境降级为原样（不加密），保证开发环境可用
    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_wchar_p,
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_DATA_BLOB)]
    _crypt32.CryptProtectData.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(raw)
    blob_in = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DATA_BLOB()
    if not _crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None, 0x1,  # CRYPTPROTECT_UI_FORBIDDEN
            ctypes.byref(blob_out)):
        raise OSError("CryptProtectData 失败")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _kernel32.LocalFree(blob_out.pbData)


def _dpapi_decrypt(blob: bytes) -> bytes:
    """CryptUnprotectData 解密。"""
    if sys.platform != "win32":
        return blob
    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_DATA_BLOB)]
    _crypt32.CryptUnprotectData.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(blob)
    blob_in = _DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DATA_BLOB()
    if not _crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0x1,
            ctypes.byref(blob_out)):
        raise OSError("CryptUnprotectData 失败（账号文件可能损坏或非本机/本用户生成）")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _kernel32.LocalFree(blob_out.pbData)


def save_account_json(path: str, obj: dict) -> None:
    """DPAPI 加密写入账号 JSON 文件；兼容旧明文格式迁移。"""
    raw = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
    if sys.platform != "win32":
        with open(path, "wb") as f:
            f.write(raw)  # 非 Windows 降级明文，便于开发调试
        return
    blob = _dpapi_encrypt(raw)
    with open(path, "wb") as f:
        f.write(_DPAPI_MAGIC)
        f.write(base64.b64encode(blob))


def load_account_json(path: str) -> dict:
    """读取账号 JSON 文件：优先解密，兼容旧明文。"""
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(_DPAPI_MAGIC):
        blob = base64.b64decode(raw[len(_DPAPI_MAGIC):].strip())
        return json.loads(_dpapi_decrypt(blob).decode("utf-8"))
    return json.loads(raw.decode("utf-8"))


def gen_hex(n):
    return "".join(random.choices("0123456789abcdef", k=n))


def get_ds(query=None, body=None, salt=SALT):
    """米游社新版 DS（app salt）。query 为 GET 参数 dict，body 为 POST json dict。

    salt 默认用战绩 web 盐（X4）；小组件接口要用 SALT_X6，按需传入。
    """
    t = str(int(time.time()))
    r = str(random.randint(100000, 200000))
    q = "&".join(f"{k}={query[k]}" for k in sorted(query or {}))
    b = (json.dumps(body, ensure_ascii=False, separators=(",", ":"))
         if body else "")
    s = hashlib.md5(
        f"salt={salt}&t={t}&r={r}&b={b}&q={q}".encode()).hexdigest()
    return f"{t},{r},{s}"


def _fallback_device_id() -> str:
    """cookie 未带 device_id 时的兜底：用本机固化设备号，绝不现场随机。

    随机 device_id 会让同一台电脑在服务端表现为一台全新设备，直接触发
    「新设备验证」并污染账号的设备绑定，所以这里必须落到 device.json。
    """
    try:
        import mihoyo_device
        return mihoyo_device.device_id()
    except Exception:                                    # noqa: BLE001
        return ""


# ---- 随机串字符集（与 TeyvatGuide getRandomString 完全一致）----
UPPER_NUMBER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"   # upperNumber
HEX_LOWER = "0123456789abcdef"                          # hex
FP_PLACEHOLDER = "0000000000000"                        # 首次占位指纹


def _random_string(length: int, charset: str) -> str:
    """按指定字符集生成随机串（对齐 TG getRandomString）。"""
    return "".join(random.choice(charset) for _ in range(length))


def _device_meta() -> tuple:
    """取本机固化的 (device_name, product)，延迟导入避免循环依赖。"""
    try:
        import mihoyo_device as mdev
        st = mdev.identity() or {}
        return str(st.get("device_name") or ""), str(st.get("product") or "")
    except Exception:
        return "", ""


def _ext_fields(device_name: str = "", product: str = "") -> str:
    """getFp 的 ext_fields：完全照搬 TeyvatGuide 的模拟机型。

    机型固定在「小米 / Android 14 / SDK 34」这一套上，brand、model、osVersion、
    display、deviceInfo 全部由同一份 device_name / product 派生 —— 自洽是通过
    服务端一致性校验的关键，单独改任何一项都会互相矛盾（原 iOS 元数据已废弃）。
    """
    name, prod = device_name, product
    if not name or not prod:
        d_name, d_prod = _device_meta()
        name = name or d_name
        prod = prod or d_prod
    header = {
        "proxyStatus": 0,
        "isRoot": 0,
        "romCapacity": "512",
        "deviceName": name,
        "productName": prod,
        "romRemain": "512",
        "hostname": "dg02-pool03-kvm87",
        "screenSize": "1440x2905",
        "isTablet": 0,
        "aaid": "",
        "model": name,
        "brand": "Xiaomi",
        "hardware": "qcom",
        "deviceType": "OP5913L1",
        "devId": "unknown",
        "serialNumber": "unknown",
        "sdCardCapacity": 512215,
        "buildTime": "1693626947000",
        "buildUser": "android-build",
        "simState": "5",
        "ramRemain": "239814",
        "appUpdateTimeDiff": 1702604034882,
        "deviceInfo": ("XiaoMi %s OP5913L1:13 SKQ1.221119.001 "
                       "T.118e6c7-5aa23-73911:user release-keys") % name,
        "vaid": "",
        "buildType": "user",
        "sdkVersion": "34",
        "ui_mode": "UI_MODE_TYPE_NORMAL",
        "isMockLocation": 0,
        "cpuType": "arm64-v8a",
        "isAirMode": 0,
        "ringMode": 2,
        "chargeStatus": 1,
        "manufacturer": "XiaoMi",
        "emulatorStatus": 0,
        "appMemory": "512",
        "osVersion": "14",
        "vendor": "unknown",
        "accelerometer": "1.4883357x9.80665x-0.1963501",
        "sdRemain": 239600,
        "buildTags": "release-keys",
        "packageName": "com.mihoyo.hyperion",
        "networkType": "WiFi",
        "oaid": "",
        "debugStatus": 1,
        "ramCapacity": "469679",
        "magnetometer": "20.081251x-27.457501x2.1937501",
        "display": "%s_13.1.0.181(CN01)" % prod,
        "appInstallTimeDiff": 1688455751496,
        "packageVersion": "2.20.1",
        "gyroscope": "0.030226856x-0.014647375x-0.0013732915",
        "batteryStatus": 100,
        "hasKeyboard": 0,
        "board": "taro",
    }
    return json.dumps(header, ensure_ascii=False)


def _load_fp_state(fp_file: str) -> dict:
    try:
        with open(fp_file, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _atomic_json(path: str, obj) -> None:
    """原子写 JSON：.tmp → flush+fsync → os.replace。写坏不落盘，旧文件保持原样。"""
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


def _save_fp_state(state: dict, fp_file: str):
    try:
        _atomic_json(fp_file, state)
    except Exception:
        pass


def generate_fp(device_id: str, cookie_str: str, fp_file: str,
                force: bool = False, device_name: str = "",
                product: str = "") -> str:
    """调用 getFp 生成设备指纹并持久化（每账号独立 fp_file）。失败返回 ""。

    流程与 TeyvatGuide getDeviceFp 一致：
    - device_id 与 bbs_device_id 复用同一份固化 device_id（原先每次随机，
      导致服务端看到的设备与后续请求不一致，是判新设备的直接原因）；
    - seed_id / seed_time 复用固化值，不重新生成；
    - device_fp 传当前已知指纹（首次为占位 0000000000000）；
    - platform 固定 "2"，ext_fields 为同一套自洽的小米 Android 机型。

    已有有效指纹时直接复用，不再重复请求 getFp（便签每轮轮询都会调用本函数，
    避免每账号每轮一次无效网络请求；force=True 可强制刷新）。
    """
    state = _load_fp_state(fp_file)
    if not force and state.get("fp"):
        return state["fp"]
    dev_id = str(device_id or state.get("device_id") or "").strip()
    if not dev_id:
        return ""
    seed_id = state.get("seed_id") or _random_string(16, HEX_LOWER)
    seed_time = state.get("seed_time") or str(int(time.time() * 1000))
    old_fp = str(state.get("fp") or FP_PLACEHOLDER)
    name, prod = device_name, product
    if not name or not prod:
        d_name, d_prod = _device_meta()
        name = name or d_name
        prod = prod or d_prod
    body = {
        "device_id": dev_id,
        "seed_id": seed_id,
        "platform": "2",
        "seed_time": seed_time,
        "ext_fields": _ext_fields(name, prod),
        "app_name": "bbs_cn",
        "bbs_device_id": dev_id,
        "device_fp": old_fp,
    }
    headers = dict(APP_HEADERS)
    headers["x-rpc-device_id"] = dev_id
    if name:
        headers["x-rpc-device_name"] = name
    headers["Content-Type"] = "application/json"
    headers["Cookie"] = (f"DEVICEFP_SEED_ID={seed_id};"
                         f"DEVICEFP_SEED_TIME={seed_time};"
                         f"DEVICEFP={old_fp};{cookie_str}")
    req = urllib.request.Request(
        FP_URL, data=json.dumps(body).encode("utf-8"),
        headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        fp = (data.get("data") or {}).get("device_fp") or ""
    except Exception:
        fp = ""
    state.update({"seed_id": seed_id, "seed_time": seed_time,
                  "device_id": dev_id})
    if fp:
        state["fp"] = fp
    _save_fp_state(state, fp_file)
    return fp


def _cookie_str(cookies: dict) -> str:
    """拼 Cookie 头字符串：剔除本地元数据（_ 前缀，含中文昵称/头像等）与验证字段，
    避免中文/非 ASCII 混入 HTTP 头导致 latin-1 编码失败。
    src_token/src_token_type 是登录源票（本地换票用），不是给服务端的 Cookie，一并剔除。"""
    return ";".join(f"{k}={v}" for k, v in cookies.items()
                    if not k.startswith("_") and not k.startswith("challenge_")
                    and k not in ("src_token", "src_token_type"))


def _base_headers(cookies, device_id, device_fp, fp_file="") -> dict:
    h = dict(APP_HEADERS)
    h["x-rpc-device_id"] = device_id
    # 设备名与 getFp 的 ext_fields 取同一份（TG 全链路共用一份 deviceInfo）
    name, prod = _device_meta()
    if name:
        h["x-rpc-device_name"] = name
    if prod:
        h["x-rpc-device_model"] = prod
    if device_fp:
        h["x-rpc-device_fp"] = device_fp
    h["x-rpc-challenge_path"] = DAILY_NOTE_URL
    fp_cookies = ""
    if fp_file:
        st = _load_fp_state(fp_file)
        if st.get("seed_id"):
            fp_cookies = (f"DEVICEFP_SEED_ID={st['seed_id']};"
                          f"DEVICEFP_SEED_TIME={st.get('seed_time', '')};"
                          f"DEVICEFP={st.get('fp', '')};")
    h["Cookie"] = fp_cookies + _cookie_str(cookies)
    return h


def recognize_genshin_server(uid) -> str:
    """原神国服服务器：官服 cn_gf01 / B站服 cn_qd01。"""
    first = str(uid)[0]
    return "cn_gf01" if first in "1234" else "cn_qd01"


def parse_cookie_str(s: str) -> dict:
    """解析 "k1=v1; k2=v2" 形式 Cookie 字符串为字典。"""
    out = {}
    for seg in s.replace("\n", ";").split(";"):
        seg = seg.strip()
        if not seg or "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        out[k.strip()] = v.strip()
    return out


# ---------------- 胡桃工具箱凭据自动同步（Cookie 自动刷新） ----------------
# 米游社没有任何「用 ltoken 反换 stoken」的接口，账号里的 ltoken_v2 /
# cookie_token_v2 过期后接口只会回 10001 / -100 / 1034，只能靠重新登录刷新。
# 胡桃工具箱（Snap.Hutao）本地库 Userdata.db 的 users 表保存着同一批账号的
# stoken（长期）与最新 v2 令牌，且胡桃自己会定期续期。所以取数撞上登录失效时，
# 这里按 mid（或 aid）精确匹配，把胡桃库里同一账号的令牌同步进来重试一次，
# 等于「自动刷新 Cookie」，不必再让用户手工粘 Cookie 或重新扫码。
# 只读：库文件复制到临时目录再查，绝不改动胡桃自身数据。

HUTAO_TOKEN_KEYS = (
    "stoken", "stoken_v2", "stuid", "mid",
    "cookie_token", "cookie_token_v2", "account_id", "account_id_v2",
    "account_mid_v2", "ltoken", "ltoken_v2", "ltuid_v2", "ltmid_v2",
    "login_ticket", "login_uid",
)
# 登录态失效类返回码：撞上就先自动同步胡桃凭据再重试一次
LOGIN_INVALID_CODES = (10001, -100, 1034)


def _parse_kv_cookie(raw) -> dict:
    """胡桃 users 表的 Stoken/Ltoken/CookieToken 列都是 "k=v; k=v" 形式。"""
    out = {}
    for seg in str(raw or "").replace("\n", ";").split(";"):
        seg = seg.strip()
        if not seg or "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v:
            out[k] = v
    return out


_HUTAO_SCAN_CACHE = {"done": False, "paths": []}


def _hutao_db_candidates(data_dir: str = "", refresh: bool = False) -> list:
    """胡桃本地库候选：AppData 标准位 → 各盘根下一两层目录里的胡桃目录。

    扫盘结果进进程内缓存，避免每次取数都全盘遍历（多账号轮询时很费时）。
    """
    if _HUTAO_SCAN_CACHE["done"] and not refresh:
        return list(_HUTAO_SCAN_CACHE["paths"])
    out = []
    for base in (os.environ.get("LOCALAPPDATA") or "",
                 os.environ.get("APPDATA") or ""):
        if not base:
            continue
        for name in ("Snap.Hutao", "Snap.Hutao.Remastered", "SnapHutao",
                     "胡桃工具箱"):
            out.append(os.path.join(base, name, "Userdata.db"))
    roots = []
    if data_dir:
        roots.append(os.path.splitdrive(os.path.abspath(data_dir))[0] + os.sep)
    roots += [d + ":\\" for d in "CDEFGH"]
    seen = set()
    for root in roots:
        key = os.path.normcase(root)
        if key in seen or not os.path.isdir(root):
            continue
        seen.add(key)
        try:
            lvl1 = os.listdir(root)
        except OSError:
            continue
        for name1 in lvl1:
            p1 = os.path.join(root, name1)
            if not os.path.isdir(p1):
                continue
            if "hutao" in name1.lower() or "胡桃" in name1:
                out.append(os.path.join(p1, "Userdata.db"))
            try:
                lvl2 = os.listdir(p1)
            except OSError:
                continue
            for name2 in lvl2:
                if "hutao" not in name2.lower() and "胡桃" not in name2:
                    continue
                out.append(os.path.join(p1, name2, "Userdata.db"))
    uniq, seen_f = [], set()
    for p in out:
        k = os.path.normcase(p)
        if k not in seen_f and os.path.isfile(p):
            seen_f.add(k)
            uniq.append(p)
    _HUTAO_SCAN_CACHE["done"] = True
    _HUTAO_SCAN_CACHE["paths"] = list(uniq)
    return uniq


def _hutao_users(db_path: str) -> list:
    """读胡桃库 users 表（复制到临时目录只读查询），返回账号令牌列表。"""
    if not db_path or not os.path.isfile(db_path):
        return []
    import shutil
    import sqlite3
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="hutao_read_")
    tmp = os.path.join(tmpdir, "Userdata.db")
    rows, want = [], []
    try:
        shutil.copy2(db_path, tmp)
        con = sqlite3.connect(tmp)
        try:
            cur = con.cursor()
            cur.execute("SELECT name FROM sqlite_master "
                        "WHERE type='table' AND lower(name)='users'")
            if not cur.fetchone():
                return []
            cur.execute("PRAGMA table_info(users)")
            cols = {str(r[1]).lower(): str(r[1]) for r in cur.fetchall()}
            if "stoken" not in cols:
                return []
            want = [c for c in ("stoken", "ltoken", "cookietoken", "aid", "mid",
                                "cookietokenlastupdatetime") if c in cols]
            cur.execute("SELECT " + ", ".join(cols[c] for c in want) + " FROM users")
            rows = cur.fetchall()
        finally:
            con.close()
    except Exception:                                    # noqa: BLE001
        return []
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    out = []
    for row in rows:
        rec = dict(zip(want, row))
        tokens = {}
        for col in ("stoken", "ltoken", "cookietoken"):
            if col in rec:
                tokens.update(_parse_kv_cookie(rec[col]))
        aid = str(rec.get("aid") or tokens.get("stuid")
                  or tokens.get("ltuid_v2") or tokens.get("account_id") or "")
        mid = str(rec.get("mid") or tokens.get("mid")
                  or tokens.get("account_mid_v2") or tokens.get("ltmid_v2") or "")
        out.append({
            "aid": aid, "mid": mid,
            "ts": str(rec.get("cookietokenlastupdatetime") or ""),
            "cookies": tokens,
        })
    return out


def sync_cookies_from_hutao(cookies: dict, data_dir: str = "") -> dict:
    """把胡桃工具箱里同一账号的最新令牌同步进 cookies，返回合并结果。

    同账号判定：mid 精确相等优先，其次米游社账号 id（aid / ltuid）。多个库都命中
    时取 CookieTokenLastUpdateTime 最新的一条。无命中返回 {}，调用方按原样报错。
    """
    if not isinstance(cookies, dict) or not cookies:
        return {}
    want_mid = str(cookies.get("ltmid_v2") or cookies.get("account_mid_v2")
                   or cookies.get("mid") or "").strip()
    want_uid = str(cookies.get("ltuid_v2") or cookies.get("ltuid")
                   or cookies.get("account_id") or "").strip()
    if not want_mid and not want_uid:
        return {}
    best = None
    for db in _hutao_db_candidates(data_dir):
        for user in _hutao_users(db):
            hit = bool(want_mid) and user["mid"] == want_mid
            if not hit and want_uid:
                hit = user["aid"] == want_uid
            if not hit:
                continue
            tok = {k: v for k, v in user["cookies"].items()
                   if k in HUTAO_TOKEN_KEYS}
            if not any(tok.get(k) for k in ("ltoken_v2", "stoken",
                                           "cookie_token_v2", "cookie_token")):
                continue
            if best is None or user["ts"] > best["ts"]:
                best = {"tokens": tok, "ts": user["ts"]}
    if not best:
        return {}
    merged = {k: v for k, v in cookies.items() if k not in HUTAO_TOKEN_KEYS}
    merged.update(best["tokens"])
    for k, v in cookies.items():          # 本地元数据（_ 前缀）原样保留
        if k.startswith("_"):
            merged[k] = v
    return merged


# ---------------- 账号存储 ----------------
def _challenge_file(data_dir: str) -> str:
    return os.path.join(data_dir, "cache", "daily_note_challenge.json")


def load_daily_note_challenges(data_dir: str) -> dict:
    """读本地缓存的 x-rpc-challenge（按 ltuid）。"""
    path = _challenge_file(data_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:                                       # noqa: BLE001
        return {}


def save_daily_note_challenge(data_dir: str, ltuid: str, challenge: str) -> None:
    """记住某账号的 x-rpc-challenge，供后续 dailyNote 请求复用。"""
    if not ltuid or not challenge:
        return
    data = load_daily_note_challenges(data_dir)
    data[str(ltuid)] = str(challenge)
    path = _challenge_file(data_dir)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:                                       # noqa: BLE001
        pass


def drop_daily_note_challenge(data_dir: str, ltuid: str) -> None:
    """challenge 失效时清掉，避免一直拿过期值重试。"""
    data = load_daily_note_challenges(data_dir)
    if str(ltuid) in data:
        data.pop(str(ltuid), None)
        path = _challenge_file(data_dir)
        try:
            _atomic_json(path, data)
        except Exception:                                   # noqa: BLE001
            pass


class NotesPoller:
    """便签检测轮询器：管理便签账号 Cookie，逐账号拉取便签并隔离失败。

    线程调度由主程序负责（本类方法不阻塞 UI）。
    """

    def __init__(self, data_dir: str):
        self.accounts_dir = os.path.join(data_dir, "accounts")
        os.makedirs(self.accounts_dir, exist_ok=True)
        self.data_dir = data_dir
        # 人机验证通过后拿到的 x-rpc-challenge（按 ltuid，落盘复用）
        self.challenges = load_daily_note_challenges(data_dir)
        # 本轮因 1034 未验证的账号，界面据此决定是否弹验证窗
        self.pending_verify = {}

    def remember_challenge(self, ltuid: str, challenge: str) -> None:
        self.challenges[str(ltuid)] = str(challenge)
        save_daily_note_challenge(self.data_dir, ltuid, challenge)

    def forget_challenge(self, ltuid: str) -> None:
        self.challenges.pop(str(ltuid), None)
        drop_daily_note_challenge(self.data_dir, ltuid)

    def _fp_file(self, ltuid: str) -> str:
        return os.path.join(self.accounts_dir, f".fp_{ltuid}.json")

    def _account_path(self, ltuid: str) -> str:
        return os.path.join(self.accounts_dir, f"{ltuid}.json")

    def list_accounts(self) -> list:
        """返回 [{ltuid, name, file}]，按 ltuid 排序。"""
        out = []
        if not os.path.isdir(self.accounts_dir):
            return out
        for fn in sorted(os.listdir(self.accounts_dir)):
            if not fn.endswith(".json") or fn.startswith("."):
                continue
            path = os.path.join(self.accounts_dir, fn)
            try:
                cookies = load_account_json(path)
            except Exception:
                continue
            ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
            if not ltuid:
                continue
            out.append({
                "ltuid": ltuid,
                "name": cookies.get("_display_name") or ltuid,
                "file": path,
                "cookies": cookies,
            })
        return out

    def list_os_accounts(self) -> list:
        """返回国际服（HoYoLAB）账号 [{ltuid, name, file, cookies, region}]。

        国际服账号存在 accounts/hoyolab/<ltuid>.json（登录时由
        mihoyo_login.hl_save_cookie 落盘），与国服账号隔离子目录：
        list_accounts() 只看 accounts/*.json，不会把国际服账号混进米游社
        便签/社区链路；需要国际服账号的地方（签到绑定、国际服签到）单独调本方法。
        """
        out = []
        hl_dir = os.path.join(self.accounts_dir, "hoyolab")
        if not os.path.isdir(hl_dir):
            return out
        for fn in sorted(os.listdir(hl_dir)):
            if not fn.endswith(".json") or fn.startswith("."):
                continue
            path = os.path.join(hl_dir, fn)
            try:
                cookies = load_account_json(path)
            except Exception:
                continue
            ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
            if not ltuid:
                continue
            # 老数据可能没写 _region，这里补齐，避免被当成国服账号送进国服接口
            cookies.setdefault("_region", "hoyolab")
            out.append({
                "ltuid": ltuid,
                "name": cookies.get("_display_name") or ltuid,
                "file": path,
                "cookies": cookies,
                "region": "hoyolab",
            })
        return out

    def add_account(self, name: str, cookie_str: str) -> dict:
        """导入便签 Cookie。校验/生成设备指纹并拉取一次 uid，保存后返回账号信息。

        失败抛 RuntimeError（含原因）。
        """
        cookies = parse_cookie_str(cookie_str)
        if not cookies.get("ltuid") and not cookies.get("ltuid_v2"):
            raise RuntimeError("Cookie 缺少 ltuid/ltuid_v2，无法识别账号")
        ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid"))
        cookies["_display_name"] = name.strip() or ltuid
        device_id = cookies.get("device_id") or _fallback_device_id()
        cookies["device_id"] = device_id
        fp_file = self._fp_file(ltuid)
        fp = generate_fp(device_id, _cookie_str(cookies), fp_file)
        uid = get_game_uid(cookies, device_id, fp, fp_file)
        cookies.setdefault("_game_uid", uid)
        path = self._account_path(ltuid)
        save_account_json(path, cookies)
        return {"ltuid": ltuid, "name": cookies["_display_name"], "file": path}

    def remove_account(self, ltuid: str) -> None:
        for p in (self._account_path(ltuid), self._fp_file(ltuid)):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _save_cookies(self, cookies: dict) -> None:
        """把刷新后的 Cookie 写回账号文件；文件不存在则不新建（不造幽灵账号）。"""
        ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
        if not ltuid:
            return
        path = self._account_path(ltuid)
        if not os.path.isfile(path):
            return
        try:
            save_account_json(path, cookies)
        except Exception:                                # noqa: BLE001
            pass

    def _request_daily_note(self, cookies: dict, challenge: str = ""):
        """发一次便签请求，返回 (原始响应 JSON, 请求用的 uid)。"""
        ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid"))
        device_id = cookies.get("device_id") or _fallback_device_id()
        fp_file = self._fp_file(ltuid)
        fp = generate_fp(device_id, _cookie_str(cookies), fp_file)
        uid = cookies.get("_game_uid") or ""
        if not uid:
            uid = get_game_uid(cookies, device_id, fp, fp_file)
        server = recognize_genshin_server(uid)
        query = {"role_id": str(uid), "server": server}
        headers = _base_headers(cookies, device_id, fp, fp_file)
        if challenge:
            headers["x-rpc-challenge"] = str(challenge)
        headers["DS"] = get_ds(query)
        url = DAILY_NOTE_URL + "?" + "&".join(f"{k}={query[k]}" for k in query)
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8")), str(uid)

    def _widget_tokens(self, cookies: dict) -> dict:
        """小组件接口走 stoken 鉴权，整理 stoken / mid / stuid 三元组。"""
        return {
            "stoken": str(cookies.get("stoken_v2") or cookies.get("stoken")
                          or ""),
            "mid": str(cookies.get("ltmid_v2") or cookies.get("account_mid_v2")
                       or cookies.get("mid") or ""),
            "stuid": str(cookies.get("stuid") or cookies.get("ltuid_v2")
                         or cookies.get("ltuid") or ""),
        }

    def _request_widget_note(self, cookies: dict):
        """走小组件便签接口取数（stoken 直连，不经战绩详情页的极验风控）。

        返回 (原始响应 JSON, uid)。缺 stoken / mid 直接抛 RuntimeError。
        """
        tok = self._widget_tokens(cookies)
        if not all(tok.values()):
            raise RuntimeError("账号缺少 stoken / mid，无法走小组件便签接口")
        headers = dict(APP_HEADERS)
        headers["x-rpc-client_type"] = "2"      # 小组件接口固定 client_type=2
        headers["Accept"] = "application/json"
        headers["Referer"] = "https://app.mihoyo.com"
        headers["Origin"] = "https://app.mihoyo.com"
        device_id = cookies.get("device_id") or _fallback_device_id()
        if device_id:
            headers["x-rpc-device_id"] = device_id
        headers["DS"] = get_ds({"game_id": "2"}, salt=SALT_X6)
        headers["Cookie"] = (f"stoken={tok['stoken']};"
                             f"mid={tok['mid']};stuid={tok['stuid']}")
        req = urllib.request.Request(WIDGET_NOTE_URL, headers=headers,
                                     method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data, str(cookies.get("_game_uid") or tok["stuid"])

    def fetch_notes(self, cookies: dict) -> dict:
        """拉取单账号完整便签并结构化。失败抛 RuntimeError。

        先走战绩详情接口 dailyNote（字段最全）；拿不到时依次兜底：
        1) 小组件便签接口 widget/v2（stoken 直连，绕过战绩接口的人机验证）
        2) 把胡桃工具箱里同账号最新令牌同步进来，重试一次 dailyNote
        仍失败才如实报错。
        """
        ltuid_key = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
        challenge = self.challenges.get(ltuid_key, "")
        data, uid = self._request_daily_note(cookies, challenge)
        if data.get("retcode") == 0:
            self.pending_verify.pop(ltuid_key, None)
            return self._structure(data.get("data") or {}, uid)
        first_rc = data.get("retcode")
        if first_rc == 1034 and challenge:
            # 验证凭证过期：清掉后不带挑战再试一次，仍 1034 就标记为待验证
            self.forget_challenge(ltuid_key)
            data, uid = self._request_daily_note(cookies)
            first_rc = data.get("retcode")
            if first_rc == 0:
                self.pending_verify.pop(ltuid_key, None)
                return self._structure(data.get("data") or {}, uid)
        if first_rc == 1034:
            self.pending_verify[ltuid_key] = True
        widget_err = ""
        try:
            wdata, wid = self._request_widget_note(cookies)
            if wdata.get("retcode") == 0:
                return self._structure(wdata.get("data") or {}, wid,
                                       source="widget")
            widget_err = f"retcode={wdata.get('retcode')}"
        except Exception as e:                             # noqa: BLE001
            widget_err = str(e)
        if first_rc in LOGIN_INVALID_CODES:
            merged = sync_cookies_from_hutao(
                cookies, os.path.dirname(self.accounts_dir or ""))
            if merged:
                cookies.clear()
                cookies.update(merged)
                self._save_cookies(cookies)
                data, uid = self._request_daily_note(cookies)
                if data.get("retcode") == 0:
                    return self._structure(data.get("data") or {}, uid)
        raise RuntimeError(
            f"便签获取失败 retcode={first_rc} {data.get('message')}"
            f"（小组件接口同样失败：{widget_err or '未尝试'}）")

    def _structure(self, data: dict, uid: str, source: str = "dailyNote") -> dict:
        # 小组件接口把委托字段放在顶层、不返回 daily_task 段，这里统一兜底
        daily = data.get("daily_task") or {}
        # 参量质变仪只有战绩详情接口返回；小组件接口没有这一段，保持 None，
        # 让界面能区分「账号确实没有」和「当前接口不提供」
        tf_raw = data.get("transformer")
        tf = tf_raw if isinstance(tf_raw, dict) else {}
        tf_rec = tf.get("recovery_time") or {}
        tf_ready = bool(tf.get("obtained")) and bool(tf_rec.get("reached"))
        # recovery 必须是秒数（界面要拿它做本地倒计时），展示文本另存 recovery_text；
        # 接口给的是 Day/Hour/Minute/Second 四段，解析不出来就留 None，不编 0
        tf_remain_sec = None
        tf_remain_text = ""
        if tf.get("obtained") and not tf_ready:
            try:
                tf_remain_sec = (int(tf_rec.get("Day") or 0) * 86400
                                 + int(tf_rec.get("Hour") or 0) * 3600
                                 + int(tf_rec.get("Minute") or 0) * 60
                                 + int(tf_rec.get("Second") or 0))
            except (TypeError, ValueError):
                tf_remain_sec = None
            tf_remain_text = (f"{tf_rec.get('Day', 0)}天{tf_rec.get('Hour', 0)}时"
                              f"{tf_rec.get('Minute', 0)}分")
        wa = data.get("week_active_progress") or {}
        expeditions = data.get("expeditions") or []
        exp_finished = sum(1 for e in expeditions if e.get("status") == "Finished")
        exp_remain_sec = None
        for e in expeditions:
            if e.get("status") != "Finished":
                # 接口的 remained_time 是字符串（"23465"），不能只认数字
                rt = _to_sec(e.get("remained_time"))
                if rt is not None and rt >= 0:
                    exp_remain_sec = min(
                        rt, exp_remain_sec) if exp_remain_sec is not None else rt
        return {
            "uid": uid,
            "source": source,
            "resin": data.get("current_resin"),
            "max_resin": data.get("max_resin"),
            "resin_recovery_sec": self._parse_resin_sec(
                data.get("resin_recovery_time"),
                data.get("current_resin"), data.get("max_resin")),
            "commission": {
                "finished": daily.get("finished_task_num",
                                      data.get("finished_task_num")),
                "total": daily.get("total_task_num",
                                   data.get("total_task_num")),
                "extra_reward": bool(daily.get(
                    "is_extra_task_reward_received",
                    data.get("is_extra_task_reward_received", False))),
                # 以下为 dailyNote 才返回的历练点明细，小组件接口为 None/空
                "stored": daily.get("stored_attendance"),
                "stored_countdown": daily.get("stored_attendance_refresh_countdown"),
                "attendance_visible": bool(daily.get("attendance_visible", False)),
                "attendance": [
                    {"status": (r or {}).get("status"),
                     "progress": (r or {}).get("progress")}
                    for r in (daily.get("attendance_rewards") or [])
                    if isinstance(r, dict)
                ],
                "rewards": [
                    (r or {}).get("status")
                    for r in (daily.get("task_rewards") or [])
                    if isinstance(r, dict)
                ],
            },
            "home_coin": {
                "current": data.get("current_home_coin"),
                "max": data.get("max_home_coin"),
            },
            "transformer": (None if not isinstance(tf_raw, dict) else {
                "obtained": bool(tf.get("obtained")),
                "ready": tf_ready,
                "recovery": tf_remain_sec,
                "recovery_text": tf_remain_text,
            }),
            "expedition": {
                "current": data.get("current_expedition_num"),
                "max": data.get("max_expedition_num"),
                "finished": exp_finished,
                "remain_sec": exp_remain_sec,
                # 逐个派遣明细：接口只回头像与状态（小组件接口不含剩余时间）
                "items": [
                    {"icon": e.get("avatar_side_icon") or "",
                     "status": e.get("status") or "",
                     "remain_sec": _to_sec(e.get("remained_time"))}
                    for e in expeditions
                ],
            },
            # 励行修远：progress_* 为本周任务进度，period_progress_* 为整期进度
            "week_active": {
                "current": wa.get("progress_current"),
                "total": wa.get("progress_total"),
                "period_current": wa.get("period_progress_current"),
                "period_total": wa.get("period_progress_total"),
                "is_active_period": bool(wa.get("is_active_period", False)),
                "unlocked": bool(wa.get("unlock", False)),
                "weekday": wa.get("current_weekday"),
            },
            # 周本（值得铭记的强敌）树脂减免次数：本周剩余 / 每周上限
            "resin_discount": data.get("remain_resin_discount_num"),
            "resin_discount_limit": data.get("resin_discount_num_limit"),
        }

    @staticmethod
    def _parse_resin_sec(raw, current, max_resin) -> int:
        """resin_recovery_time 可能是秒数字符串/数字 或 HH:MM:SS；已回满返回 0。"""
        if current is not None and max_resin is not None:
            try:
                if int(current) >= int(max_resin):
                    return 0
            except (TypeError, ValueError):
                pass
        if raw is None:
            return 0
        if isinstance(raw, str) and ":" in raw:
            parts = raw.strip().split(":")
            try:
                nums = [int(p) for p in parts]
                return nums[0] * 3600 + nums[1] * 60 + nums[2]
            except (ValueError, IndexError):
                return 0
        try:
            return int(raw)
        except (TypeError, ValueError):
            return 0

    def fetch_all(self, only=None) -> list:
        """逐账号拉取便签，单账号失败不影响其他账号。

        only：只拉这些 ltuid（便签页单账号刷新用），其余账号跳过。
        返回 [{ltuid, name, ok, note/error}]。
        """
        out = []
        want = None
        if only is not None:
            seq = only if isinstance(only, (list, tuple, set)) else [only]
            want = {str(x) for x in seq if x}
        for acc in self.list_accounts():
            if want is not None and str(acc["ltuid"]) not in want:
                continue
            try:
                note = self.fetch_notes(acc["cookies"])
                out.append({"ltuid": acc["ltuid"], "name": acc["name"],
                            "ok": True, "note": note})
            except Exception as e:
                out.append({"ltuid": acc["ltuid"], "name": acc["name"],
                            "ok": False, "error": str(e)})
        return out

    # ---------------- 活动日历（act_calendar） ----------------
    def fetch_events(self, cookies: dict) -> dict:
        """拉取单账号原神活动日历（含活动/卡池/常驻挑战）。失败抛 RuntimeError。

        act_calendar 为米游社战绩「活动日历」模块数据源，返回当期活动列表、
        起止时间、倒计时、奖励与完成进度，可支撑智能便签活动截止提醒。
        """
        ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid"))
        device_id = cookies.get("device_id") or _fallback_device_id()
        fp_file = self._fp_file(ltuid)
        fp = generate_fp(device_id, _cookie_str(cookies), fp_file)
        uid = cookies.get("_game_uid") or ""
        if not uid:
            uid = get_game_uid(cookies, device_id, fp, fp_file)
        server = recognize_genshin_server(uid)
        body = {"role_id": str(uid), "server": server}
        headers = _base_headers(cookies, device_id, fp, fp_file)
        headers["DS"] = get_ds(body=body)
        headers["Content-Type"] = "application/json"
        last_err = None
        for url in (ACT_CALENDAR_URL, ACT_CALENDAR_URL_APP):
            try:
                req = urllib.request.Request(
                    url, data=json.dumps(body).encode("utf-8"),
                    headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if data.get("retcode") != 0:
                    last_err = RuntimeError(
                        f"活动日历获取失败 retcode={data.get('retcode')} "
                        f"{data.get('message')}（如需人机验证，请刷新 Cookie 或用其他工具完成验证）")
                    continue
                return self._structure_events(data.get("data") or {}, uid)
            except Exception as e:
                last_err = e
        raise RuntimeError(f"活动日历获取失败: {last_err}")

    def _structure_events(self, data: dict, uid: str) -> dict:
        """结构化 act_calendar 返回：活动/卡池/常驻挑战。"""
        events = [self._event_brief(a, "activity")
                  for a in (data.get("act_list") or [])]
        challenges = [self._event_brief(a, "challenge")
                      for a in (data.get("fixed_act_list") or [])]
        banners = []
        for pool_key, kind in (("avatar_card_pool_list", "character"),
                               ("weapon_card_pool_list", "weapon"),
                               ("mixed_card_pool_list", "chronicled")):
            for p in data.get(pool_key) or []:
                banners.append({
                    "kind": kind,
                    "pool_id": p.get("pool_id"),
                    "version": p.get("version_name"),
                    "name": p.get("pool_name"),
                    "pool_type": p.get("pool_type"),
                    "start_time": p.get("start_time"),
                    "end_time": p.get("end_time"),
                    "pool_status": p.get("pool_status"),
                    "countdown_seconds": p.get("countdown_seconds"),
                    "characters": [{"id": c.get("id"), "name": c.get("name"),
                                    "element": c.get("element"),
                                    "rarity": c.get("rarity")}
                                   for c in (p.get("avatars") or [])],
                    "weapons": [{"id": w.get("id"), "name": w.get("name"),
                                 "rarity": w.get("rarity")}
                                for w in (p.get("weapon") or [])],
                })
        return {"uid": uid, "events": events, "challenges": challenges,
                "banners": banners, "raw": data}

    @staticmethod
    def _event_brief(act: dict, kind: str) -> dict:
        rewards = [{"id": r.get("item_id"), "name": r.get("name"),
                    "num": r.get("num"), "rarity": r.get("rarity")}
                   for r in (act.get("reward_list") or [])]
        return {
            "kind": kind,
            "id": act.get("id"),
            "name": act.get("name"),
            "desc": (act.get("desc") or "").replace("\\n", "\n"),
            "type": act.get("type"),
            "start_time": act.get("start_time"),
            "end_time": act.get("end_time"),
            "status": act.get("status"),
            "countdown_seconds": act.get("countdown_seconds"),
            "is_finished": bool(act.get("is_finished")),
            "rewards": rewards,
        }

    def fetch_events_all(self) -> list:
        """逐账号拉取活动日历，单账号失败不影响其他账号。

        返回 [{ltuid, name, ok, events/error}]。
        """
        out = []
        for acc in self.list_accounts():
            try:
                ev = self.fetch_events(acc["cookies"])
                out.append({"ltuid": acc["ltuid"], "name": acc["name"],
                            "ok": True, "events": ev})
            except Exception as e:
                out.append({"ltuid": acc["ltuid"], "name": acc["name"],
                            "ok": False, "error": str(e)})
        return out


# ---------------- 状态判定与体力计算 ----------------
def classify_note(note: dict) -> dict:
    """四状态判定 + 体力信息。note 为 _structure 返回的结构化便签。"""
    comm = note.get("commission") or {}
    comm_fin = comm.get("finished") or 0
    comm_tot = comm.get("total") or 0
    daily_done = bool(comm_fin and comm_tot and
                      comm_fin >= comm_tot and comm.get("extra_reward"))
    daily_desc = f"委托 {comm_fin}/{comm_tot}"
    if comm_tot and not comm.get("extra_reward") and comm_fin >= comm_tot:
        daily_desc += "（未领奖励）"
    elif daily_done:
        daily_desc += "（已领）"

    exp = note.get("expedition") or {}
    exp_max = exp.get("max") or 0
    exp_fin = exp.get("finished") or 0
    exp_done = bool(exp_max and exp_fin >= exp_max)
    exp_desc = f"派遣 {exp_fin}/{exp_max}"
    if not exp_done and exp.get("remain_sec") is not None:
        exp_desc += f"（最近 {fmt_countdown(exp['remain_sec'])} 后完成）"
    elif exp_done:
        exp_desc += "（全部完成）"

    hc = note.get("home_coin") or {}
    hc_max = hc.get("max") or 0
    hc_cur = hc.get("current") or 0
    hc_full = bool(hc_max and hc_cur >= hc_max)
    hc_desc = f"洞天宝钱 {hc_cur}/{hc_max}"
    if hc_full:
        hc_desc += "（已满）"

    tf = note.get("transformer") or {}
    tf_ready = bool(tf.get("ready"))
    if note.get("transformer") is None:
        # 小组件便签接口不返回这一段，不能报成「未获得」
        tf_desc = "参质变仪（接口未提供）"
    elif tf_ready:
        tf_desc = "参质变仪可用"
    elif tf.get("obtained"):
        tf_desc = f"参质变仪恢复中 {tf.get('recovery_text') or ''}"
    else:
        tf_desc = "参质变仪未获得"

    resin = note.get("resin")
    max_resin = note.get("max_resin")
    resin_full_sec = resin_full_time(resin, max_resin, note.get("resin_recovery_sec"))
    if resin is None:
        resin_desc = "体力 -/-"
    else:
        resin_desc = f"体力 {resin}/{max_resin}"
        if resin_full_sec and resin_full_sec > 0:
            resin_desc += f"（满 {fmt_countdown(resin_full_sec)}）"

    # 励行修远：本周进度 progress_*，整期进度 period_progress_*
    wa = note.get("week_active") or {}
    wa_cur = wa.get("current") or 0
    wa_total = wa.get("total") or 0
    wa_done = bool(wa_total and wa_cur >= wa_total)
    pa_cur = wa.get("period_current") or 0
    pa_total = wa.get("period_total") or 0
    pa_full = bool(pa_total and pa_cur >= pa_total)
    if not (wa_total or pa_total):
        # 接口未返回该字段（部分账号/版本无此数据）时不出描述
        wa_desc = ""
    elif not wa.get("unlocked"):
        wa_desc = "励行修远 未解锁"
    elif pa_full:
        wa_desc = f"励行修远 本期 {pa_cur}/{pa_total}（已完成）"
    else:
        wa_desc = f"励行修远 本周 {wa_cur}/{wa_total}，本期 {pa_cur}/{pa_total}"

    # 周本树脂减免（本周剩余可用次数）
    rd = note.get("resin_discount")
    rd_desc = ""
    try:
        rd = int(rd) if rd is not None else None
    except (TypeError, ValueError):
        rd = None
    if rd is not None:
        rd_desc = f"周本减免剩 {rd} 次" if rd > 0 else "周本减免已用完"

    return {
        "daily_done": daily_done, "daily_desc": daily_desc,
        "expedition_done": exp_done, "expedition_desc": exp_desc,
        "home_coin_full": hc_full, "home_coin_desc": hc_desc,
        "transformer_ready": tf_ready, "transformer_desc": tf_desc,
        "resin": resin, "max_resin": max_resin,
        "resin_full_sec": resin_full_sec, "resin_desc": resin_desc,
        "week_active_done": wa_done, "period_active_full": pa_full,
        "week_active_desc": wa_desc,
        "week_active_cur": wa_cur, "week_active_total": wa_total,
        "period_active_cur": pa_cur, "period_active_total": pa_total,
        "resin_discount": rd, "resin_discount_desc": rd_desc,
    }


def _to_sec(v):
    """接口里的剩余时间常是字符串（"23465"），统一转成 int 秒；转不出返回 None。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def resin_full_time(resin, max_resin, recovery_sec: int = 0) -> int:
    """推算体力回满剩余秒数。recovery_sec 为到下一「点」的剩余秒数（API 返回）。

    每 8 分钟恢复 1 点：剩余点数 * 8*60 + 当前点到点剩余秒。
    """
    try:
        resin = int(resin)
        max_resin = int(max_resin)
    except (TypeError, ValueError):
        return 0
    if resin >= max_resin:
        return 0
    missing = max_resin - resin
    remain = max(0, int(recovery_sec or 0))
    return missing * RESIN_PER_MIN * 60 + remain


def fmt_countdown(sec: int) -> str:
    """秒数 -> "x小时y分z秒" 可读倒计时。"""
    sec = max(0, int(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}小时")
    if m:
        parts.append(f"{m}分")
    parts.append(f"{s}秒")
    return "".join(parts) if parts else "0秒"


def get_game_uid(cookies: dict, device_id: str, fp: str, fp_file: str = "") -> str:
    """从账号绑定列表取第一个原神角色的游戏内 UID。"""
    headers = _base_headers(cookies, device_id, fp, fp_file)
    headers["DS"] = get_ds()
    req = urllib.request.Request(BINDING_URL, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("retcode") != 0:
        raise RuntimeError(
            f"绑定列表接口失败 retcode={data.get('retcode')} "
            f"{data.get('message')}")
    for role in (data.get("data") or {}).get("list") or []:
        if role.get("game_biz") == "hk4e_cn":
            return str(role.get("game_uid"))
    raise RuntimeError("未找到原神（hk4e_cn）绑定角色")


_GAME_AVATAR_CACHE = {}  # uid -> (ts, url)，进程内 10 分钟缓存，避免频繁触发接口限流
_GAME_PROFILE_CACHE = {}  # uid -> (ts, profile dict)

GAME_INDEX_URL = ("https://api-takumi-record.mihoyo.com/"
                  "game_record/app/genshin/api/index")
GAME_CARD_URL = ("https://api-takumi-record.mihoyo.com/"
                 "game_record/card/wapi/getGameRecordCard")

# ——— Enka 公开接口（胡桃工具箱 Snap.Hutao 取「游戏内头像」的真实链路）———
# 胡桃源码依据（Masterain98/Snap.Hutao 镜像）：
#   Web/Enka/EnkaClient.cs        -> GET https://enka.network/api/uid/{uid}?info
#   Web/Enka/Model/ProfilePicture -> playerInfo.profilePicture{id,avatarId,costumeId}
#   Service/User/ProfilePictureService.cs -> profilePicture.Id 作为 ProfilePictureId
#   存入 uid_profile_pictures，再用本地 ProfilePicture 元数据表的 Id 匹配 Icon
# 即：id 是游戏 ProfilePictureExcelConfigData 的头像 ID，不是角色展柜头像。
ENKA_PLAYER_URL = "https://enka.network/api/uid/%s?info"
ENKA_PLAYER_PAGE = "https://enka.network/u/%s/"
ENKA_UI_URL = "https://enka.network/ui/%s.png"
ENKA_UA = ("AutoPilotKit/1.0.0 "
           "(https://github.com/yyxxcan/AutoPilotKit)")
# 头像 ID → 图标名映射表（游戏数据，胡桃自带 Metadata/CHS/ProfilePicture.json 同源）
PFP_METADATA_URLS = (
    "https://gitlab.com/Dimbreath/AnimeGameData/-/raw/master/"
    "ExcelBinOutput/ProfilePictureExcelConfigData.json",
)
_PFP_MAP_FILE = "profile_picture_map.json"
_PFP_MAP_TTL = 7 * 24 * 3600
_PFP_MAP_STATE = {"ts": 0.0, "map": {}}


def fetch_record_card(cookies: dict, device_id: str = "", fp: str = "",
                      fp_file: str = "") -> list:
    """拉取「角色绑定卡」列表（游戏内昵称/等级/服务器，不含游戏内头像）。

    实测 index 接口在部分登录态下返回 5003（App 记录接口校验失败），
    而本接口同 Cookie 返回 retcode=0，故作为游戏内昵称的兜底数据源。
    """
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "").strip()
    if not ltuid:
        raise RuntimeError("缺少 ltuid，无法拉取角色绑定卡")
    device_id = device_id or cookies.get("device_id") or _fallback_device_id()
    fp = fp or generate_fp(device_id, _cookie_str(cookies), fp_file)
    query = {"uid": ltuid}
    headers = _base_headers(cookies, device_id, fp, fp_file)
    headers["DS"] = get_ds(query)
    url = GAME_CARD_URL + "?" + "&".join("%s=%s" % (k, query[k]) for k in query)
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("retcode") != 0:
        raise RuntimeError("角色绑定卡接口失败 retcode=%s %s"
                           % (data.get("retcode"), data.get("message")))
    return (data.get("data") or {}).get("list") or []


def _card_to_profile(cards: list, uid: str) -> dict:
    """从绑定卡列表里挑出原神（game_id=2）且 UID 命中的那一条。"""
    pick = None
    for it in cards or []:
        if it.get("game_id") != 2:
            continue
        if str(it.get("game_role_id") or "") == uid:
            pick = it
            break
        if pick is None and it.get("has_role"):
            pick = it
    if not pick:
        return {}
    return {
        "uid": str(pick.get("game_role_id") or uid),
        "nickname": str(pick.get("nickname") or "").strip(),
        "head_icon": "",
        "region": str(pick.get("region_name") or pick.get("region") or "").strip(),
        "level": pick.get("level"),
    }


_APP_DIR_NAME = "AutoPilotKit"
# 旧名数据目录：仅有旧目录时回退使用，避免改名后账号丢失
_LEGACY_APP_DIR_NAMES = ("GenshinMultiAccountTool",)


def _data_root(base: str) -> str:
    new_dir = os.path.join(base, _APP_DIR_NAME)
    if os.path.isdir(new_dir):
        return new_dir
    for old_name in _LEGACY_APP_DIR_NAMES:
        old_dir = os.path.join(base, old_name)
        if os.path.isdir(old_dir):
            return old_dir
    return new_dir


data_root = _data_root  # 供 webview_* 等模块复用同一套目录解析规则


def _appdata_dir() -> str:
    """程序数据目录（与 accounts 同级），用于缓存头像映射表。"""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    path = _data_root(base)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        pass
    return path


def load_profile_picture_map(force: bool = False) -> dict:
    """加载「游戏内头像 ID → 图标名」映射表（ProfilePictureExcelConfigData）。

    与胡桃工具箱 Metadata/CHS/ProfilePicture.json 同源（都由游戏数据挖掘生成），
    但胡桃自带表会过期（新增头像缺失），故这里 7 天自动刷新一次并落盘缓存；
    拉取失败沿用旧表，不抛异常、不影响主流程。返回 {"头像ID(str)": "图标名"}。
    """
    now = time.time()
    st = _PFP_MAP_STATE
    if not force and st["map"] and now - st["ts"] < _PFP_MAP_TTL:
        return st["map"]
    path = os.path.join(_appdata_dir(), _PFP_MAP_FILE)
    if not force:
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
            ts = float(obj.get("ts") or 0)
            m = obj.get("map") or {}
            if isinstance(m, dict) and m:
                st["map"], st["ts"] = m, ts or now
                if now - ts < _PFP_MAP_TTL:
                    return st["map"]
        except (OSError, ValueError, TypeError):
            pass
    for url in PFP_METADATA_URLS:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": ENKA_UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                rows = json.loads(resp.read().decode("utf-8", "ignore"))
            m = {}
            for it in rows or []:
                try:
                    pid = int(it.get("id") or 0)
                except (TypeError, ValueError, AttributeError):
                    continue
                icon = str((it or {}).get("iconPath") or "").strip()
                if pid and icon:
                    m[str(pid)] = icon
            if m:
                st["map"], st["ts"] = m, now
                try:
                    _atomic_json(path, {"ts": now, "map": m})
                except OSError:
                    pass
                return m
        except Exception:
            continue
    return st["map"]


def _enka_icon_from_page(uid: str, timeout: int = 15) -> str:
    """映射表未收录该 ID 时的兜底：直接读 Enka 玩家页 SSR 出来的头像图标名。

    Enka 服务端渲染时已把 profilePicture.id 翻译成 logo，页面里是
    <figure class="avatar-icon"><img src="/ui/UI_AvatarIcon_xxx.png"></figure>。
    """
    req = urllib.request.Request(
        ENKA_PLAYER_PAGE % uid,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", "ignore")
    m = re.search(r'avatar-icon[^>]*>\s*<img[^>]+src="(/ui/UI_[A-Za-z0-9_]+\.png)"',
                  html)
    if not m:
        return ""
    return "https://enka.network" + m.group(1)


def fetch_enka_profile(uid: str, timeout: int = 15) -> dict:
    """用 Enka 公开接口取「游戏内资料」（胡桃工具箱取头像的真实链路）。

    链路：GET https://enka.network/api/uid/{uid}?info
          → playerInfo.nickname / level / profilePicture.id
          → id 查 ProfilePicture 映射表得 iconPath
          → 图标 https://enka.network/ui/{iconPath}.png
    特点：完全不需要米游社 Cookie、不签名、不受 index 的风控（retcode=1034）影响。

    返回 {"uid","nickname","head_icon","region","level"}；失败抛 RuntimeError。
    """
    uid = str(uid or "").strip()
    if not uid.isdigit():
        raise RuntimeError("UID 非法，无法请求 Enka")
    req = urllib.request.Request(
        ENKA_PLAYER_URL % uid,
        headers={"User-Agent": ENKA_UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception as e:
        raise RuntimeError("Enka 请求失败 %s %s" % (type(e).__name__, e))
    if not isinstance(data, dict) or not data.get("playerInfo"):
        raise RuntimeError("Enka 未返回玩家资料（可能 404/风控/隐私设置）")
    pi = data.get("playerInfo") or {}
    prof = {
        "uid": uid,
        "nickname": str(pi.get("nickname") or "").strip(),
        "head_icon": "",
        "region": "",
        "level": pi.get("level"),
    }
    try:
        prof["region"] = recognize_genshin_server(uid)
    except Exception:
        prof["region"] = ""
    pfp = pi.get("profilePicture") or {}
    pid = pfp.get("id") if isinstance(pfp, dict) else None
    icon_path = ""
    try:
        if pid:
            icon_path = load_profile_picture_map().get(str(int(pid)), "")
    except (TypeError, ValueError):
        icon_path = ""
    if icon_path:
        prof["head_icon"] = ENKA_UI_URL % icon_path
    else:
        # 表里没有（新头像未收录/ID 异常）→ 读 Enka 页面 SSR 的头像兜底
        try:
            prof["head_icon"] = _enka_icon_from_page(uid, timeout)
        except Exception:
            prof["head_icon"] = ""
    return prof


def fetch_game_profile(cookies: dict, fp_file: str = "") -> dict:
    """拉取「游戏内资料」：游戏内昵称 + 游戏内头像（一次 index 请求拿全）。

    与米游社账号资料的严格区分（2026-11-10 修正）：
    - 游戏内昵称 = 角色 game_record 的 role.nickname（如「夜雨~星辰」），
      不是米游社昵称/账号备注；
    - 游戏内头像 = role.game_head_icon（玩家在游戏资料页自己设置的头像，
      与游戏内、胡桃工具箱完全一致），不是角色橱窗里的角色图标。

    返回 {"uid","nickname","head_icon","region","level"}，失败抛 RuntimeError。
    """
    device_id = cookies.get("device_id") or _fallback_device_id()
    fp = generate_fp(device_id, _cookie_str(cookies), fp_file)
    uid = str(cookies.get("_game_uid") or cookies.get("game_uid") or "").strip()
    if not uid:
        uid = str(get_game_uid(cookies, device_id, fp, fp_file) or "").strip()
    if not uid:
        raise RuntimeError("未找到原神 UID，无法拉取游戏资料")

    now = time.time()
    cached = _GAME_PROFILE_CACHE.get(uid)
    if cached and now - cached[0] < (cached[2] if len(cached) > 2 else 600):
        return dict(cached[1])

    server = recognize_genshin_server(uid)
    query = {"role_id": uid, "server": server}
    headers = _base_headers(cookies, device_id, fp, fp_file)
    headers["DS"] = get_ds(query)
    url = (GAME_INDEX_URL + "?" +
           "&".join("%s=%s" % (k, query[k]) for k in query))
    prof = {}
    index_err = ""
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("retcode") != 0:
            index_err = "retcode=%s %s" % (data.get("retcode"), data.get("message"))
        else:
            role = (data.get("data") or {}).get("role") or {}
            icon = str(role.get("game_head_icon")
                       or role.get("AvatarUrl") or "").strip()
            prof = {
                "uid": uid,
                "nickname": str(role.get("nickname") or "").strip(),
                "head_icon": icon,
                "region": str(role.get("region") or "").strip(),
                "level": role.get("level"),
            }
    except Exception as e:  # 网络/解析异常同样走兜底
        index_err = "%s %s" % (type(e).__name__, e)
    if not prof.get("nickname"):
        # 兜底 1：角色绑定卡（同 Cookie 下实测可用），只缺游戏内头像
        try:
            card = _card_to_profile(
                fetch_record_card(cookies, device_id, fp, fp_file), uid)
        except Exception:
            card = {}
        if card.get("nickname"):
            prof = card
    # 兜底 2（关键）：Enka 公开接口 —— 胡桃工具箱取「游戏内头像」的真实链路。
    # index 对网页登录态恒返 1034 风控时，这是唯一能拿到游戏内头像的路径，
    # 且不需要 Cookie/签名。只补空字段，绝不覆盖 index 已给出的值。
    enka_err = ""
    if not prof.get("head_icon") or not prof.get("nickname"):
        try:
            enka = fetch_enka_profile(uid)
        except Exception as e:
            enka = {}
            enka_err = "%s %s" % (type(e).__name__, e)
        for k in ("nickname", "head_icon", "region", "level"):
            if not prof.get(k) and enka.get(k):
                prof[k] = enka[k]
    prof.setdefault("uid", uid)
    if not prof.get("nickname") and not prof.get("head_icon"):
        raise RuntimeError("游戏详情接口失败 %s%s" % (
            index_err or "无游戏内资料",
            ("；Enka 失败：" + enka_err) if enka_err else ""))
    # 头像没取到时只做短缓存，避免不完整资料被长时间钉死
    ttl = 600 if prof.get("head_icon") else 120
    _GAME_PROFILE_CACHE[uid] = (now, dict(prof), ttl)
    return prof


def fetch_game_head_icon(cookies: dict) -> str:
    """拉取「游戏内头像」URL（兼容旧调用：等价于 fetch_game_profile 的 head_icon）。"""
    prof = fetch_game_profile(cookies)
    icon = (prof.get("head_icon") or "").strip()
    if not icon:
        raise RuntimeError("接口未返回 game_head_icon（游戏内头像未设置/隐私未公开）")
    return icon


def fetch_game_avatar(cookies: dict) -> str:
    """拉取当前账号的「游戏内头像」URL（旧名保留，等价 fetch_game_head_icon）。

    统一走米游社 game_record 的 role.game_head_icon（与胡桃工具箱同源）。
    不再回退 Enka / 角色橱窗 —— 语义不同，会显示成错误头像。
    """
    return fetch_game_head_icon(cookies)


# ==================== 官方公告：活动真实起止时间 ====================
# act_calendar（活动日历）返回的 start_time 是「公告发布时刻」，比正文活动实开
# 时间早约 2 天（实测地脉移涌：公告 2026-12-05 12:00 发布，正文活动时间
# 2026/12/07 04:00 才开始）。凡是需要判断「活动是否已开 / 活动窗口」的地方，
# 一律走本组函数从公告正文取，不要用 act_calendar 的 start_time。

# 「活动时间」标记后向后搜索的字符窗口，避免误抓卡池/其他小节的时间段
_ANN_TIME_HINT_WINDOW = 400
_ANN_TIME_RE = re.compile(
    r"(\d{4})/(\d{1,2})/(\d{1,2})\s*(\d{1,2}):(\d{2})\s*[~～至]\s*"
    r"(\d{4})/(\d{1,2})/(\d{1,2})\s*(\d{1,2}):(\d{2})")


def _ann_get_json(url: str, timeout: int = 15) -> dict:
    """公告接口 GET（无需 Cookie / DS，普通浏览器 UA 即可）。"""
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ann_plain_text(content: str) -> str:
    """公告正文 HTML → 纯文本。

    正文里的时间节点写作 <t class="t_lc" contenteditable="false">2026/12/07 04:00</t>，
    且标签本身又被转义成 &lt;t ...&gt;，故必须先 html.unescape 再去标签，否则
    时间串中间夹着标签文本，正则取不到。
    """
    t = html.unescape(str(content or ""))
    t = re.sub(r"<[^>]*>", "", t)
    t = t.replace("&nbsp;", " ").replace("\u3000", " ").replace("\xa0", " ")
    return re.sub(r"[ \t]+", " ", t)


def _ann_ts(y, mo, d, hh, mi, ss=0) -> int:
    """按北京时间（UTC+8）换算时间戳，避免依赖本机时区设置。"""
    dt = datetime.datetime(int(y), int(mo), int(d), int(hh), int(mi), int(ss),
                           tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
    return int(dt.timestamp())


# 各分区要盯的小节标题：默认取「活动时间」，幽境危战要的是「紊乱爆发期」
# （其整体活动时间与爆发期并不相同，便签只在爆发期内才该触发）
ANN_DEFAULT_MARKERS = ("活动时间",)


def parse_ann_activity_time(content: str, markers=None) -> dict:
    """从公告正文取指定小节的真实起止时间。

    markers 是要盯的小节标题，str 或序列，按顺序尝试，命中即用；默认
    「活动时间」。幽境危战传 ("紊乱爆发期", "爆发期", "活动时间") ——
    它正文里「整体活动时间」与「紊乱爆发期」是两个不同区间，必须取后者。

    只在标题出现位置之后的窗口内匹配（防止抓到引言/卡池等别处的时间段），
    命中不到才回退全文首个时间段（个别公告正文没有该小节标题）。
    时间统一 YYYY-MM-DD HH:MM:SS；结束秒补 59（正文只有分钟精度，03:59 含到 03:59:59）。
    返回 {"start_time","end_time","start_ts","end_ts","marker"}；解析不到返回 {}。
    """
    text = ann_plain_text(content)
    if not text:
        return {}
    if isinstance(markers, str):
        markers = (markers,)
    mks = tuple(markers or ANN_DEFAULT_MARKERS)
    m = None
    hit_marker = ""
    for mk in mks:
        idx = text.find(mk)
        if idx < 0:
            continue
        mm = _ANN_TIME_RE.search(text[idx:idx + _ANN_TIME_HINT_WINDOW])
        if mm is not None:
            m = mm
            hit_marker = mk
            break
    if m is None:
        m = _ANN_TIME_RE.search(text)
    if m is None:
        return {}
    sy, smo, sd, sh, smi, ey, emo, ed, eh, emi = (int(x) for x in m.groups())
    return {
        "start_time": "%04d-%02d-%02d %02d:%02d:%02d" % (sy, smo, sd, sh, smi, 0),
        "end_time": "%04d-%02d-%02d %02d:%02d:%02d" % (ey, emo, ed, eh, emi, 59),
        "start_ts": _ann_ts(sy, smo, sd, sh, smi, 0),
        "end_ts": _ann_ts(ey, emo, ed, eh, emi, 59),
        "marker": hit_marker,
    }


def fetch_ann_activity_time(keyword: str, markers=None, timeout: int = 15) -> dict:
    """按标题关键词取当期公告正文里的真实起止时间（无需 Cookie）。

    markers 见 parse_ann_activity_time：幽境危战要传「紊乱爆发期」，
    否则会取到整体活动时间。
    同一活动多期公告并存时，取公告自身 start_time 最新的一条（即本期）。
    返回 {"ann_id","title","start_time","end_time","start_ts","end_ts","marker",
          "ann_start_time","ann_end_time"}；正文里没有时间段时 start/end 为 ""。
    请求失败、或当期没有标题包含关键词的公告时抛 RuntimeError。
    """
    kw = str(keyword or "").strip()
    if not kw:
        raise RuntimeError("未指定公告标题关键词")
    data = _ann_get_json(ANN_LIST_URL + "?" + ANN_QUERY, timeout=timeout)
    if data.get("retcode") != 0:
        raise RuntimeError("公告列表获取失败 retcode=%s %s"
                           % (data.get("retcode"), data.get("message")))
    cands = []
    for grp in ((data.get("data") or {}).get("list") or []):
        for a in (grp.get("list") or []):
            if kw in str(a.get("title") or "") and a.get("ann_id"):
                cands.append(a)
    if not cands:
        raise RuntimeError("当期没有标题包含「%s」的公告" % kw)
    cands.sort(key=lambda x: str(x.get("start_time") or ""), reverse=True)
    hit = cands[0]
    ann_id = str(hit.get("ann_id"))
    out = {
        "ann_id": ann_id,
        "title": str(hit.get("title") or ""),
        "start_time": "", "end_time": "", "start_ts": 0, "end_ts": 0,
        "marker": "",
        "ann_start_time": str(hit.get("start_time") or ""),
        "ann_end_time": str(hit.get("end_time") or ""),
    }
    # getAnnContent 会一次性下发全量正文（ann_id 参数并不能只取一条），本地按 id 过滤
    cdata = _ann_get_json(ANN_CONTENT_URL + "?" + ANN_QUERY, timeout=timeout)
    if cdata.get("retcode") == 0:
        for row in ((cdata.get("data") or {}).get("list") or []):
            if str(row.get("ann_id")) == ann_id:
                out.update(parse_ann_activity_time(row.get("content"),
                                                  markers=markers))
                break
    return out
