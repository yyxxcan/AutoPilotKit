# -*- coding: utf-8 -*-
"""
HTTP 直连签到库：米游币签到 + 原神游戏 luna 签到 + 每日任务查询 + 签到日历。

与 mihoyo_notes 共用同一套账号 Cookie 存储与设备指纹：
- 账号 Cookie：<data_dir>/accounts/<ltuid>.json（mihoyo_notes.NotesPoller 管理）
- 设备指纹：<data_dir>/accounts/.fp_<ltuid>.json（generate_fp 共用同一指纹文件）

基于参考实现 multi_core.py 抽取，保持接口逻辑原样可用：
- SALT_X6 / SALT_WEB / SALT_X4、get_ds_web / get_ds_x6 / get_ds_x4
- _bbs_headers / _luna_headers / _apihub_headers
- bbs_sign（米游币，gids=2）、genshin_sign（原神 luna，act_id 按区服）
- genshin_sign_info / genshin_sign_home / genshin_sign_calendar
- bbs_mission_list / bbs_mission_state / bbs_mission_merge（对齐 TG tus-mission.vue）

注意：
- 签到需 cookie 含 stoken（缺 stoken，接口返回 retcode=-100，需重新扫码登录）。
- 纯标准库（urllib），无第三方依赖。
"""
import calendar
import re
import hashlib
import json
import os
import random
import string
import string
import time
import urllib.error
import urllib.request
import uuid

from mihoyo_notes import (
    _cookie_str,
    generate_fp,
    get_game_uid,
    recognize_genshin_server,
)
import mihoyo_device as mdev

# ---------------- 常量（对齐多核参考实现） ----------------
SALT_X6 = "t0qEgfub6cvueAPgR5m9aQWWVciEer7v"     # 带 body 的 DS（bbs 签到）
SALT_WEB = "d9200c846b10886e8c874fc33c8f308b"    # 网页端三参数 DS（luna 签到）
SALT_X4 = "xV8v4Qu54lUKrEYFZkJhB8cuOh9Asafs"     # apihub 任务列表 DS（TG 默认 X4）
# luna 签到专用盐（对齐胡桃工具箱 HoyolabOptions.CNLK2）：Gen1 三参数 DS
SALT_LK2 = "sidQFEglajEz7FA0Aj7HQPV88zpf17SO"
VER_APP = "2.109.0"                                # 与 SALT 配套的 app_version
VER_TG = "2.119.0"                                 # TG 当前 app 版本（apihub），对齐 BTMuli/TeyvatGuide src/utils/bbs/TGBbs.ts
VER_CN = "2.95.1"                                  # 胡桃 HoyolabOptions.CNVersion（luna 通道 UA）
LUNA_ACT_ID = "e202311201442471"                   # 原神签到活动 ID

# luna（旧版 /event/luna/*，网页三参数 DS）
LUNA_URL_HOME = ("https://api-takumi.mihoyo.com/event/luna/home"
                 "?lang=zh-cn&act_id={act}")
LUNA_URL_INFO = ("https://api-takumi.mihoyo.com/event/luna/info"
                 "?lang=zh-cn&act_id={act}&region={region}&uid={uid}")
LUNA_URL_SIGN = "https://api-takumi.mihoyo.com/event/luna/sign"

# luna hk4e（新版 /event/luna/hk4e/*，X6 DS + x-rpc-signgame）
LUNA_HK4E_HOME = ("https://api-takumi.mihoyo.com/event/luna/hk4e/home"
                  "?lang=zh-cn&act_id={act}")
LUNA_HK4E_INFO = ("https://api-takumi.mihoyo.com/event/luna/hk4e/info"
                  "?lang=zh-cn&act_id={act}&region={region}&uid={uid}")
LUNA_HK4E_SIGN = "https://api-takumi.mihoyo.com/event/luna/hk4e/sign"

BBS_SIGN_URL = "https://bbs-api.miyoushe.com/apihub/app/api/signIn"
APIHUB_BASE = "https://bbs-api.miyoushe.com/apihub/"

UA_BBS = "okhttp/4.9.3"
UA_LUNA = ("Mozilla/5.0 (Linux; Android 12; Unspecified Device) "
           "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
           f"Chrome/103.0.5060.129 Mobile Safari/537.36 miHoYoBBS/{VER_APP}")
UA_APPHUB = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) miHoYoBBS/{VER_TG}"
# luna 通道 UA：对齐 TG TGBbs.ua（src/utils/bbs/TGBbs.ts BBS_UA_MOBILE）
UA_TG_LUNA = f"Mozilla/5.0 (Linux; Android 12) Mobile miHoYoBBS/{VER_TG}"

# 单进程内的每账号 device_id 缓存（缺失时生成，保持本轮请求一致，不写回磁盘）
_DEVICE_CACHE = {}


# ---------------- DS 签名 ----------------
def get_ds_gen1(salt: str = SALT_LK2) -> str:
    """Gen1 三参数 DS：md5(salt=&t=&r=)，r 为 6 位小写字母+数字。

    对齐胡桃 DataSignAlgorithm（version=Gen1，includeChars=true）。
    luna 签到（/event/luna/*）走此签名。
    """
    t = str(int(time.time()))
    r = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    s = hashlib.md5(f"salt={salt}&t={t}&r={r}".encode()).hexdigest()
    return f"{t},{r},{s}"


def get_ds_lk2() -> str:
    """luna 签到 DS：LK2 盐 + Gen1（对齐胡桃 HoyolabOptions.CNLK2）。"""
    return get_ds_gen1(SALT_LK2)


def get_ds_web():
    """网页端三参数 DS（旧版 luna 备用盐，Gen1）。"""
    return get_ds_gen1(SALT_WEB)


def get_ds_x6(body: str = "", query: str = "") -> str:
    """带 body/query 的四参数 DS（bbs 签到 / luna hk4e 用）。"""
    t = str(int(time.time()))
    r = str(random.randint(100001, 200000))
    s = hashlib.md5(
        f"salt={SALT_X6}&t={t}&r={r}&b={body}&q={query}".encode()).hexdigest()
    return f"{t},{r},{s}"


def get_ds_x4(query: str = "") -> str:
    """apihub 接口 DS：SALT_X4 四参数（GET 时 body 为空，query 参与签名）。"""
    t = str(int(time.time()))
    r = str(random.randint(100001, 200000))
    s = hashlib.md5(
        f"salt={SALT_X4}&t={t}&r={r}&b=&q={query}".encode()).hexdigest()
    return f"{t},{r},{s}"


# ---------------- 账号侧工具（与 mihoyo_notes 存储一致） ----------------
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


def _data_dir():
    """默认数据目录：%APPDATA%\\AutoPilotKit（与 mihoyo_notes 存储一致）。"""
    base = os.environ.get("APPDATA", "")
    if base:
        return _data_root(base)
    return ""


def _fp_file(data_dir: str, ltuid: str) -> str:
    return os.path.join(data_dir, "accounts", f".fp_{ltuid}.json")


def ensure_device(cookies: dict) -> str:
    """取账号 device_id：账号自带 → 本机设备身份（持久化，绝不重新随机）。

    旧实现在账号缺 device_id 时用 uuid4 现编一个且只缓存在内存里，进程重启就
    换新号 —— 服务端每次都当新设备，登录必弹「新设备验证」。现在统一取
    mihoyo_device 里落盘的本机身份，并把结果回写进 cookies，全链路一致。
    """
    device_id = str(cookies.get("device_id") or "").strip()
    if not device_id:
        device_id = mdev.device_id()
        if device_id:
            cookies["device_id"] = device_id
    return device_id


def account_fp(cookies: dict, data_dir: str = "") -> str:
    """账号设备指纹：账号自身指纹文件 → 本机指纹（mihoyo_device）→ 现场生成。

    顺序不能反：老账号的 .fp_<ltuid>.json 里已有历史指纹，直接沿用才不会被判
    新设备；没有历史文件的账号统一用本机指纹并镜像落盘。
    """
    ltuid = _ltuid_of(cookies)
    fp_file = _fp_file(data_dir or _data_dir(), ltuid)
    try:
        if os.path.exists(fp_file):
            with open(fp_file, "r", encoding="utf-8") as f:
                fp = (json.load(f) or {}).get("fp") or ""
            if fp:
                return str(fp)
    except Exception:
        pass
    fp = mdev.device_fp()
    if fp:
        try:
            os.makedirs(os.path.dirname(fp_file), exist_ok=True)
            with open(fp_file, "w", encoding="utf-8") as f:
                json.dump({"fp": fp}, f)
        except Exception:
            pass
        return fp
    return generate_fp(ensure_device(cookies), _cookie_str(cookies), fp_file)


def resolve_uid(cookies: dict, data_dir: str = "") -> str:
    """取账号原神 UID：优先 cookies 已存的 _game_uid，否则查绑定接口。"""
    uid = cookies.get("_game_uid") or ""
    if uid:
        return str(uid)
    device_id = ensure_device(cookies)
    fp = account_fp(cookies, data_dir)
    uid = get_game_uid(cookies, device_id, fp, _fp_file(data_dir or _data_dir(),
                                                        str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")))
    return str(uid)


# ---------------- 请求头 ----------------
def _bbs_headers(cookies: dict, device_id: str) -> dict:
    """米游币签到请求头（App 端 x-rpc-client_type=2，对齐 MihoyoBBSTools）。"""
    return {
        "DS": "",
        "cookie": _cookie_str(cookies),
        "x-rpc-client_type": "2",
        "x-rpc-app_version": VER_APP,
        "x-rpc-sys_version": mdev.device_os(),
        "x-rpc-channel": "miyousheluodi",
        "x-rpc-device_id": device_id,
        "x-rpc-device_name": mdev.device_name(),
        "x-rpc-device_model": mdev.device_model(),
        "x-rpc-device_fp": mdev.device_fp(),
        "x-rpc-h265_supported": "1",
        "Referer": "https://app.mihoyo.com",
        "x-rpc-verify_key": "bll8iq97cem8",
        "x-rpc-csm_source": "discussion",
        "Content-Type": "application/json; charset=UTF-8",
        "Host": "bbs-api.miyoushe.com",
        "Connection": "Keep-Alive",
        "Accept-Encoding": "gzip",
        "User-Agent": UA_BBS,
    }


def _ltuid_of(cookies: dict) -> str:
    return str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")


def _cookie_token_of(cookies: dict) -> str:
    """取可用 CookieToken：优先 v1（cookie_token），回退 v2（cookie_token_v2）。

    本项目的登录链路只落 cookie_token_v2，只认 v1 会把这类账号判成「缺
    CookieToken」；luna 通道实测接受 cookie_token_v2 直通（account_id + 该值）。
    """
    for _k in ("cookie_token", "cookie_token_v2"):
        _v = str(cookies.get(_k) or "").strip()
        if _v:
            return _v
    return ""


def _account_id_of(cookies: dict) -> str:
    """CookieToken 体系里的 account_id，缺省用 ltuid_v2/ltuid 兜底。"""
    return str(cookies.get("account_id")
               or cookies.get("ltuid_v2")
               or cookies.get("ltuid") or "")


# 占位名（登录瞬间还拿不到昵称时写入），显示时一律让位给真实昵称
_PLACEHOLDER_NAME_RE = re.compile(
    r"^(?:米游社|未命名)[·.\-]?\d{0,6}$|^未命名账号$|^手动Cookie$|^手动 Cookie$|^user_")


def display_name_of(cookies: dict) -> str:
    """账号显示名：真实昵称（_profile_name）优先，_display_name 为占位名时不采用。

    账号文件里 _display_name 常是登录瞬间的「未命名·尾号」，之后昵称线程
    只回写 _profile_name，签到日志若直接读 _display_name 就会一直显示占位名。
    """
    for _k in ("_profile_name", "_display_name", "_nickname"):
        _v = str(cookies.get(_k) or "").strip()
        if _v and not _PLACEHOLDER_NAME_RE.match(_v):
            return _v
    return ""


def has_cookie_token(cookies: dict) -> bool:
    """是否有 luna 签到所需的 CookieToken（account_id + cookie_token/v2）。

    对齐胡桃 CookieExtension.TryGetCookieToken：两者必须同时存在。
    """
    return bool(_account_id_of(cookies)) and bool(_cookie_token_of(cookies))


def _load_fp(cookies: dict, data_dir: str = "") -> str:
    """读取账号设备指纹（.fp_<ltuid>.json），缺失时按需生成（7 天有效）。"""
    ltuid = _ltuid_of(cookies)
    fp_file = _fp_file(data_dir or _data_dir(), ltuid)
    try:
        if os.path.exists(fp_file):
            with open(fp_file, "r", encoding="utf-8") as f:
                fp = (json.load(f) or {}).get("fp") or ""
            if fp:
                return str(fp)
    except Exception:
        pass
    try:
        return account_fp(cookies, data_dir)
    except Exception:
        return ""


def _luna_cookie_val(cookies: dict) -> str:
    """luna 的 CookieToken Cookie，对齐 TG getCookieTokenCookie（Beta v0.13.2）。

    账号凭据已是 V2 体系，必须用 V2 字段名发送：
    account_id_v2 + account_mid_v2(=mid) + cookie_token_v2，按字段名字典序拼接
    （TG transCookie，末尾带分号）。用 V1 名（account_id / cookie_token）承载
    V2 值会被服务端判为未登录，luna/sign 直接回 retcode=-100。
    """
    a2 = str(cookies.get("account_id_v2") or cookies.get("account_id") or "").strip()
    t2 = str(cookies.get("cookie_token_v2") or cookies.get("cookie_token") or "").strip()
    mid = str(cookies.get("mid") or cookies.get("account_mid_v2") or "").strip()
    if a2 and t2:
        kv = {"account_id_v2": a2, "cookie_token_v2": t2}
        if mid:
            kv["account_mid_v2"] = mid
        return "".join(f"{k}={kv[k]};" for k in sorted(kv))
    return "".join(f"{k}={cookies[k]};" for k in sorted(cookies)
                   if cookies[k] is not None and not str(k).startswith("_"))


def _luna_headers(cookies: dict, device_id: str, data_dir: str = "",
                  signgame: bool = True) -> dict:
    """luna 接口基础请求头（对齐 TG getLunaQueryHeaders：app UA + act 来源页）。

    与旧实现（Windows miHoYoBBS/{VER_CN} + V1 CookieToken）的差异：
      - Cookie 用 V2 CookieToken（见 _luna_cookie_val）；
      - UA 用 TG 的移动端 app UA（UA_TG_LUNA）；
      - referer 固定 https://act.mihoyo.com（活动站来源）；
      - 带 x-rpc-device_id / x-rpc-device_fp，以及 x-rpc-signgame: hk4e。
    """
    h = {
        "DS": "",
        "User-Agent": UA_TG_LUNA,
        "Accept": "application/json",
        "Referer": "https://act.mihoyo.com",
        "Cookie": _luna_cookie_val(cookies),
    }
    if device_id:
        h["x-rpc-device_id"] = device_id
    fp = _load_fp(cookies, data_dir)
    if fp:
        h["x-rpc-device_fp"] = fp
    if signgame:
        h["x-rpc-signgame"] = "hk4e"
    return h


def _luna_sign_headers(cookies: dict, device_id: str, body_text: str,
                       data_dir: str = "") -> dict:
    """luna/sign 请求头，严格对齐 TG lunaReq.lunaSign。

    与查询头的差异：DS 用 X6 盐四参数（b = 实际发送的 JSON body），
    并带 app 版本线与 client_type=2（TG 在 luna 通道把默认 5 覆盖成 2）。
    """
    h = _luna_headers(cookies, device_id, data_dir, signgame=True)
    h.update({
        "x-rpc-app_version": VER_TG,
        "x-rpc-client_type": "2",
        "x-requested-with": "com.mihoyo.hyperion",
        "Content-Type": "application/json; charset=utf-8",
        "DS": get_ds_x6(body_text),
    })
    return h


def _apihub_headers(cookies: dict, device_id: str, query: str = "",
                    data_dir: str = "") -> dict:
    """apihub 每日任务接口请求头（对齐 TG getRequestHeader：client_type=5、X4 DS）。"""
    headers = {
        "User-Agent": UA_APPHUB,
        "x-rpc-app_version": VER_TG,
        "x-rpc-client_type": "5",
        "x-requested-with": "com.mihoyo.hyperion",
        "Referer": "https://webstatic.mihoyo.com",
        "x-rpc-device_id": device_id,
        "x-rpc-device_fp": "",
        "DS": get_ds_x4(query),
        "Cookie": _cookie_str(cookies),
        "Accept": "application/json, text/plain, */*",
    }
    try:
        fp = account_fp(cookies, data_dir)
        if fp:
            headers["x-rpc-device_fp"] = fp
    except Exception:
        pass
    return headers


def _decode_body(resp) -> dict:
    """读响应体并解析 JSON：兼容 gzip / deflate（部分社区接口强制压缩，
    不处理会得到 "'utf-8' codec can't decode byte 0x8b" 的 -999 假错误）。
    """
    raw = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    try:
        if raw[:2] == b"\x1f\x8b" or "gzip" in enc:
            import gzip
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            import zlib
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    except Exception:                            # noqa: BLE001
        pass
    return json.loads(raw.decode("utf-8", "replace"))


def _post(url, body_text, headers, timeout=15) -> dict:
    try:
        req = urllib.request.Request(
            url, data=body_text.encode("utf-8") if isinstance(body_text, str) else body_text,
            headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _decode_body(resp)
    except urllib.error.HTTPError as e:
        return {"retcode": e.code, "message": f"HTTP {e.code}"}
    except Exception as e:
        return {"retcode": -999, "message": str(e)}


def _get(url, headers, timeout=15) -> dict:
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _decode_body(resp)
    except urllib.error.HTTPError as e:
        return {"retcode": e.code, "message": f"HTTP {e.code}"}
    except Exception as e:
        return {"retcode": -999, "message": str(e)}


# ---------------- 米游币签到 ----------------
def bbs_sign(cookies: dict, challenge: str = "") -> dict:
    """米游币签到（原神讨论区 gids=2，需 cookie 含 stoken）。

    返回 {retcode, message, points, already_signed, need_verify, raw}。
    retcode==-100 表示缺少 stoken / 登录失效，需重新扫码登录。
    need_verify=True 表示撞上风控（1034）：对齐 TG miscReq.challenge，需先过验证拿到
    challenge，再带 x-rpc-challenge 头重试。
    """
    # signIn 属高权限接口：cookie 必须有 stoken/stoken_v2；ltoken 体系（ltoken_v2 等）
    # 只能读 record 类接口，拿它硬发请求只会换回 -100，先提前判死并说清原因。
    if not (str(cookies.get("stoken") or "").strip()
            or str(cookies.get("stoken_v2") or "").strip()):
        return {"retcode": -100, "message": "缺少 stoken，米游币签到需重新登录",
                "points": None, "already_signed": False, "need_verify": False,
                "raw": {"retcode": -100, "message": "缺少 stoken"}}
    device_id = ensure_device(cookies)
    body = json.dumps({"gids": "2"})
    headers = _bbs_headers(cookies, device_id)
    headers["DS"] = get_ds_x6(body)
    if challenge:
        headers["x-rpc-challenge"] = str(challenge)
    data = _post(BBS_SIGN_URL, body, headers)
    info = data.get("data") or {}
    msg = data.get("message") or ""
    rc = data.get("retcode")
    already = ("已经签到" in msg or "已签到" in msg or rc == -5003)
    # 1034 = 风控校验失败；此时只有换取 challenge 后重试才有意义，硬刷只会越来越严
    need_verify = bool(rc == 1034) or ("验证" in msg and not already)
    # 打卡恒 -100 且 stoken 位与 cookie_token_v2 同值：这是 exchange 用 type=4 换出的票
    # 冒充 stoken（服务端 signIn 不认），不是"没登录"，必须重新登录才有真 stoken。
    if (rc == -100 and str(cookies.get("stoken") or "").strip()
            and str(cookies.get("stoken")) == str(cookies.get("cookie_token_v2") or "")):
        msg = (msg or "") + ("（当前 stoken 与 cookie_token_v2 同值，是 exchange 换出的 "
                             "type=4 票，signIn 不认，需重新登录补齐真 stoken）")
    return {
        "retcode": rc,
        "message": msg,
        "points": info.get("points"),
        "already_signed": already,
        "need_verify": need_verify,
        "raw": data,
    }


# ---------------- 原神游戏 luna 签到 ----------------
# ---------------- 风控（极验 gt / challenge 重放） ----------------
RISK_RETRY_MAX = 3               # 限流（HTTP 429）最大重试次数
# 风控（人机验证）最大重试次数：对齐 TG 的一次性 challenge 重放——
# 验证通过后重发一次，仍未过就如实上报交人工处理，不再循环弹窗打扰用户。
RISK_VERIFY_MAX = 1
RISK_SLEEP_RANGE = (6, 15)       # 验证通过后重试前的随机等待秒数
RATE_LIMIT_SLEEP = 10            # HTTP 429 限流等待秒数


def risk_headers(challenge: str, validate: str = "") -> dict:
    """构造风控重发请求头。

    验证通过后用这三个头重放签到请求；x-rpc-seccode 固定格式 `{validate}|jordan`。
    走极验通道（verifyVerification 换 challenge）时只有 challenge、没有 validate，
    此时只发 x-rpc-challenge —— 空 validate / `|jordan` 会被服务端判参数非法。
    """
    v = (validate or "").strip()
    heads = {"x-rpc-challenge": challenge or ""}
    if v:
        heads["x-rpc-validate"] = v
        heads["x-rpc-seccode"] = f"{v}|jordan"
    return heads


# ---------------- 极验通道（对齐 TG miscReq：createVerification / verifyVerification） --------
# TG（BTMuli/TeyvatGuide src/request/miscReq.ts + getRequestHeader.ts）的处理链：
#   1) createVerification：GET misc/api/createVerification?is_high=true，
#      K2 双参数 DS（isSign=true）+ x-rpc-client_type=2 + App 凭据（stoken 四件套）；
#      data 回 gt/challenge（极验 v3），或 gt/risk_type（极验 v4，没有 challenge）；
#   2) 前端内嵌极验 SDK 出滑块（v3 用 gt.0.4.9.js，v4 用 gt4.js），成功后 getValidate()；
#   3) verifyVerification：POST misc/api/verifyVerification，body 即 getValidate() 结果，
#      K2 四参数 DS（isSign=false）；data.challenge 就是服务端认可的一次性挑战票；
#   4) 用该 challenge 作 x-rpc-challenge 重发签到请求（apiHubReq.signIn / luna 签到）。
# 全程不打开任何网页活动页：2023 年那个网页签到页与 app 端 1034 风控毫无关系。
MISC_API_BASE = "https://bbs-api.miyoushe.com/misc/api/"
CREATE_VERIFICATION_URL = MISC_API_BASE + "createVerification"
VERIFY_VERIFICATION_URL = MISC_API_BASE + "verifyVerification"


def _app_sign_cookie(cookies: dict) -> str:
    """K2 签名用的 App 凭据（对齐 TG getAppSignCookie：stuid/stoken/mid/ltuid_v2）。

    极验接口认 App 登录态；只给 ltoken 体系（CookieToken V2）会被判未登录，
    因此优先拼 stoken 四件套并保证 stuid == ltuid_v2，缺字段才回退全量 cookie。
    """
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "").strip()
    stoken = str(cookies.get("stoken_v2") or cookies.get("stoken") or "").strip()
    mid = str(cookies.get("mid") or cookies.get("stuid") or "").strip()
    if not (ltuid and stoken and mid):
        return _cookie_str(cookies)
    kv = {"ltuid_v2": ltuid, "stuid": ltuid, "stoken": stoken, "mid": mid}
    return "".join(f"{k}={kv[k]};" for k in sorted(kv))


def _misc_headers(cookies: dict, device_id: str, ds: str) -> dict:
    """极验接口请求头：K2 DS + App 凭据 + client_type=2（对齐 TG miscReq）。"""
    heads = _bbs_task_headers(cookies, device_id, ds)
    heads["cookie"] = _app_sign_cookie(cookies)
    return heads


def create_verification(cookies: dict, log_func=None) -> dict:
    """创建极验验证，返回 {"ok","gt","challenge","risk_type","use_v4",...}。

    v3 场景带 challenge，交给 initGeetest；v4 场景只有 gt(=captcha_id) + risk_type，
    交给 initGeetest4。两种都由 webview_checkin.open_geetest 处理。
    """
    device_id = ensure_device(cookies)
    query = "is_high=true"
    url = CREATE_VERIFICATION_URL + "?" + query
    data = _get(url, _misc_headers(cookies, device_id, get_ds_k2()))
    if data.get("retcode") != 0:
        # 退一步：X4 四参数 + 全量 cookie（账号缺 stoken 四件套时仍可拿到 gt）
        data = _get(url, {**_bbs_headers(cookies, device_id),
                          "DS": get_ds_x4(query)})
    info = data.get("data") if isinstance(data.get("data"), dict) else {}
    gt = str(info.get("gt") or "")
    challenge = str(info.get("challenge") or "")
    risk_type = str(info.get("risk_type") or "")
    retcode = data.get("retcode")
    ok = bool(retcode == 0 and gt)
    message = "" if ok else (data.get("message") or f"retcode={retcode}")
    if log_func and not ok:
        try:
            log_func(f"[极验] 创建验证失败：{message}")
        except Exception:
            pass
    return {"ok": ok, "gt": gt, "challenge": challenge, "risk_type": risk_type,
            # 没有 challenge 就是 v4（只用 captcha_id + risk_type 拉起）
            "use_v4": bool(info.get("use_v4")) or (not challenge and bool(gt)),
            "new_captcha": info.get("new_captcha"), "retcode": retcode,
            "message": message, "data": info}


def verify_verification(cookies: dict, gt_result, log_func=None) -> dict:
    """校验极验滑块结果，返回服务端下发的 challenge（重发签到用的一次性票）。"""
    device_id = ensure_device(cookies)
    try:
        body = json.dumps(dict(gt_result or {}), ensure_ascii=False,
                          separators=(",", ":"))
    except Exception as e:
        return {"ok": False, "challenge": "", "retcode": -1,
                "message": f"极验结果无法序列化：{e}", "data": {}}
    data = _post(VERIFY_VERIFICATION_URL, body,
                 _misc_headers(cookies, device_id, get_ds_k2_4(body)))
    if data.get("retcode") != 0:
        # 退一步：双参数 isSign 版（部分网关接受这一版 DS）
        data = _post(VERIFY_VERIFICATION_URL, body,
                     _misc_headers(cookies, device_id, get_ds_k2()))
    info = data.get("data") if isinstance(data.get("data"), dict) else {}
    challenge = str(info.get("challenge") or "")
    retcode = data.get("retcode")
    ok = bool(retcode == 0 and challenge)
    message = "" if ok else (data.get("message") or f"retcode={retcode}")
    if log_func and not ok:
        try:
            log_func(f"[极验] 校验验证失败：{message}")
        except Exception:
            pass
    return {"ok": ok, "challenge": challenge, "retcode": retcode,
            "message": message, "data": info}


def get_geetest_challenge(cookies: dict, ui_solver, log_func=None) -> str:
    """对齐 TG miscReq.challenge：创建验证 → 内嵌滑块 → 校验，返回 challenge。

    ui_solver(create_data) 负责把滑块窗口摆出来并取回极验 getValidate() 结果
    （dict）；返回 None/空表示用户取消或超时。任一环节失败返回 ""，
    调用方按「风控未通过」处理，绝不伪造成功。
    """
    def _log(msg):
        if log_func:
            try:
                log_func(msg)
            except Exception:
                pass

    created = create_verification(cookies, log_func=log_func)
    if not created.get("ok"):
        return ""
    if not callable(ui_solver):
        _log("[极验] 没有可用的滑块窗口，无法完成验证")
        return ""
    try:
        gt_result = ui_solver(created)
    except Exception as e:
        _log(f"[极验] 滑块窗口异常：{e}")
        return ""
    if not gt_result:
        _log("[极验] 未获得滑块验证结果（已取消或超时）")
        return ""
    checked = verify_verification(cookies, gt_result, log_func=log_func)
    return checked.get("challenge") or ""


def _parse_sign_resp(data: dict) -> dict:
    """解析 luna/sign 响应（语义对齐 MihoyoBBSTools gamecheckin.py）。

    retcode=0 且 data.success=0 → 签到成功；
    retcode=0 且 data.success=1 → 需过人机验证（data 内带 gt/challenge）；
    retcode=-5003 → 今日已签；-100 → Cookie 失效；-352 → 风控验证失败；
    HTTP 429 → 限流。旧实现把 success=1 当成功，会把「待验证」误报为已签到。
    """
    info = data.get("data") or {}
    if not isinstance(info, dict):
        info = {}
    retcode = data.get("retcode")
    msg = data.get("message") or ""
    success = info.get("success")
    try:
        success_num = int(success)
    except (TypeError, ValueError):
        success_num = None
    gt = info.get("gt") or ""
    challenge = info.get("challenge") or ""
    need_verify = bool(gt and challenge) or (
        retcode == 0 and success_num == 1)
    return {
        "retcode": retcode,
        "message": msg,
        "success": success,
        "code": info.get("code"),
        "risk_code": info.get("risk_code"),
        "is_signed": retcode == 0 and not need_verify,
        "already_signed": (retcode == -5003 or "已经签到" in msg
                           or "已签到" in msg),
        "need_verify": need_verify,
        "gt": gt,
        "challenge": challenge,
        "risk": need_verify or retcode == -352 or bool(info.get("is_risk")),
        "rate_limited": retcode == 429,
        "raw": data,
    }


def refresh_cookie_token_v2(cookies: dict, data_dir: str = "",
                            log_func=None, persist: bool = True) -> str:
    """用 stoken 续签 cookie_token_v2（对齐 TG getCookieTokenBySToken）。

    CookieToken（type=4 票）有效期短，stoken（type=1 源票）长期有效；
    过期后 luna 全系接口（info 与 sign）统一返回 retcode=-100「请登录后重试」。
    这里现场换一张新票：成功则写回 cookies 并按需落盘账号文件，返回新票；
    失败返回空串（不抛异常，交给上层报错）。
    """
    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    stoken = str(cookies.get("stoken") or cookies.get("stoken_v2") or "").strip()
    mid = str(cookies.get("mid") or cookies.get("account_mid_v2")
              or cookies.get("stuid") or "").strip()
    if not (stoken and mid):
        _log("[米游社签到] CookieToken 续签跳过：缺少 stoken 或 mid")
        return ""
    try:
        from mihoyo_login import exchange_token_by_stoken, TOKEN_TYPE_COOKIE
        rc, msg, tok = exchange_token_by_stoken(
            stoken, mid, TOKEN_TYPE_COOKIE, cookies.get("device_id") or "")
    except Exception as e:
        _log(f"[米游社签到] CookieToken 续签异常：{e}")
        return ""
    if rc != 0 or not tok:
        _log(f"[米游社签到] CookieToken 续签失败（retcode={rc} {msg}）")
        return ""
    cookies["cookie_token_v2"] = tok
    # 兼容只认 v1 键的旧通道
    cookies["cookie_token"] = tok
    _log("[米游社签到] CookieToken 已用 stoken 续签")
    if persist:
        path = os.path.join(data_dir or _data_dir(), "accounts",
                            f"{cookies.get('ltuid_v2') or mid}.json")
        if os.path.isfile(path):
            try:
                import mihoyo_notes
                mihoyo_notes.save_account_json(path, dict(cookies))
                _log("[米游社签到] 新 CookieToken 已写回账号文件")
            except Exception as e:
                _log(f"[米游社签到] CookieToken 写回账号文件失败：{e}")
    return tok


# ==================== ltoken_v2 校验与续签（对齐 TG passportReq.lToken）====================
# TG 的做法：不主动定时刷票，而是在用之前先 verifyLtoken 校验 ltoken_v2 是否有效，
# 失效才用 stoken 换一张新票（tc-userBadge.refreshUser）。米游社社区/米游币链路吃的
# 正是 ltoken_v2，所以这里照抄同一套：校验 → 失效才换 → 换完写回账号文件。
VERIFY_LTOKEN_URL = ("https://passport-api-v4.mihoyo.com/account/"
                     "ma-cn-session/web/verifyLtoken")


def _web_cookie_val(cookies: dict) -> str:
    """verifyLtoken 用的网页端 Cookie 串（TG：ltoken_v2 + ltuid_v2 + ltmid_v2）。"""
    mid = str(cookies.get("mid") or cookies.get("account_mid_v2")
              or cookies.get("ltmid_v2") or "").strip()
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "").strip()
    lt = str(cookies.get("ltoken_v2") or cookies.get("ltoken") or "").strip()
    parts = []
    if ltuid:
        parts.append(f"ltuid_v2={ltuid}")
    if lt:
        parts.append(f"ltoken_v2={lt}")
    if mid:
        parts.append(f"ltmid_v2={mid}")
    return "; ".join(parts)


def verify_ltoken(cookies: dict, data_dir: str = "") -> dict:
    """校验 ltoken_v2 是否有效（对齐 TG passportReq.lToken.verify）。

    POST passport-api-v4 .../ma-cn-session/web/verifyLtoken，
    X4 盐 + client_type=5，body={"ltoken": ltoken_v2}。
    返回 {"ok","retcode","message","mid","unknown"}：
      ok=True  retcode=0，登录态有效；
      ok=False unknown=True 表示网络/解析异常，结论未知（此时不要贸然换票）；
      ok=False unknown=False 表示服务端明确判定无效。
    """
    lt = str(cookies.get("ltoken_v2") or cookies.get("ltoken") or "").strip()
    if not lt:
        return {"ok": False, "retcode": -1, "message": "缺少 ltoken_v2",
                "mid": "", "unknown": False}
    device_id = ensure_device(cookies)
    body = json.dumps({"ltoken": lt}, ensure_ascii=False, separators=(",", ":"))
    t = str(int(time.time()))
    r = str(random.randint(100001, 200000))
    sign = hashlib.md5(
        f"salt={SALT_X4}&t={t}&r={r}&b={body}&q=".encode()).hexdigest()
    headers = {
        "DS": f"{t},{r},{sign}",
        "User-Agent": UA_APPHUB,
        "Accept": "application/json",
        "Content-Type": "application/json; charset=utf-8",
        "x-rpc-app_version": VER_TG,
        "x-rpc-client_type": "5",
        "x-rpc-app_id": "bll8iq97cem8",
        "x-rpc-device_id": device_id,
        "Referer": "https://user.miyoushe.com/",
        "Origin": "https://user.miyoushe.com",
        "Cookie": _web_cookie_val(cookies),
    }
    fp = _load_fp(cookies, data_dir)
    if fp:
        headers["x-rpc-device_fp"] = fp
    try:
        req = urllib.request.Request(VERIFY_LTOKEN_URL, method="POST",
                                     data=body.encode("utf-8"), headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore") or "{}")
    except Exception as e:
        return {"ok": False, "retcode": -999, "message": f"校验请求异常：{e}",
                "mid": "", "unknown": True}
    rc = data.get("retcode")
    mid = ""
    _d = data.get("data")
    if isinstance(_d, dict):
        mid = str(_d.get("mid") or "")
    return {"ok": rc == 0, "retcode": rc,
            "message": data.get("message") or "", "mid": mid, "unknown": False}


def ensure_ltoken(cookies: dict, data_dir: str = "", log_func=None,
                  persist: bool = True, force: bool = False) -> dict:
    """确保 ltoken_v2 可用：先校验，失效才用 stoken 换新票（TG 同款策略）。

    force=True 时跳过校验直接换票（手动刷新入口用）。
    返回 {"ok","action","cookies","retcode","message"}，
    action ∈ valid / renewed / unknown / failed。
    """
    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    lt = str(cookies.get("ltoken_v2") or cookies.get("ltoken") or "").strip()
    if lt and not force:
        vr = verify_ltoken(cookies, data_dir)
        if vr.get("ok"):
            _log("[米游社签到] LToken 校验通过（无需刷新）")
            return {"ok": True, "action": "valid", "cookies": cookies,
                    "retcode": vr.get("retcode", 0), "message": ""}
        if vr.get("unknown"):
            _log(f"[米游社签到] LToken 校验结论未知：{vr.get('message')}")
            return {"ok": False, "action": "unknown", "cookies": cookies,
                    "retcode": vr.get("retcode"), "message": vr.get("message") or ""}
        _log(f"[米游社签到] LToken 已失效（retcode={vr.get('retcode')} "
             f"{vr.get('message')}），尝试用 stoken 换新票")
    # 换票：passport exchange(dst=2) 为主，api-takumi getLTokenBySToken 兜底
    stoken = str(cookies.get("stoken") or cookies.get("stoken_v2") or "").strip()
    mid = str(cookies.get("mid") or cookies.get("account_mid_v2")
              or cookies.get("ltmid_v2") or cookies.get("stuid") or "").strip()
    new_tok = ""
    reason = ""
    if stoken and mid:
        try:
            from mihoyo_login import exchange_token_by_stoken, TOKEN_TYPE_LTOKEN
            rc, msg, tok = exchange_token_by_stoken(
                stoken, mid, TOKEN_TYPE_LTOKEN, cookies.get("device_id") or "")
            if rc == 0 and tok:
                new_tok = tok
            else:
                reason = f"exchange retcode={rc} {msg}"
        except Exception as e:
            reason = f"exchange 异常：{e}"
    else:
        reason = "缺少 stoken 或 mid"
    if not new_tok:
        try:
            from mihoyo_login import fetch_ltoken_by_stoken
            r = fetch_ltoken_by_stoken(cookies)
            if r.get("ok"):
                new_tok = r.get("ltoken") or ""
            else:
                reason = reason or str(r.get("reason") or "换票失败")
        except Exception as e:
            reason = f"{reason}；兜底换票异常：{e}" if reason else f"兜底换票异常：{e}"
    if not new_tok:
        _log(f"[米游社签到] LToken 换票失败：{reason}（stoken 可能已失效，需重新登录）")
        return {"ok": False, "action": "failed", "cookies": cookies,
                "retcode": -100, "message": reason}
    out = dict(cookies)
    out["ltoken_v2"] = new_tok
    out["ltoken"] = new_tok
    cookies["ltoken_v2"] = new_tok
    cookies["ltoken"] = new_tok
    _log("[米游社签到] LToken 已用 stoken 换新")
    if persist:
        ltuid = str(out.get("ltuid_v2") or out.get("ltuid") or mid)
        path = os.path.join(data_dir or _data_dir(), "accounts", f"{ltuid}.json")
        if os.path.isfile(path):
            try:
                import mihoyo_notes
                mihoyo_notes.save_account_json(path, dict(out))
                _log("[米游社签到] 新 LToken 已写回账号文件")
            except Exception as e:
                _log(f"[米游社签到] 新 LToken 写回账号文件失败：{e}")
    return {"ok": True, "action": "renewed", "cookies": out,
            "retcode": 0, "message": ""}


def genshin_sign(cookies: dict, uid: str, use_hk4e: bool = False,
                 data_dir: str = "", risk: dict = None,
                 renew: bool = True, log_func=None) -> dict:
    """原神游戏签到（act_id 按游戏区服），单次请求。

    主通道对齐 TG lunaReq.lunaSign：POST /event/luna/sign，
      - DS = X6 盐四参数（b = JSON body），不是 LK2/网页的三参数 DS；
      - Cookie = V2 CookieToken（account_id_v2 + account_mid_v2 + cookie_token_v2）；
      - 头带 x-rpc-app_version / x-rpc-client_type=2 / x-requested-with /
        referer=act.mihoyo.com / x-rpc-signgame=hk4e；
      - body 带 lang=zh-cn（顺序与 TG 一致，决定 DS 的 b）。
    旧实现（LK2/WEB 三参数 DS + V1 CookieToken 名）会让服务端判为未登录，
    luna/sign 恒回 retcode=-100；因此仅作兜底，且仅在主通道给出
    「无明确答复」的 retcode 时重试。
    use_hk4e=True 走旧 /event/luna/hk4e/sign 通道兼容。
    risk={"challenge":..., "validate":...} 用于验证通过后重放请求。
    """
    device_id = ensure_device(cookies)
    region = recognize_genshin_server(uid)
    body = {"lang": "zh-cn", "act_id": LUNA_ACT_ID,
            "region": region, "uid": str(uid)}
    raw = json.dumps(body, ensure_ascii=False)
    extra = risk_headers(risk.get("challenge", ""), risk.get("validate", "")) if risk else {}
    if use_hk4e:
        headers = _luna_sign_headers(cookies, device_id, raw, data_dir)
        headers.update(extra)
        data = _post(LUNA_HK4E_SIGN, raw, headers)
    else:
        # 主通道：TG 方案（X6 + body 签名 + V2 CookieToken）
        headers = _luna_sign_headers(cookies, device_id, raw, data_dir)
        headers.update(extra)
        data = _post(LUNA_URL_SIGN, raw, headers)
        # 兜底：旧胡桃方案（LK2 → WEB 三参数 DS + V1 CookieToken），
        # 仅在主通道没有给出明确答复（0/-5003/-352/429）时才多试两次
        if data.get("retcode") not in (0, -5003, -352, 429):
            for ds_getter in (get_ds_lk2, get_ds_web):
                headers = _luna_headers(cookies, device_id, data_dir)
                headers.update(extra)
                headers["DS"] = ds_getter()
                data = _post(LUNA_URL_SIGN, raw, headers)
                if data.get("retcode") in (0, -5003, -352, 429):
                    break
    # -100 = 登录态失效。CookieToken（type=4）会单独过期，此时 stoken 往往仍有效，
    # 续签一张新票再重试一次，而不是直接判定「需重新扫码登录」。
    renewed = False
    if renew and data.get("retcode") == -100:
        if refresh_cookie_token_v2(cookies, data_dir, log_func=log_func):
            renewed = True
            url = LUNA_HK4E_SIGN if use_hk4e else LUNA_URL_SIGN
            headers = _luna_sign_headers(cookies, device_id, raw, data_dir)
            headers.update(extra)
            data = _post(url, raw, headers)
    out = _parse_sign_resp(data)
    out["uid"] = str(uid)
    out["region"] = region
    if renewed:
        out["renewed"] = True
    return out


def genshin_sign_auto(cookies: dict, uid: str, use_hk4e: bool = False,
                      data_dir: str = "", risk_solver=None,
                      retries: int = RISK_RETRY_MAX,
                      verify_retries: int = RISK_VERIFY_MAX,
                      log_func=None) -> dict:
    """带风控处理的签到（对齐 TG：一次 challenge 重放，失败即止）。

    风控（人机验证）最多重放 verify_retries 次（默认 1，即验证成功后只重发一次，
    仍未过就如实返回 need_verify），避免连续弹窗；限流（429）另算，最多 retries 次。

    risk_solver(gt, challenge) 返回下列任一形式即为验证成功：
      - str: validate
      - (validate, challenge) 或 (validate,)（challenge 可能被求解器更新）
      - dict: {"validate":..., "challenge":...}
    返回 None/空表示求解失败。未提供 risk_solver 时遇到风控直接返回
    need_verify=True，由调用方提示人工处理（不做任何绕过尝试）。
    """
    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    risk = None
    attempt = 0
    verify_attempt = 0
    last = None
    while True:
        try:
            res = genshin_sign(cookies, uid, use_hk4e=use_hk4e,
                               data_dir=data_dir, risk=risk,
                               log_func=log_func)
        except Exception as e:
            return {"retcode": -999, "message": str(e), "need_verify": False,
                    "is_signed": False, "already_signed": False,
                    "risk": False, "uid": str(uid)}
        last = res
        if res.get("rate_limited"):
            if attempt >= retries:
                return res
            attempt += 1
            _log(f"[米游社签到] 命中限流（429），{RATE_LIMIT_SLEEP} 秒后重试 "
                 f"({attempt}/{retries})")
            time.sleep(RATE_LIMIT_SLEEP)
            continue
        if not res.get("need_verify"):
            return res
        if verify_attempt >= verify_retries:
            _log(f"[米游社签到] 人机验证重试已达上限 {verify_retries} 次，"
                 f"放弃本轮（不再重复求解）")
            return res
        if not risk_solver:
            _log("[米游社签到] 签到需要人机验证（gt/challenge 已返回），"
                 "未配置验证求解器，交由人工处理")
            return res
        gt, challenge = res.get("gt") or "", res.get("challenge") or ""
        _log(f"[米游社签到] 触发人机验证，开始求解验证码（标识 {gt[:8]}）…")
        try:
            solved = risk_solver(gt, challenge)
        except Exception as e:
            _log(f"[米游社签到] 验证求解异常：{e}")
            return res
        if not solved:
            _log("[米游社签到] 验证求解失败，放弃本轮")
            return res
        if isinstance(solved, str):
            validate, new_challenge = solved, challenge
        elif isinstance(solved, dict):
            validate = solved.get("validate") or ""
            new_challenge = solved.get("challenge") or challenge
        elif isinstance(solved, (tuple, list)) and solved:
            validate = solved[0]
            new_challenge = solved[1] if len(solved) > 1 else challenge
        else:
            _log("[米游社签到] 求解器返回值格式不支持")
            return res
        if not validate:
            _log("[米游社签到] 求解器未返回 validate，放弃本轮")
            return res
        risk = {"validate": validate, "challenge": new_challenge}
        verify_attempt += 1
        wait = random.randint(*RISK_SLEEP_RANGE)
        _log(f"[米游社签到] 验证已通过，{wait} 秒后重新签到"
             f"（第 {verify_attempt}/{verify_retries} 次）")
        time.sleep(wait)


def _dig(obj, path: str):
    """按 "a.b.c" 逐层取值，取不到返回 None。"""
    cur = obj
    for key in str(path).split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def make_http_risk_solver(url: str, token: str = "", timeout: int = 60,
                          extra: dict = None, field_map: dict = None,
                          log_func=None):
    """通用打码接口求解器工厂，返回值可直接传给 genshin_sign_auto(risk_solver=)。

    约定协议：POST JSON {"gt":..., "challenge":...}（token 非空时附 "token" 字段，
    extra 合并进请求体），响应 JSON 至少含 validate；若平台换发了新 challenge，
    用 field_map 指定字段路径（支持 "data.validate" 这类嵌套写法）。
    默认 field_map={"validate": "validate", "challenge": "challenge"}。
    求解失败（网络异常/字段缺失）返回 None，由 genshin_sign_auto 如实上报，
    不做任何绕过或伪造 validate。
    """
    fm = {"validate": "validate", "challenge": "challenge"}
    if field_map:
        fm.update(field_map)
    body_extra = dict(extra or {})

    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    def _solver(gt: str, challenge: str):
        payload = {"gt": gt, "challenge": challenge}
        if token:
            payload["token"] = token
        payload.update(body_extra)
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=raw, method="POST")
        req.add_header("Content-Type", "application/json;charset=UTF-8")
        req.add_header("User-Agent",
                       f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) miHoYoBBS/{VER_CN}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
        except Exception as e:
            _log(f"[米游社签到] 打码接口请求失败：{e}")
            return None
        try:
            data = json.loads(text)
        except Exception:
            _log(f"[米游社签到] 打码接口返回非 JSON：{text[:120]}")
            return None
        validate = _dig(data, fm["validate"])
        challenge_out = _dig(data, fm["challenge"]) or challenge
        if not validate:
            _log(f"[米游社签到] 打码接口未返回 validate：{text[:160]}")
            return None
        return {"validate": str(validate), "challenge": str(challenge_out)}

    return _solver


def genshin_sign_info(cookies: dict, uid: str, use_hk4e: bool = False,
                      data_dir: str = "") -> dict:
    """查询原神当日签到状态。

    返回 {retcode, message, is_sign, total, first_bind}；is_sign=False 表示今日未签到。
    DS 与端点保持一致（旧实现是 hk4e 端点配 web 盐，签名与通道对不上）。
    """
    device_id = ensure_device(cookies)
    region = recognize_genshin_server(uid)
    headers = _luna_headers(cookies, device_id, data_dir)
    if use_hk4e:
        headers["DS"] = get_ds_x6("", "")
        url = LUNA_HK4E_INFO.format(act=LUNA_ACT_ID, region=region, uid=uid)
    else:
        headers["DS"] = get_ds_lk2()
        url = LUNA_URL_INFO.format(act=LUNA_ACT_ID, region=region, uid=uid)
    data = _get(url, headers)
    d = data.get("data") or {}
    if not isinstance(d, dict):
        d = {}
    return {
        "retcode": data.get("retcode"),
        "message": data.get("message"),
        "is_sign": d.get("is_sign"),
        "total": d.get("total_sign_day"),
        "first_bind": d.get("first_bind", False),
        "raw": d,
    }


def genshin_sign_home(cookies: dict, use_hk4e: bool = False,
                      data_dir: str = "") -> dict:
    """原神签到月历/奖励（luna home）。

    对齐胡桃 GetRewardAsync：home **不带 DS**，只带 CookieToken + 指纹 + signgame。
    返回 {retcode, message, month, awards, resign, extra}；resign=True 表示今日已签。
    """
    device_id = ensure_device(cookies)
    headers = _luna_headers(cookies, device_id, data_dir)
    url = (LUNA_HK4E_HOME if use_hk4e else LUNA_URL_HOME).format(act=LUNA_ACT_ID)
    data = _get(url, headers)
    d = data.get("data") or {}
    if not isinstance(d, dict):
        d = {}
    extra = d.get("short_extra_award") or {}
    return {
        "retcode": data.get("retcode"),
        "message": data.get("message"),
        "month": d.get("month"),
        "awards": d.get("awards") or [],
        "resign": d.get("resign", False),
        "extra": {
            "has": extra.get("has_extra_award", False),
            "start": extra.get("start_time"),
            "end": extra.get("end_time"),
            "list": extra.get("list") or [],
        },
        "raw": d,
    }


def genshin_sign_calendar(cookies: dict, uid: str, data_dir: str = "") -> dict:
    """签到日历：近一个月每日是否已签（供日历展示）。

    返回 {month, year, is_sign_today, total_sign_day, days, source}：
    - days: {1..当月天数: bool}，True 表示该日已签到；
    - source: "resign_list"（接口返回已签日期列表） 或 "approximate"（基于累计
      签到天数推算，仅当接口未提供明细时使用） 或 "none"（无法获取）。
    不编造接口未返回的数据：当接口无已签日期列表时，days 保留全 False 并在
    source 中如实标注，由调用方决定是否展示。
    """
    home = genshin_sign_home(cookies, data_dir=data_dir)
    info = genshin_sign_info(cookies, uid, data_dir=data_dir)
    now = time.localtime()
    year, month = now.tm_year, now.tm_mon
    ndays = calendar.monthrange(year, month)[1]
    days = {d: False for d in range(1, ndays + 1)}
    source = "none"

    raw = home.get("raw") or {}
    for key in ("resign_list", "sign_days", "signed_days", "days"):
        v = raw.get(key)
        if isinstance(v, (list, tuple)) and v:
            source = "resign_list"
            for item in v:
                if isinstance(item, dict):
                    item = item.get("date") or item.get("day") or ""
                s = str(item)
                if s.isdigit():
                    d = int(s)
                    if 1 <= d <= 31:
                        days[d] = True
            break

    if source == "none":
        total = info.get("total")
        source = "none"
        # 活动累计签到天数可能跨月，仅在能对应本月时可给出近似标记
        if isinstance(total, (int, float)) and total > 0:
            source = "approximate"

    # home.resign 在未登录/非活动期也会返回 True（实测），不能作为「今日已签」依据；
    # 仅当 info 接口真正成功时才判定，否则返回 None 表示未知。
    if info.get("retcode") == 0 and info.get("is_sign") is not None:
        is_sign_today = bool(info.get("is_sign"))
    else:
        is_sign_today = None

    return {
        "year": year,
        "month": month,
        "is_sign_today": is_sign_today,
        "total_sign_day": info.get("total"),
        "days": days,
        "source": source,
        "awards": home.get("awards") or [],
    }


# ---------------- 米游币每日任务 ----------------
def bbs_mission_list(cookies: dict, data_dir: str = "") -> dict:
    """米游币每日任务列表（getMissions?point_sn=myb）。

    返回 {retcode, message, missions: [{id, key, name, desc, threshold, points, hint}]}。
    """
    device_id = ensure_device(cookies)
    headers = _apihub_headers(cookies, device_id, "point_sn=myb", data_dir)
    url = APIHUB_BASE + "wapi/getMissions?point_sn=myb"
    data = _get(url, headers)
    missions = []
    for bucket in ("missions", "more_missions"):
        for m in ((data.get("data") or {}).get(bucket) or []):
            missions.append({
                "id": m.get("id"),
                "key": m.get("mission_key"),
                "name": m.get("name"),
                "desc": m.get("desc"),
                "threshold": m.get("threshold") or m.get("limit") or 1,
                "points": m.get("points"),
                "hint": m.get("hint"),
            })
    return {"retcode": data.get("retcode"), "message": data.get("message"),
            "missions": missions, "raw": data}


def bbs_mission_state(cookies: dict, data_dir: str = "") -> dict:
    """米游币任务完成状态（getUserMissionsState）。"""
    device_id = ensure_device(cookies)
    headers = _apihub_headers(cookies, device_id, "point_sn=myb", data_dir)
    url = APIHUB_BASE + "wapi/getUserMissionsState?point_sn=myb"
    data = _get(url, headers)
    d = data.get("data") or {}
    return {
        "retcode": data.get("retcode"),
        "message": data.get("message"),
        "myb": d.get("myb"),
        "total_points": d.get("total_points"),
        "raw": d,
    }


MISSION_KEY_SIGN = "continuous_sign"     # 米游币「打卡」任务 key（TG 唯一可自动执行的任务）


def bbs_mission_merge(cookies: dict, data_dir: str = "") -> dict:
    """合并米游币任务列表与完成状态（对齐 TG tus-mission.vue 的 mergeMission）。

    按 mission_id 对齐 list / state：done = state.process == 1。
    返回 {retcode, message, tasks:[{id,key,name,points,threshold,happened,process,done}],
          sign_done, today_points, total_points}。
    """
    lst = bbs_mission_list(cookies, data_dir)
    if lst.get("retcode") != 0:
        return {"retcode": lst.get("retcode"), "message": lst.get("message"),
                "tasks": [], "sign_done": None}
    st = bbs_mission_state(cookies, data_dir)
    if st.get("retcode") != 0:
        return {"retcode": st.get("retcode"), "message": st.get("message"),
                "tasks": [], "sign_done": None}
    raw_state = st.get("raw") or {}
    states = {}
    for s in (raw_state.get("states") or []):
        try:
            states[int(s.get("mission_id"))] = s
        except (TypeError, ValueError):
            continue
    tasks = []
    for m in (lst.get("missions") or []):
        try:
            mid = int(m.get("id"))
        except (TypeError, ValueError):
            mid = 0
        s = states.get(mid) or {}
        process = int(s.get("process") or 0)
        tasks.append({
            "id": mid,
            "key": m.get("key"),
            "name": m.get("name"),
            "points": m.get("points"),
            "threshold": m.get("threshold"),
            "happened": s.get("happened_times") or 0,
            "process": process,
            "done": process == 1,
        })
    sign_done = None
    for t in tasks:
        if t.get("key") == MISSION_KEY_SIGN:
            sign_done = bool(t.get("done"))
    return {
        "retcode": 0, "message": "OK", "tasks": tasks, "sign_done": sign_done,
        "today_points": raw_state.get("today_total_points"),
        "total_points": raw_state.get("total_points"),
    }


# ---------------- 米游币任务执行（看帖 / 点赞 / 分享） ----------------
# 接口与签名对齐 MihoyoBBSTools（Womsxd/MihoyoBBSTools mihoyobbs.py + setting.py）与 TG：
#   帖子列表 GET  /post/api/getForumPostList?forum_id=&is_good=false&is_hot=false&page_size=20&sort_type=1
#   看帖     GET  /post/api/getPostFull?post_id=
#   点赞     POST /apihub/sapi/upvotePost   {"post_id":..,"is_cancel":false}
#   分享     GET  /apihub/api/getShareConf?entity_id=..&entity_type=1
SALT_K2 = "24cf11fb14a84f0683e7cadf7c788ba2"       # TG BBS_SALT.K2（双参数 DS，isSign）
BBS_POST_LIST_URL = "https://bbs-api.miyoushe.com/post/api/getForumPostList"
BBS_POST_FULL_URL = "https://bbs-api.miyoushe.com/post/api/getPostFull"
BBS_UPVOTE_URL = "https://bbs-api.miyoushe.com/apihub/api/upvotePost"
BBS_SHARE_URL = "https://bbs-api.miyoushe.com/apihub/api/getShareConf"
BBS_FORUM_ID = 26                                   # 原神讨论区（gid=2 主版块）
MISSION_READ_LIMIT = 3                              # 看帖任务默认次数（社区默认 3）
MISSION_LIKE_LIMIT = 5                              # 点赞任务默认次数（社区默认 5）

MISSION_KEY_READ = ("view_post", "read_post", "browse_post", "post_view")
MISSION_KEY_LIKE = ("upvote_post", "like_post", "post_like")
MISSION_KEY_SHARE = ("share_post", "post_share")


def get_ds_k2() -> str:
    """TG getDS(..., "K2", isSign=True)：DS = f"{time},{random},{md5(salt=&t=&r=)}"。

    注意 isSign 版与四参数版的差异（实测必须严格按 TG 来，否则点赞/分享恒返回
    -10001 invalid request）：
      - random 是 6 位随机字母，不是 100000-200000 的数字；
      - hash 串只有 salt / t / r，不拼 body、不拼 query；
      - 返回 `t,r,md5`，不带 salt 前缀。
    """
    time_s = str(int(time.time()))
    rand = "".join(random.choices(string.ascii_letters, k=6))
    md5_s = hashlib.md5(f"salt={SALT_K2}&t={time_s}&r={rand}".encode()).hexdigest()
    return f"{time_s},{rand},{md5_s}"


def get_ds_k2_4(body: str = "", query: str = "") -> str:
    """TG getDS(..., "K2")（isSign=False）：K2 四参数版，body/query 参与签名。

    verifyVerification 这类 POST 要的是这一版（TG miscReq 调 getRequestHeader 时
    没有传 isSign=true）：hashStr = salt=&t=&r=&b=<body>&q=<query>，random 同为 6 位。
    用双参数版发校验请求会被判 invalid request（-10001）。
    """
    time_s = str(int(time.time()))
    rand = "".join(random.choices(string.ascii_letters, k=6))
    md5_s = hashlib.md5(
        f"salt={SALT_K2}&t={time_s}&r={rand}&b={body}&q={query}".encode()
    ).hexdigest()
    return f"{time_s},{rand},{md5_s}"


def _reply_cookie(cookies: dict) -> str:
    """点赞/分享类接口的 Cookie：只带 ltoken_v2 / ltmid_v2 / ltuid_v2（TG getReplyCookie）。

    实测把全量 cookie（cookie_token_v2、device_id 等）一起发会被判 invalid request，
    必须精简成这三个字段并按字典序拼接。
    """
    want = ("ltuid_v2", "ltmid_v2", "ltoken_v2")
    picked = {k: str(cookies.get(k)) for k in want if cookies.get(k)}
    if not picked:
        return _cookie_str(cookies)
    return "".join(f"{k}={picked[k]};" for k in sorted(picked))


def _bbs_task_headers(cookies: dict, device_id: str, ds: str) -> dict:
    """米游币任务类接口请求头，严格对齐 TG getRequestHeader（实测唯一可用组合）。"""
    return {
        "user-agent": UA_APPHUB,
        "x-rpc-app_version": VER_TG,
        "x-rpc-client_type": "2",
        "x-requested-with": "com.mihoyo.hyperion",
        "referer": "https://webstatic.mihoyo.com",
        "x-rpc-device_id": device_id,
        "x-rpc-device_fp": mdev.device_fp(),
        "DS": ds,
        "cookie": _reply_cookie(cookies),
        "Content-Type": "application/json; charset=UTF-8",
        "Accept-Encoding": "gzip",
    }


def _bbs_call(url: str, cookies: dict, device_id: str, method: str = "GET",
              query: str = "", body: str = "", extra: dict = None) -> dict:
    """米游币任务类接口统一请求。

    实测结论（2026-11，MihoyoBBSTools / TG 双源码对齐后验证）：
      - 点赞 / 分享：必须用 K2 + isSign 双参数 DS，配 TG 任务头（UA Windows miHoYoBBS、
        app_version 2.119.0、client_type 2、x-requested-with、referer webstatic），
        且 cookie 只带 ltoken 三元组；否则恒返回 -10001 invalid request；
      - 看帖 / 帖子列表：X4 四参数 DS + 全量 cookie 即可（已验证 retcode=0）。
    因此先用对应组合，失败再依次降级，并把生效组合写进 _ds_used。
    """
    full = url + (("&" if "?" in url else "?") + query if query else "")

    def _try(headers):
        if extra:
            headers.update(extra)
        return (_post(full, body, headers) if method == "POST"
                else _get(full, headers))

    if method == "POST":
        cands = [
            ("K2sign", lambda: _bbs_task_headers(cookies, device_id, get_ds_k2())),
            ("X6", lambda: {**_bbs_headers(cookies, device_id), "DS": get_ds_x6(body)}),
        ]
    else:
        cands = [
            ("X4", lambda: {**_bbs_headers(cookies, device_id), "DS": get_ds_x4(query)}),
            ("K2sign", lambda: _bbs_task_headers(cookies, device_id, get_ds_k2())),
        ]
    tried, data = [], {}
    for name, build in cands:
        data = _try(build())
        rc = data.get("retcode")
        tried.append(f"{name}:{rc}")
        if rc == 0:
            data["_ds_used"] = name
            return data
        if rc == -100:
            break
    data = dict(data or {})
    data["_ds_used"] = ""
    data["_ds_tried"] = ",".join(tried)
    return data


def bbs_forum_posts(cookies: dict, forum_id: int = BBS_FORUM_ID,
                    page_size: int = 20) -> list:
    """取原神区帖子列表 [(post_id, subject)]，供看帖/点赞/分享任务使用。"""
    device_id = ensure_device(cookies)
    query = (f"forum_id={int(forum_id)}&is_good=false&is_hot=false"
             f"&page_size={int(page_size)}&sort_type=1")
    data = _bbs_call(BBS_POST_LIST_URL, cookies, device_id, query=query)
    out = []
    for item in ((data.get("data") or {}).get("list") or []):
        post = item.get("post") or item
        pid = post.get("post_id") or item.get("post_id")
        if not pid:
            continue
        out.append((pid, post.get("subject") or ""))
    return out


def bbs_read_post(cookies: dict, post_id) -> dict:
    """看帖（浏览任务）。"""
    device_id = ensure_device(cookies)
    return _bbs_call(BBS_POST_FULL_URL, cookies, device_id,
                     query=f"post_id={post_id}")


def bbs_upvote_post(cookies: dict, post_id, cancel: bool = False,
                    challenge: str = "") -> dict:
    """点赞 / 取消点赞（点赞任务）。"""
    device_id = ensure_device(cookies)
    body = json.dumps({"post_id": post_id, "is_cancel": bool(cancel)},
                      sort_keys=True, separators=(",", ":"))
    extra = {"x-rpc-challenge": str(challenge)} if challenge else None
    return _bbs_call(BBS_UPVOTE_URL, cookies, device_id, method="POST",
                     body=body, extra=extra)


def bbs_share_post(cookies: dict, post_id) -> dict:
    """分享帖（分享任务）。"""
    device_id = ensure_device(cookies)
    return _bbs_call(BBS_SHARE_URL, cookies, device_id,
                     query=f"entity_id={post_id}&entity_type=1")


def _mission_slots(tasks: list) -> dict:
    """把任务列表分成 看帖/点赞/分享 三槽，并标出是否已完成。"""
    slots = {"read": [], "like": [], "share": []}
    for t in (tasks or []):
        k = str(t.get("key") or "")
        if k in MISSION_KEY_READ:
            slots["read"].append(t)
        elif k in MISSION_KEY_LIKE:
            slots["like"].append(t)
        elif k in MISSION_KEY_SHARE:
            slots["share"].append(t)
    return slots


def bbs_mission_run(cookies: dict, data_dir: str = "", log_func=None,
                    read_limit: int = MISSION_READ_LIMIT,
                    like_limit: int = MISSION_LIKE_LIMIT,
                    do_share: bool = True) -> dict:
    """执行米游币「看帖 / 点赞 / 分享」任务（打卡由 bbs_sign 负责）。

    对齐 MihoyoBBSTools post_task + TG tus-mission：先查状态，已完成的任务一律跳过；
    未完成的按社区默认次数执行（看帖 3、点赞 5、分享 1），最后回查状态如实汇报。
    返回 {ok, executed:[...], failed:[...], tasks:[...], today_points, detail}。
    """
    def _log(m):
        if log_func:
            log_func(m)

    out = {"ok": False, "executed": [], "failed": [], "tasks": [], "detail": ""}
    try:
        merged = bbs_mission_merge(cookies, data_dir)
    except Exception as e:                                   # noqa: BLE001
        out["detail"] = f"任务状态查询异常：{e}"
        return out
    if merged.get("retcode") != 0:
        out["detail"] = f"任务状态查询失败：{merged.get('message')} (retcode={merged.get('retcode')})"
        return out
    slots = _mission_slots(merged.get("tasks") or [])
    todo_read = [t for t in slots["read"] if not t.get("done")]
    todo_like = [t for t in slots["like"] if not t.get("done")]
    todo_share = [t for t in slots["share"] if not t.get("done")] if do_share else []
    if not (todo_read or todo_like or todo_share):
        out["ok"] = True
        out["tasks"] = merged.get("tasks") or []
        out["today_points"] = merged.get("today_points")
        _log("[米游币任务] 看帖 / 点赞 / 分享今日均已完成，无需执行")
        return out

    posts = []
    try:
        posts = bbs_forum_posts(cookies)
    except Exception as e:                                   # noqa: BLE001
        _log(f"[米游币任务] 取帖子列表异常：{e}")
    if not posts:
        out["detail"] = "取帖子列表失败（getForumPostList 无数据），看帖/点赞/分享无法执行"
        _log(f"[米游币任务] {out['detail']}")
        out["tasks"] = merged.get("tasks") or []
        return out

    idx = 0

    def _next_post():
        nonlocal idx
        if idx >= len(posts):
            return None
        p = posts[idx]
        idx += 1
        return p

    # 看帖
    if todo_read:
        need = min(int(read_limit or 1), len(posts))
        ok_n = 0
        for _ in range(need):
            p = _next_post()
            if not p:
                break
            r = bbs_read_post(cookies, p[0])
            if r.get("retcode") == 0:
                ok_n += 1
            else:
                out["failed"].append(f"看帖 {p[0]}: {r.get('message')}({r.get('retcode')})")
            time.sleep(random.uniform(1.5, 3.0))
        out["executed"].append(f"看帖 {ok_n}/{need}")
        _log(f"[米游币任务] 看帖完成 {ok_n}/{need}")

    # 点赞
    if todo_like:
        need = min(int(like_limit or 1), len(posts))
        ok_n = 0
        for _ in range(need):
            p = _next_post() or (posts[0] if posts else None)
            if not p:
                break
            r = bbs_upvote_post(cookies, p[0])
            if r.get("retcode") == 0:
                ok_n += 1
            elif r.get("retcode") == 1034:
                out["failed"].append(f"点赞 {p[0]}: 触发人机验证(1034)")
                break
            else:
                out["failed"].append(f"点赞 {p[0]}: {r.get('message')}({r.get('retcode')})")
            time.sleep(random.uniform(1.5, 3.0))
        out["executed"].append(f"点赞 {ok_n}/{need}")
        _log(f"[米游币任务] 点赞完成 {ok_n}/{need}")

    # 分享
    if todo_share:
        p = posts[0]
        ok_n = 0
        for _ in range(3):
            r = bbs_share_post(cookies, p[0])
            if r.get("retcode") == 0:
                ok_n = 1
                break
            time.sleep(random.uniform(2.0, 4.0))
        out["executed"].append(f"分享 {ok_n}/1")
        if not ok_n:
            out["failed"].append("分享失败（getShareConf 三次未成功）")
        _log(f"[米游币任务] 分享{'完成' if ok_n else '未完成'}")

    # 回查实现状态（以服务端为准，不用本地计数糊弄）
    try:
        after = bbs_mission_merge(cookies, data_dir)
        out["tasks"] = after.get("tasks") or []
        out["today_points"] = after.get("today_points")
        out["ok"] = all(t.get("done") for t in out["tasks"] if t.get("key") in
                        (MISSION_KEY_READ + MISSION_KEY_LIKE + MISSION_KEY_SHARE))
        left = [t.get("name") for t in out["tasks"] if not t.get("done")]
        if left:
            out["detail"] = "未完成：" + "、".join(str(x) for x in left)
    except Exception as e:                                   # noqa: BLE001
        out["detail"] = out["detail"] or f"回查任务状态异常：{e}"
    return out


def has_stoken(cookies: dict) -> bool:
    """判断账号 cookie 是否带可换取 CookieToken 的长期令牌。

    对齐胡桃 CookieExtension：stoken_v2/stoken 与 ltoken_v2/ltoken 同属长期令牌；
    本项目的扫码/密码/短信登录只拿得到 ltoken_v2，早先只认 stoken 会把可用账号判死。
    """
    return any(str(cookies.get(k) or "").strip()
               for k in ("stoken_v2", "stoken", "ltoken_v2", "ltoken"))


# ---------------- 绑定角色 / 签到状态（对齐胡桃 AutoSignInService） ----------------
_BINDING_URL = ("https://api-takumi.mihoyo.com/binding/api/"
                "getUserGameRolesByCookie?game_biz=hk4e_cn")
FAIL_COOLDOWN_SEC = 600          # 失败后冷却 10 分钟（胡桃 LastFailureTicks）


def list_genshin_roles(cookies: dict, data_dir: str = "") -> list:
    """列出账号绑定的全部原神角色 [(uid, region, nickname)]。

    胡桃是对「每个账号的每个游戏角色」逐一签到，只签第一个角色会漏签。
    """
    device_id = ensure_device(cookies)
    fp = _load_fp(cookies, data_dir)
    try:
        from mihoyo_notes import _base_headers, get_ds
        headers = _base_headers(
            cookies, device_id, fp,
            _fp_file(data_dir or _data_dir(), _ltuid_of(cookies)))
        headers["DS"] = get_ds()
    except Exception:
        headers = {"Cookie": _cookie_str(cookies), "DS": get_ds_web(),
                   "User-Agent": UA_LUNA, "Accept": "application/json"}
    req = urllib.request.Request(_BINDING_URL, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("retcode") != 0:
        raise RuntimeError(f"绑定列表接口失败 retcode={data.get('retcode')} "
                           f"{data.get('message')}")
    out = []
    for role in (data.get("data") or {}).get("list") or []:
        if role.get("game_biz") != "hk4e_cn":
            continue
        uid = str(role.get("game_uid") or "")
        if not uid:
            continue
        region = role.get("region") or recognize_genshin_server(uid)
        out.append((uid, region, role.get("nickname") or ""))
    return out


def bbs_mission_enabled(data_dir: str = "") -> bool:
    """读 config 顶层 bbs_mission_enabled（设置页「米游币任务」开关），缺省 False。

    语义：自动签到默认只做原神签到；必须显式打开该开关，才执行米游币任务
    （打卡 / 看帖 / 点赞 / 分享）。配置文件与 gmt_backend.CONFIG_PATH 同源
    （<data_dir>/config.json），因此本模块直接读文件，不反向依赖 gmt_backend。
    """
    try:
        fp = os.path.join(data_dir or _data_dir(), "config.json")
        if not os.path.isfile(fp):
            return False
        with open(fp, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
        return bool(cfg.get("bbs_mission_enabled", False))
    except Exception:
        return False


def _state_file(data_dir: str = "") -> str:
    return os.path.join(data_dir or _data_dir(), "checkin_state.json")


def _load_state(data_dir: str = "") -> dict:
    try:
        with open(_state_file(data_dir), "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _atomic_json(path: str, obj) -> None:
    """原子写 JSON：.tmp → flush+fsync → os.replace。写一半被中断不会毁掉旧记录。"""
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


def _save_state(state: dict, data_dir: str = "") -> None:
    try:
        _atomic_json(_state_file(data_dir), state)
    except Exception:
        pass


def region_date(region: str = "cn_gf01") -> str:
    """区服当地日期（胡桃 CompletedDay 按区服时区换算）。"""
    offset = 8 if str(region).startswith("cn_") else -5
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + offset * 3600))


def checkin_account(cookies: dict, data_dir: str = "",
                    log_func=None, stop_event=None,
                    risk_solver=None, run_bbs_mission: bool = None) -> dict:
    """单账号 HTTP 直连签到：米游币 + 原神游戏（逐角色），单账号失败不中断。

    run_bbs_mission：是否执行米游币任务（打卡 / 看帖 / 点赞 / 分享）。
      None（默认）= 读 config 顶层 bbs_mission_enabled，缺省 False，
      即自动签到默认只做原神签到，必须显式打开设置页「米游币任务」开关才做。

    risk_solver(gt, challenge) -> validate|(validate, challenge)|dict|None：
      遇到人机验证时用于求解；为 None 则只返回 need_verify 由上层提示人工。
    返回 {"ltuid","ok","bbs","genshin","roles","detail"}。
    缺 stoken 且缺 CookieToken 时返回 detail 提示「需重新扫码登录」。

    国际服（HoYoLAB，cookies["_region"]=="hoyolab"）在此直接分流到
    hl_checkin_account：国服的 luna/bbs 域名、盐、act_id 对国际服无效，
    送进去只会稳定 -100，绝不能混用。
    """
    if run_bbs_mission is None:
        run_bbs_mission = bbs_mission_enabled(data_dir)
    if is_os_account(cookies):
        return hl_checkin_account(cookies, data_dir, log_func=log_func,
                                  stop_event=stop_event,
                                  risk_solver=risk_solver)
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    name = display_name_of(cookies) or ltuid
    result = {"ltuid": ltuid, "name": name, "ok": False, "bbs": None,
              "genshin": None, "mission": None, "detail": "",
              "need_verify": False}
    logs = []

    def _log(msg):
        logs.append(msg)
        if log_func:
            log_func(msg)

    # 对齐胡桃 CookieExtension：签到前确保有 CookieToken（account_id + cookie_token），
    # 缺则用 SToken 现场换取，换到的同时写回账号文件，后续不再重复换。
    if not has_cookie_token(cookies):
        try:
            from mihoyo_login import ensure_cookie_token
            _acc_dir = os.path.join(data_dir or _data_dir(), "accounts")
            _ens = ensure_cookie_token(cookies, accounts_dir=_acc_dir,
                                       persist=True, log_func=_log)
            if _ens.get("ok"):
                cookies = _ens.get("cookies") or cookies
            else:
                _log(f"[米游社签到] {name} CookieToken 不可用：{_ens.get('reason')}")
        except Exception as e:
            _log(f"[米游社签到] {name} CookieToken 检查异常：{e}")

    # 对齐 TG passportReq.lToken：米游币/社区链路吃的是 ltoken_v2，
    # 每天签到前先校验一次，失效才用 stoken 换新票（换完写回账号文件）。
    try:
        _ens_lt = ensure_ltoken(cookies, data_dir, log_func=_log)
        if _ens_lt.get("action") == "renewed":
            cookies = _ens_lt.get("cookies") or cookies
    except Exception as e:
        _log(f"[米游社签到] {name} LToken 检查异常：{e}")

    # 刷新后的 Cookie 回传给调用方：网页通道弹窗与 luna/info 复核必须用这份，
    # 否则仍在用只有 stoken 的旧 cookie，复核会 -100 被误判成"未签到"。
    result["_cookies"] = dict(cookies)

    if not (has_stoken(cookies) or has_cookie_token(cookies)):
        result["detail"] = ("缺少 CookieToken（account_id+cookie_token）与 stoken，"
                            "luna 签到无法执行，需重新扫码登录后重试")
        result["ok"] = False
        return result

    # 米游币签到：严格按 TG tus-mission.vue 的顺序执行
    #   refreshState -> autoSign（仅打卡未完成才发签到请求）-> sleep(2) -> refreshState
    def _wait(sec):
        """按 stop_event 分片等待（对齐 TG 的 await sleep），返回 True 表示被中断。"""
        _end = time.time() + sec
        while True:
            _left = _end - time.time()
            if _left <= 0:
                return False
            if stop_event is not None and stop_event.is_set():
                return True
            time.sleep(min(0.2, _left))

    # ---- (1) refreshState：拉任务列表与完成状态 ----
    mission = None
    if not run_bbs_mission:
        # 米游币任务开关关闭：整段米游币请求（任务态 / 打卡 / 看帖 / 点赞 / 分享 /
        # 回查）一律不发，只做原神签到；跳过状态不参与完成度判定。
        # 开关是全局设置，用户自己在设置页就能看到状态：这里不再逐账号打「未开启」
        # 日志，否则每个账号刷一行同样的说明（关闭是默认值，属正常状态而非异常）。
        mission = {"retcode": -996, "message": "米游币任务开关未开启",
                   "tasks": [], "sign_done": None, "skipped_by_switch": True}
    else:
        try:
            mission = bbs_mission_merge(cookies, data_dir)
        except Exception as e:
            mission = {"retcode": -999, "message": str(e), "tasks": [], "sign_done": None}
    result["mission"] = mission
    if mission.get("skipped_by_switch"):
        pass            # 开关关闭：未发请求属正常，不按「任务状态获取失败」报日志
    elif mission.get("retcode") == 0 and mission.get("tasks"):
        _done = [
            t.get("name") or t.get("key")
            for t in mission["tasks"]
            if t.get("done")
        ]
        _todo = [
            t.get("name") or t.get("key")
            for t in mission["tasks"]
            if not t.get("done")
        ]
        _log(
            f"[米游社签到] {name} 米游币：今日 {len(_done)}/{len(mission['tasks'])} 已完成"
            f"，今日积分={mission.get('today_points')}"
        )
        if _todo:
            _log(f"（未完成：{'、'.join(_todo)}）")
    elif mission.get("retcode") == 0:
        _log(f"[米游社签到] {name} 米游币：任务列表为空（今日无任务）")
    else:
        _log(
            f"[米游社签到] {name} 米游币：任务状态获取失败"
            f"（retcode={mission.get('retcode')} {mission.get('message')}）"
        )

    # ---- (2) autoSign：任务列表为空直接返回；打卡已完成不发签到请求 ----
    bbs = None
    skip_refresh = False
    if mission.get("skipped_by_switch"):
        skip_refresh = True
        bbs = {"retcode": -996, "message": "米游币任务开关未开启，只做原神签到",
               "skipped_by_switch": True}
    elif not mission.get("tasks"):
        skip_refresh = True
        bbs = {
            "retcode": -997,
            "message": "任务列表为空，跳过签到（对齐 TG）",
            "skipped_by_empty_mission": True,
        }
        _log(f"[米游社签到] {name} 米游币：任务列表为空，按 TG 逻辑跳过签到")
        if mission.get("retcode") not in (0, None):
            _log(f"[米游社签到] {name} 米游币：任务态未取到"
                 f"（retcode={mission.get('retcode')} {mission.get('message')}），"
                 f"若为登录态失效请重新登录补齐 stoken")
    elif mission.get("sign_done"):
        bbs = {
            "retcode": -998,
            "message": "米游社已签到（跳过签到请求）",
            "skipped_by_mission": True,
        }
        _log(f"[米游社签到] {name} 米游币：已打卡，跳过签到请求")
    else:
        try:
            bbs = bbs_sign(cookies)
        except Exception as e:
            bbs = {"retcode": -999, "message": str(e)}
        if bbs.get("retcode") == 0:
            _log(f"[米游社签到] {name} 米游币：签到成功 {bbs.get('message')}")
        else:
            _log(f"[米游社签到] {name} 米游币：签到失败 retcode={bbs.get('retcode')} {bbs.get('message')}")
    result["bbs"] = bbs

    # ---- (3) sleep(2) + (4) refreshState：回查拿最新今日积分 ----
    if not skip_refresh:
        if _wait(2.0):
            _log(f"[米游社签到] {name} 米游币：等待被中断，仍尝试回查任务状态")
        try:
            _after = bbs_mission_merge(cookies, data_dir)
            if _after.get("retcode") == 0:
                result["mission"] = _after
                _log(f"[米游社签到] {name} 米游币：今日积分={_after.get('today_points')}")
        except Exception as e:
            _log(f"[米游社签到] {name} 米游币：二次回查失败 {e}")
    if not skip_refresh:
        # ---- 米游币每日任务：看帖 / 点赞 / 分享（打卡由 bbs_sign 负责，这里补齐其余）----
        try:
            _mrun = bbs_mission_run(cookies, data_dir, log_func=_log)
            result["mission_run"] = _mrun
            if _mrun.get("executed"):
                _log(f"[米游社签到] {name} 米游币任务执行："
                     + "，".join(str(x) for x in _mrun["executed"]))
            for _f in (_mrun.get("failed") or [])[:3]:
                _log(f"[米游社签到] {name} 米游币任务未达成：{_f}")
            if _mrun.get("tasks"):
                result["mission"] = {"retcode": 0, "tasks": _mrun["tasks"],
                                     "today_points": _mrun.get("today_points"),
                                     "sign_done": mission.get("sign_done")}
            if _mrun.get("today_points") is not None:
                _log(f"[米游社签到] {name} 米游币今日累计 "
                     f"+{_mrun.get('today_points')}（任务回查）")
        except Exception as e:                                   # noqa: BLE001
            _log(f"[米游社签到] {name} 米游币任务执行异常：{e}")

    if bbs.get("retcode") == -100:
        if str(cookies.get("stoken") or cookies.get("stoken_v2") or "").strip():
            _log(f"[米游社签到] {name} 米游币签到失败：登录失效（-100），"
                 f"stoken 可能已过期，需重新登录")
        else:
            _log(f"[米游社签到] {name} 米游币打卡未执行：账号无 stoken（只有 ltoken/"
                 f"CookieToken）。signIn 是唯一打卡接口，实测 bbs-api / api-takumi 两域"
                 f"与 app/api/sapi/wapi 各路径对无 stoken 的 Cookie 一律 -100。"
                 f"补齐办法：登录页点「扫码登录」，用米游社 App 扫一次码——"
                 f"当前二维码已是 App 版（token_types=1），确认后即下发 stoken；"
                 f"也可改用「短信验证码 / 密码登录」。三种登录方式都走 App 通道，均能拿到 stoken。")
    elif bbs.get("retcode") == 0 or bbs.get("already_signed"):
        if bbs.get("already_signed"):
            _log(f"[米游社签到] {name} 米游币：今日已签到")
        else:
            _log(f"[米游社签到] {name} 米游币签到成功（+{bbs.get('points') or '?'} 米游币）")
    elif bbs.get("skipped_by_empty_mission") or bbs.get("skipped_by_mission") \
            or bbs.get("skipped_by_switch"):
        pass                                    # 跳过分支上面已写日志，不再重复报失败
    elif bbs.get("need_verify"):
        _log(f"[米游社签到] {name} 米游币打卡触发风控验证："
             f"正在弹出验证窗口，验证通过后自动重试打卡")
        result["detail"] = "米游币打卡触发风控验证（等待验证）"
        # 冒到顶层：上层据此弹网页窗口由用户手动过验证（人机验证不设开关，一律弹）
        result["need_verify"] = True
    else:
        _log(f"[米游社签到] {name} 米游币签到失败：{bbs.get('message')} "
             f"(retcode={bbs.get('retcode')})")

    # ---- 原神游戏签到（逐角色，对齐胡桃 RunForAllUsersAsync） ----
    roles = []
    try:
        roles = list_genshin_roles(cookies, data_dir)
    except Exception as e:
        result["detail"] = f"获取绑定角色失败：{e}"
    if not roles:
        try:
            uid = resolve_uid(cookies, data_dir)
            if uid:
                roles = [(uid, recognize_genshin_server(uid), "")]
        except Exception as e:
            result["detail"] = result["detail"] or f"获取游戏 UID 失败：{e}"

    state = _load_state(data_dir)
    rec = state.setdefault(ltuid, {})
    done_map = rec.setdefault("done", {})
    fail_map = rec.setdefault("fails", {})
    gs_results = []
    for uid, region, nick in roles:
        tag = f"{nick or uid}" if nick else str(uid)
        day = region_date(region)
        if done_map.get(uid) == day:
            _log(f"[米游社签到] {name} 原神 {tag} 今日已签（区服日 {day}），跳过")
            continue
        last_fail = float(fail_map.get(uid) or 0)
        if last_fail and time.time() - last_fail < FAIL_COOLDOWN_SEC:
            left = int(FAIL_COOLDOWN_SEC - (time.time() - last_fail))
            _log(f"[米游社签到] {name} 原神 {tag} 失败冷却中（{left} 秒后再试），跳过")
            continue
        # 签名前置预检：luna info 只读查询当日是否已签。
        # 本地 state 无当日记录时（换机、清配置、或在米游社 App / 别处签过），
        # 不先查就直发 sign 请求会白发一次、还容易先撞人机验证；
        # 查到你已签就直接跳过签到请求。
        try:
            _info = genshin_sign_info(cookies, uid, data_dir=data_dir)
            if _info.get("retcode") == 0 and _info.get("is_sign"):
                _log(f"[米游社签到] {name} 原神 {tag} 今日已签（状态预检），跳过签到请求")
                done_map[uid] = day
                fail_map.pop(uid, None)
                gs_results.append({"uid": uid, "region": region, "retcode": 0,
                                   "is_signed": False, "already_signed": True,
                                   "prechecked": True})
                continue
        except Exception as e:                                   # noqa: BLE001
            _log(f"[米游社签到] {name} 原神 {tag} 状态预检异常，仍按签到流程执行：{e}")
        try:
            gs = genshin_sign_auto(cookies, uid, data_dir=data_dir,
                                   risk_solver=risk_solver, log_func=_log)
        except Exception as e:
            gs = {"retcode": -999, "message": str(e)}
        gs.setdefault("uid", uid)
        gs.setdefault("region", region)
        gs_results.append(gs)
        if gs.get("retcode") == 0 and gs.get("is_signed"):
            _log(f"[米游社签到] {name} 原神 {tag} 签到成功")
            done_map[uid] = day
            fail_map.pop(uid, None)
        elif gs.get("already_signed"):
            _log(f"[米游社签到] {name} 原神 {tag} 今日已签到")
            done_map[uid] = day
            fail_map.pop(uid, None)
        elif gs.get("need_verify"):
            _log(f"[米游社签到] {name} 原神 {tag} 触发人机验证未通过"
                 f"（gt={str(gs.get('gt'))[:12]}），需人工过验证或配置验证求解器")
            result["detail"] = "触发人机验证，需人工处理（或配置验证求解器）"
            result["need_verify"] = True
            fail_map[uid] = time.time()
        elif gs.get("risk"):
            _log(f"[米游社签到] {name} 原神 {tag} 风控校验失败"
                 f"(retcode={gs.get('retcode')}, risk_code={gs.get('risk_code')})")
            result["detail"] = "风控校验失败，需稍后重试"
            fail_map[uid] = time.time()
        elif gs.get("retcode") == -100:
            _log(f"[米游社签到] {name} 原神 {tag} 登录失效（-100）：CookieToken "
                 f"无效或已过期，需重新扫码登录")
            result["detail"] = "登录失效（-100），需重新扫码/补齐 CookieToken"
            fail_map[uid] = time.time()
        else:
            _log(f"[米游社签到] {name} 原神 {tag} 签到失败：{gs.get('message')} "
                 f"(retcode={gs.get('retcode')})")
            result["detail"] = gs.get("message") or f"retcode={gs.get('retcode')}"
            fail_map[uid] = time.time()
    _save_state(state, data_dir)
    if gs_results:
        result["genshin"] = gs_results[0] if len(gs_results) == 1 else gs_results
    result["roles"] = [{"uid": u, "region": r, "nickname": n} for u, r, n in roles]

    _bbs = result.get("bbs") or {}
    _mission = result.get("mission") or {}
    _sign_done = bool(_mission.get("sign_done"))
    # 打卡成功的三种情形：本次签到请求成功 / 服务端回已签 / 任务态显示打卡已完成而跳过请求。
    # 不能只看 retcode：任务态回查（refreshState）成功不等于打卡本身完成，
    # 旧实现用 bbs_ok or genshin_ok 判定整体 ok，导致「原神签上了、米游币打卡失败」
    # 仍报全部完成、成功 1/1。
    bbs_ok = (_bbs.get("retcode") == 0
              or bool(_bbs.get("already_signed"))
              or bool(_bbs.get("skipped_by_switch"))
              or (bool(_bbs.get("skipped_by_mission")) and _sign_done))
    genshin_ok = False
    for gs in gs_results:
        if gs.get("retcode") == 0 and gs.get("is_signed"):
            genshin_ok = True
        elif gs.get("already_signed"):
            genshin_ok = True
    # 角色已在上轮签到（本次全部跳过）也算成功
    if not genshin_ok and roles and all(
            done_map.get(u) == region_date(r) for u, r, _ in roles):
        genshin_ok = True
    # 米游币任务未完成项（打卡、改签名、看帖等）；打卡已成功时不再把它算缺口
    todo = [
        t.get("name") or t.get("key")
        for t in (_mission.get("tasks") or [])
        if not t.get("done")
        and not (bbs_ok and str(t.get("key") or "") == "continuous_sign")
    ]
    result["bbs_ok"] = bool(bbs_ok)
    result["genshin_ok"] = bool(genshin_ok)
    result["todo"] = todo
    # 原神签到与米游币打卡互不替代，两边都完成才算签到完成
    result["ok"] = bool(bbs_ok and genshin_ok)
    if not result["ok"]:
        # 直白结论：明确说出哪一项没成功（米游币打卡 / 原神签到），
        # 不再用「部分完成 / 复核未确认」这类中间态措辞
        _pend = list(todo)
        if not bbs_ok:
            _pend.insert(0, "米游币打卡")
        if not genshin_ok:
            _pend.insert(0, "原神签到")
        _head = "部分成功" if (bbs_ok or genshin_ok) else "未成功"
        _txt = (_head + "：" + "、".join(_pend)) if _pend else _head
        # 原有失败原因（-100 需重新登录、风控等）保留在括号里
        _old = str(result.get("detail") or "").strip()
        if _old and not _old.startswith(_head):
            _old = _old if len(_old) <= 100 else _old[:100] + "…"
            if any(p and str(p) in _old for p in _pend):
                # 旧原因里已含未成功项（如「米游币打卡触发风控验证」），直接用旧原因，
                # 避免「未成功：米游币打卡（米游币打卡触发风控验证）」这种重复
                _txt = _head + "：" + _old
            else:
                _txt = f"{_txt}（{_old}）"
        result["detail"] = _txt
    elif not result["detail"]:
        # 保存全部操作日志（含首条），供上层展示完整明细
        result["detail"] = "；".join(logs) or "签到完成"
    return result


# ==================== 每 5 天用 stoken 重换 ltoken_v2 / cookie_token_v2 ====================
# 对齐 TeyvatGuide src/plugins/Sqlite/modules/userAccount.ts 的 updateAllAccountCk：
# cookie_token_v2 有效期约 7 天，每 5 天用 stoken 换一次新票，打卡链路才不会断。
# 铁律：换出来的 type=2 / type=4 只写 ltoken_v2 / cookie_token_v2，stoken 位永远保留
#       登录直发的 type=1 原票（type=4 塞进 stoken 位会让打卡恒 -100，2026-12-21 实测）。
RENEW_INTERVAL_SECONDS = 5 * 24 * 3600


def renew_tokens_if_due(cookies: dict, data_dir: str = "", log_func=None,
                        days: int = 5, force: bool = False,
                        persist: bool = True) -> dict:
    """到期就用 stoken 重换 ltoken_v2 + cookie_token_v2，返回 {ok, renewed, cookies, message}。

    周期记在账号文件的 ck_updated_at（秒级时间戳）：未到期不发请求，避免换票过频触发 -3101。
    国际服账号不走国服换票接口，直接跳过。
    """
    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    from mihoyo_login import (exchange_token_by_stoken,
                              TOKEN_TYPE_LTOKEN, TOKEN_TYPE_COOKIE)

    ck = dict(cookies or {})
    try:
        if is_os_account(ck):
            return {"ok": True, "renewed": False, "cookies": ck,
                    "message": "国际服账号跳过续票"}
    except Exception:
        pass
    span = max(1, int(days or 5)) * 24 * 3600
    try:
        last = int(ck.get("ck_updated_at") or 0)
    except (TypeError, ValueError):
        last = 0
    now = int(time.time())
    if not force and last and now - last < span:
        return {"ok": True, "renewed": False, "cookies": ck,
                "message": f"距上次续票不足 {max(1, int(days or 5))} 天，跳过"}
    stoken = str(ck.get("stoken") or ck.get("stoken_v2") or "").strip()
    if not stoken:
        return {"ok": False, "renewed": False, "cookies": ck,
                "message": "缺少 stoken，无法续票（需重新登录）"}
    mid = str(ck.get("ltuid_v2") or ck.get("stuid") or ck.get("ltuid") or "")
    device = str(ck.get("device_id") or "")
    got = {}
    for dst, key, label in ((TOKEN_TYPE_LTOKEN, "ltoken_v2", "LToken"),
                            (TOKEN_TYPE_COOKIE, "cookie_token_v2", "CookieToken")):
        rc, msg, tok = exchange_token_by_stoken(stoken, mid, dst, device=device)
        if rc == 0 and tok:
            ck[key] = tok
            # 兼容只认 v1 键的旧通道
            ck[key.replace("_v2", "")] = tok
            got[label] = "ok"
            _log(f"[米游社签到] {label} 已用 stoken 续票")
        else:
            got[label] = f"失败(retcode={rc} {msg})"
            _log(f"[米游社签到] {label} 续票失败（retcode={rc} {msg}）")
    renewed = any(v == "ok" for v in got.values())
    if renewed:
        ck["ck_updated_at"] = str(now)
    if persist and renewed:
        path = os.path.join(data_dir or _data_dir(), "accounts", f"{mid}.json")
        if os.path.isfile(path):
            try:
                import mihoyo_notes
                payload = {k: v for k, v in ck.items()
                           if not str(k).startswith("_")}
                mihoyo_notes.save_account_json(path, payload)
                _log("[米游社签到] 续票结果已写回账号文件")
            except Exception as e:
                _log(f"[米游社签到] 续票结果写回账号文件失败：{e}")
    return {"ok": renewed, "renewed": renewed, "cookies": ck,
            "message": "、".join(f"{k}:{v}" for k, v in got.items())}



def checkin_all(poller, log_func=None, stop_event=None,
                risk_solver=None) -> list:
    """对启用账号逐个执行 HTTP 直连签到（单账号失败不中断）。

    poller: mihoyo_notes.NotesPoller 实例（与便签共用同一账号存储）。
    risk_solver 透传给 checkin_account，用于人机验证求解。
    返回 [{ltuid, name, ok, bbs, genshin, detail}]。
    """
    data_dir = os.path.dirname(poller.accounts_dir) \
        if hasattr(poller, "accounts_dir") else ""
    accounts = poller.list_accounts()
    results = []
    for acc in accounts:
        if stop_event is not None and stop_event.is_set():
            if log_func:
                log_func(f"[米游社签到] 已手动停止，剩余账号跳过")
            break
        cookies = dict(acc.get("cookies") or {})
        # 每 5 天用 stoken 重换 ltoken_v2 / cookie_token_v2（对齐 TG updateAllAccountCk）
        try:
            _rn = renew_tokens_if_due(cookies, data_dir, log_func)
            cookies = _rn.get("cookies") or cookies
        except Exception as _e:
            if log_func:
                log_func(f"[米游社签到] 续票检查异常（不影响本次签到）：{_e}")
        r = checkin_account(cookies, data_dir, log_func, stop_event,
                            risk_solver=risk_solver)
        results.append(r)
    return results


# ====================== 国际服（HoYoLAB）签到 ======================
# 参考实现（照抄其接口口径，不抄其工程结构）：
#   - 胡桃工具箱 CheckInService / HoyolabCheckInService（OS 通道：sol 活动）
#   - MihoyoBBSTools hoyo_checkin.py（BbsCheckinHoyolab：OS 请求头 + 参数）
# 关键结论（2026-12 实测）：国际服没有米游币体系——bbs-api-os.hoyoverse.com 的
# community/apihub/app/api/signIn 返回 HTTP 404，所以国际服「打卡」就是 HoYoLAB
# 原神每日签到（sol 活动）。国服的 bbs_sign / bbs_mission_* / luna 接口与盐
# 对国际服一律无效，国际服账号必须走本段通道，不得落回国服分支。
HL_SOL_BASE = "https://sg-hk4e-api.hoyolab.com/event/sol"
HL_GENSHIN_ACT_ID = "e202102251931481"      # HoYoLAB 原神每日签到活动 ID
HL_LANG = "zh-cn"
HL_REFERER = ("https://act.hoyolab.com/ys/event/signin-sea-v3/index.html"
              "?act_id=" + HL_GENSHIN_ACT_ID)
VER_HL = "2.109.0"                          # HoYoLAB(OS) app 版本（UA 用）
UA_HL = ("Mozilla/5.0 (Linux; Android 12; Unspecified Device) "
         "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
         f"Chrome/103.0.5060.129 Mobile Safari/537.36 miHoYoBBSOversea/{VER_HL}")


def is_os_account(cookies: dict) -> bool:
    """是否为国际服（HoYoLAB）账号：登录入库时打了 _region=hoyolab 标记。"""
    return str((cookies or {}).get("_region") or "").strip().lower() == "hoyolab"


def _hl_params() -> str:
    return f"lang={HL_LANG}&act_id={HL_GENSHIN_ACT_ID}"


def _hl_headers(cookies: dict) -> dict:
    """国际服 sol 请求头：对齐 MihoyoBBSTools BbsCheckinHoyolab 的 header。"""
    return {
        "User-Agent": UA_HL,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": HL_REFERER,
        "Origin": "https://act.hoyolab.com",
        "Cookie": _cookie_str(cookies),
    }


def _hl_is_signed_msg(msg: str) -> bool:
    m = str(msg or "").lower()
    return ("already" in m) or ("已签到" in m) or ("已经签到" in m)


def hl_sign_home() -> dict:
    """国际服签到奖励列表（无需登录，可用于连通性自检）。"""
    return _get(f"{HL_SOL_BASE}/home?{_hl_params()}", _hl_headers({}))


def hl_sign_info(cookies: dict) -> dict:
    """国际服签到状态查询（sol/info），归一化成国服同名口径。

    返回 {retcode, message, is_sign, total_sign_day, today, first_bind, raw}。
    is_sign=True 表示今日已签到，可直接跳过 sign 请求。
    """
    data = _get(f"{HL_SOL_BASE}/info?{_hl_params()}", _hl_headers(cookies))
    info = data.get("data") if isinstance(data.get("data"), dict) else {}
    total = info.get("total_sign_day")
    try:
        total = int(total)
    except (TypeError, ValueError):
        total = None
    return {
        "retcode": data.get("retcode"),
        "message": data.get("message") or "",
        "is_sign": bool(info.get("is_sign")),
        "total_sign_day": total,
        "today": str(info.get("today") or ""),
        "first_bind": bool(info.get("first_bind")),
        "raw": data,
    }


def hl_sign(cookies: dict) -> dict:
    """国际服原神每日签到（sol/sign），单次请求。

    两套写法，顺序与社区/胡桃一致：
      1) 主写法：胡桃 CheckInService / hoyolab-auto-sign / MihoyoBBSTools 一致——
         act_id、lang 走 query，POST 空 body（这是实测可用口径）；
      2) 兜底写法：少数客户端版本把 act_id 放进 JSON body，主写法被明确拒绝时再试。
    已签到（-5003）与未登录（-100）直接返回，不重发、不重复打扰服务端。
    返回 {retcode, message, is_signed, already_signed, need_verify, raw}。
    """
    headers = _hl_headers(cookies)
    h1 = dict(headers)
    h1["Content-Length"] = "0"
    data = _post(f"{HL_SOL_BASE}/sign?{_hl_params()}", "", h1)
    if data.get("retcode") not in (0, -5003, -100, -500001):
        body = json.dumps({"act_id": HL_GENSHIN_ACT_ID, "lang": HL_LANG})
        h2 = dict(headers)
        h2["Content-Type"] = "application/json; charset=utf-8"
        data = _post(f"{HL_SOL_BASE}/sign?{_hl_params()}", body, h2)
    rc = data.get("retcode")
    msg = data.get("message") or ""
    already = (rc == -5003) or _hl_is_signed_msg(msg)
    return {
        "retcode": rc,
        "message": msg,
        "is_signed": bool(rc == 0),
        "already_signed": bool(already and rc != 0),
        "need_verify": False,
        "raw": data,
    }


def _hl_region_hint(msg: str) -> str:
    """把国际服常见错误翻译成用户能照做的提示。"""
    m = str(msg or "")
    if "region_block" in m or "region block" in m.lower():
        return "当前网络出口被国际服风控拦截（Denied by region_block），需海外网络或代理"
    if "invalid" in m.lower() and "cookie" in m.lower():
        return "Cookie 无效，请重新登录 HoYoLAB"
    return m


def hl_checkin_account(cookies: dict, data_dir: str = "",
                       log_func=None, stop_event=None,
                       risk_solver=None) -> dict:
    """单账号国际服签到（HoYoLAB 原神每日签到）。

    返回结构与国服 checkin_account 保持一致，上层（gmt_backend 的
    「执行前本软件签到」）无需区分区服：
      {ltuid, name, ok, bbs, genshin, roles, detail, need_verify,
       bbs_ok, genshin_ok, todo}
    国际服没有米游币任务，bbs 恒为 None、bbs_ok 恒为 True，
    是否完成只由原神签到决定。
    risk_solver 仅为保持调用签名一致，国际服 sol 通道无 gt/challenge 流程。
    """
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    name = (display_name_of(cookies) or str(cookies.get("_display_name") or "")
            or ltuid)
    result = {"ltuid": ltuid, "name": name, "ok": False, "bbs": None,
              "genshin": None, "mission": None, "detail": "",
              "need_verify": False, "region": "hoyolab",
              # 国际服没有米游币任务：bbs_ok 恒 True，完成度只看原神签到。
              # 先给默认值，中途提前 return（缺令牌/登录失效/手动停止）时
              # 上层读到的是明确语义，不会因缺键被当成「打卡未完成」。
              "bbs_ok": True, "genshin_ok": False, "todo": []}
    logs = []

    def _log(msg):
        logs.append(msg)
        if log_func:
            log_func(msg)

    _log(f"[国际服签到] {name} 开始（HoYoLAB 原神每日签到）")

    if stop_event is not None and stop_event.is_set():
        result["detail"] = "已手动停止"
        return result

    # 前置：Cookie 至少要有一种登录令牌，否则 info/sign 必回 -100
    if not (str(cookies.get("ltoken_v2") or "").strip()
            or str(cookies.get("cookie_token_v2") or "").strip()
            or str(cookies.get("ltoken") or "").strip()):
        result["detail"] = ("国际服 Cookie 缺少登录令牌（ltoken_v2/cookie_token_v2），"
                            "需重新登录 HoYoLAB 后重试")
        _log(f"[国际服签到] {name} {result['detail']}")
        return result

    # ---- (1) 状态预检：sol/info 只读查询今日是否已签 ----
    signed_ok = False
    gs = None
    try:
        info = hl_sign_info(cookies)
    except Exception as e:                                   # noqa: BLE001
        info = {"retcode": -999, "message": str(e), "is_sign": False}
    rc = info.get("retcode")
    if rc == 0:
        _log(f"[国际服签到] {name} 累计签到 {info.get('total_sign_day')} 天，"
             f"今日{'已签到' if info.get('is_sign') else '未签到'}")
        if info.get("first_bind"):
            _log(f"[国际服签到] {name} 提示：该账号首次在本通道签到")
        if info.get("is_sign"):
            signed_ok = True
            gs = {"retcode": 0, "is_signed": False, "already_signed": True,
                  "prechecked": True, "total_sign_day": info.get("total_sign_day")}
            _log(f"[国际服签到] {name} 今日已签到（状态预检），跳过签到请求")
    elif rc == -100:
        result["detail"] = "国际服登录已失效（-100），需重新登录 HoYoLAB"
        _log(f"[国际服签到] {name} {result['detail']}")
        result["genshin"] = {"retcode": -100, "message": info.get("message") or ""}
        return result
    else:
        _log(f"[国际服签到] {name} 签到状态查询失败"
             f"（retcode={rc} {_hl_region_hint(info.get('message'))}），仍按签到流程执行")

    # ---- (2) 签到 ----
    if not signed_ok:
        if stop_event is not None and stop_event.is_set():
            result["detail"] = "已手动停止"
            return result
        try:
            gs = hl_sign(cookies)
        except Exception as e:                               # noqa: BLE001
            gs = {"retcode": -999, "message": str(e)}
        rc = gs.get("retcode")
        if rc == 0 and gs.get("is_signed"):
            signed_ok = True
            _log(f"[国际服签到] {name} 签到成功（{gs.get('message') or 'OK'}）")
        elif gs.get("already_signed"):
            signed_ok = True
            _log(f"[国际服签到] {name} 今日已签到（服务端回执）")
        elif rc == -100:
            result["detail"] = "国际服登录已失效（-100），需重新登录 HoYoLAB"
            _log(f"[国际服签到] {name} {result['detail']}")
        elif rc == -5003:
            signed_ok = True
            _log(f"[国际服签到] {name} 今日已签到（-5003）")
        else:
            _msg = _hl_region_hint(gs.get("message"))
            result["detail"] = f"国际服签到失败：{_msg}（retcode={rc}）"
            _log(f"[国际服签到] {name} {result['detail']}")

    # ---- (3) 签到后回查累计天数（仅成功时，失败不重复打扰） ----
    if signed_ok:
        try:
            _after = hl_sign_info(cookies)
            if _after.get("retcode") == 0:
                gs = dict(gs or {})
                gs["total_sign_day"] = _after.get("total_sign_day")
                _log(f"[国际服签到] {name} 累计签到 {_after.get('total_sign_day')} 天")
        except Exception:                                    # noqa: BLE001
            pass

    # ---- (4) 记录本地签到状态（与国服分开存，key 加 hoyolab: 前缀） ----
    _game_uid = str(cookies.get("_game_uid") or "").strip()
    try:
        state = _load_state(data_dir)
        rec = state.setdefault("hoyolab:" + ltuid, {})
        done_map = rec.setdefault("done", {})
        if signed_ok:
            done_map[_game_uid or "hoyolab"] = time.strftime("%Y-%m-%d")
        _save_state(state, data_dir)
    except Exception:                                        # noqa: BLE001
        pass

    result["genshin"] = gs
    result["roles"] = ([{"uid": _game_uid, "region": "hk4e_global",
                         "nickname": str(cookies.get("_profile_name") or "")}]
                       if _game_uid else [])
    result["bbs_ok"] = True          # 国际服无米游币打卡任务，不参与完成度判定
    result["genshin_ok"] = bool(signed_ok)
    result["todo"] = [] if signed_ok else ["国际服原神签到"]
    result["ok"] = bool(signed_ok)
    if result["ok"]:
        if not result["detail"]:
            # detail 会直接显示在签到结果行，给一句人话，不把整段日志塞进去
            _total = gs.get("total_sign_day") if isinstance(gs, dict) else None
            result["detail"] = (f"国际服已签到（累计 {_total} 天）"
                                if _total else "国际服签到完成")
    elif not result["detail"]:
        result["detail"] = "国际服签到未完成"
    return result
