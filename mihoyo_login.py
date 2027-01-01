# -*- coding: utf-8 -*-
"""
米游社登录模块（AutoPilotKit 专用）
=============================================
面向不懂 Cookie 的普通用户：提供三种米游社账号登录方式，
登录成功后自动提取完整 Cookie（含 stoken / cookie_token_v2 / ltoken_v2 / ltuid 等）
并写入与便签/HTTP 签到共用的账号存储（%APPDATA%\\AutoPilotKit\\accounts\\<ltuid>.json）。

三种方式：
  1. 扫码登录   create_qrcode() + query_qr_status()   （含设备指纹，内嵌二维码由 UI 层负责显示）
  2. 短信验证码 send_sms_captcha() + login_by_captcha()
  3. 密码登录   login_by_password()                    （RSA 加密后走 passport loginByPassword）

实现来源：复用 workspace 已验证的 login_tool.py / multi_core.py / mihoyo_verify.py
登录逻辑；账号存储对齐本项目的 mihoyo_notes.NotesPoller（同一 accounts 目录、同一
.fp_<ltuid>.json 指纹文件、同一 device_id 体系），登录即立即可用于便签监控与 HTTP 签到。

依赖（缺失时由 UI 层提示并自动 pip install）：
  - qrcode（扫码二维码生成）
  - Pillow（二维码转 tk PhotoImage）
  - pycryptodome（RSA 加密手机号/密码）
"""
import base64
import hashlib
import json
import os
import platform
import random
import re
import string
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import mihoyo_device as mdev

# -------------------- 头像口径 --------------------
# 与 TeyvatGuide 一致：接口给什么头像就存什么头像，不做「默认图」判定。
# 米游社对未设置头像的账号返回 .../avatar/avatar40004.png，这本身就是该账号
# 在米游社的头像，TG 也照样展示。过去把它判为「非真实头像」直接丢弃，导致
# 这类账号永远取不到米游社头像（界面只能落首字占位），这才是取不到头像的真因。
def is_real_avatar(url) -> bool:
    """头像地址是否可用：只看非空，不再排除米游社默认图（对齐 TG）。"""
    return bool(str(url or "").strip())


# -------------------- 数据目录（新名优先，兼容旧名） --------------------
_APP_DIR_NAME = "AutoPilotKit"
_LEGACY_APP_DIR_NAMES = ("GenshinMultiAccountTool",)


def _default_accounts_dir() -> str:
    base = os.environ.get("APPDATA", "")
    new_dir = os.path.join(base, _APP_DIR_NAME)
    root = new_dir
    if not os.path.isdir(root):
        for old_name in _LEGACY_APP_DIR_NAMES:
            old_dir = os.path.join(base, old_name)
            if os.path.isdir(old_dir):
                root = old_dir
                break
    return os.path.join(root, "accounts")


# -------------------- 常量（对齐 login_tool.py / multi_core.py） --------------------
APP_ID = "bll8iq97cem8"
QR_CREATE_URL = ("https://passport-api.miyoushe.com/account/"
                 "ma-cn-passport/web/createQRLogin")
QR_QUERY_URL = ("https://passport-api.miyoushe.com/account/"
                "ma-cn-passport/web/queryQRLoginStatus")
PASSPORT_BASE = "https://passport-api.mihoyo.com/"

# ---- 米游社 Web 通行证登录（user.miyoushe.com 登录页真实参数，2026-11 抓包实测）----
# 旧 verifier 登录路由（.../ma-cn-verifier/verifier/loginByMobileCaptcha）官方已下线（HTTP 404），
# 现行登录接口在 miyoushe 域下的 ma-cn-passport/web 分组：
#   发码  POST /account/ma-cn-verifier/verifier/createLoginCaptcha
#   短信  POST /account/ma-cn-passport/web/loginByMobileCaptcha
#   密码  POST /account/ma-cn-passport/web/loginByPassword
# 平台参数 app_id=dw9y09jqjpxc（通行证 Web 平台）、client_type=4、game_biz=plat_cn，
# 请求体沿用 RSA 加密（手机号/区号/密码），验证码明文。
WEB_APP_ID = "dw9y09jqjpxc"
WEB_SDK_VERSION = "2.57.0"
WEB_GAME_BIZ = "plat_cn"
WEB_PASSPORT_BASE = "https://passport-api.miyoushe.com/"
WEB_LOGIN_PAGE = "https://user.miyoushe.com/login-platform/index.html"
LOGIN_PWD_URL = WEB_PASSPORT_BASE + "account/ma-cn-passport/web/loginByPassword"
# 用 stoken 换 cookie_token（网页登录只下发 stoken 时补齐账号入库令牌）
COOKIE_TOKEN_BY_STOKEN_URL = ("https://api-takumi.mihoyo.com/auth/api/"
                              "getCookieAccountInfoBySToken")
LOGIN_CAPTCHA_URL = (WEB_PASSPORT_BASE +
                     "account/ma-cn-verifier/verifier/createLoginCaptcha")
LOGIN_BY_CODE_URL = (WEB_PASSPORT_BASE +
                     "account/ma-cn-passport/web/loginByMobileCaptcha")

# 服务端 retcode → 用户可读提示（登录链路常用错误码）
RETCODE_HINTS = {
    -3001: "参数不合法（接口参数结构不匹配）",
    -3101: "请求过于频繁，请稍后再试",
    -3102: "本次操作需要先完成人机安全验证",
    -3208: "账号或密码错误",
    -3209: "验证码已失效，请重新获取",
    -3210: "验证码错误",
    -3008: "手机号格式错误",
    -2011: "手机号未注册或格式有误",
    -3235: "账号触发安全风控，需先完成短信身份验证",
}


def sms_login_page_url() -> str:
    """米游社通行证「短信验证码登录」页直达地址（供内嵌 WebView 打开）。

    参数与官网登录弹窗一致（app_id/theme/token_type/game_biz/iframe_level），
    直接落到 #/login/captcha 即短信登录页；页面内完成极验与验证码后
    由 webview_login 抓 Cookie 入库。
    """
    q = urllib.parse.urlencode({
        "app_id": WEB_APP_ID,
        "theme": "passport",
        "token_type": "4",
        "game_biz": WEB_GAME_BIZ,
        "message_origin": "https://user.miyoushe.com",
        "succ_back_type": "message:login-platform:login-success",
        "fail_back_type": "message:login-platform:login-fail",
        "ux_mode": "popup",
        "iframe_level": "1",
    })
    return WEB_LOGIN_PAGE + "?" + q + "#/login/captcha"


# 抓取登录后 Set-Cookie 中值得保留的完整 Cookie 键
USEFUL_KEYS = (
    "ltuid", "ltoken", "ltmid", "ltuid_v2", "ltoken_v2", "ltmid_v2",
    "cookie_token", "cookie_token_v2", "account_id", "mid",
    "stoken", "stoken_v2", "stuid", "device_id", "mi18nLang",
    # 网页登录（密码/短信）不下发 stoken，只留 login_ticket；
    # 保留它才能在登录收口处换一次 stoken，让米游币打卡不再只依赖扫码。
    "login_ticket",
    # 登录接口下发的 token_type=1 源票。它本身不是 stoken，只是 exchange 的源，
    # 必须落库：stoken（type=4）只有 2 天，续期只能靠这张 1 年期的源票重新换，
    # 丢了就只能重走一次密码/扫码登录。
    "src_token", "src_token_type", "account_id_v2",
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
UA_APPHUB = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) miHoYoBBS/2.75.1")
VER_TG = "2.75.1"

# multipass CDN 上各端点的公钥（对齐 multi_core.py，RSA 加密手机号/密码）
PASSPORT_PUB_KEY = """-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDDvekdPMHN3AYhm/vktJT+YJr7cI5DcsNKqdsx5DZX0gDuWFuIjzdwButrIYPNmRJ1G8ybDIF7oDW2eEpm5sMbL9zs
9ExXCdvqrn51qELbqj0XxtMTIpaCHFSI50PfPpTFV9Xt/hmyVwokoOXFlAEgCn+Q
CgGs52bFoYMtyi+xEQIDAQAB
-----END PUBLIC KEY-----"""


# -------------------- 依赖检查 --------------------
def deps_check() -> dict:
    """检查登录所需第三方依赖。返回 {"ok": bool, "missing": [..]}。

    注意：RSA 加密已改为纯标准库实现，不再需要 pycryptodome；
    只剩二维码生成需要 qrcode / Pillow，缺了仅影响扫码登录。
    """
    missing = []
    try:
        import qrcode  # noqa: F401
    except Exception:
        missing.append("qrcode")
    try:
        from PIL import Image  # noqa: F401
    except Exception:
        missing.append("Pillow")
    return {"ok": not missing, "missing": missing}


# -------------------- 网络/加密辅助 --------------------
def _web_headers(device: str) -> dict:
    return {
        "Content-Type": "application/json",
        "User-Agent": UA,
        "x-rpc-app_id": APP_ID,
        "x-rpc-device_id": device,
        "x-rpc-client_type": "2",
    }


def _post(url: str, body: dict, device: str) -> tuple:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers=_web_headers(device), method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.headers


_PUBKEY_CACHE = {}


def _parse_rsa_pubkey(pem: str):
    """把 PEM 公钥解析为 (n, e, 模长字节数)，纯标准库实现（不依赖 pycryptodome）。

    只支持 SubjectPublicKeyInfo 结构（米游社公钥即此格式）：
    SEQUENCE { SEQUENCE { OID, NULL }, BIT STRING { SEQUENCE { INTEGER n, INTEGER e } } }
    """
    if pem in _PUBKEY_CACHE:
        return _PUBKEY_CACHE[pem]
    body = "".join(ln.strip() for ln in pem.splitlines()
                   if ln.strip() and not ln.strip().startswith("-----"))
    der = base64.b64decode(body)

    def _tlv(buf, pos):
        tag = buf[pos]
        pos += 1
        ln = buf[pos]
        pos += 1
        if ln & 0x80:
            nb = ln & 0x7F
            ln = int.from_bytes(buf[pos:pos + nb], "big")
            pos += nb
        return tag, buf[pos:pos + ln], pos + ln

    _tag, seq, _ = _tlv(der, 0)              # 外层 SEQUENCE
    _tag, _alg, p = _tlv(seq, 0)             # AlgorithmIdentifier（rsaEncryption）
    _tag, bits, _p = _tlv(seq, p)            # BIT STRING
    _tag, inner, _ = _tlv(bits[1:], 0)       # 跳过 unused-bits 字节
    _tag, n_b, q = _tlv(inner, 0)
    _tag, e_b, _q = _tlv(inner, q)
    n = int.from_bytes(n_b, "big")
    e = int.from_bytes(e_b, "big")
    out = (n, e, (n.bit_length() + 7) // 8)
    _PUBKEY_CACHE[pem] = out
    return out


def _rsa_encrypt(text: str, pem: str = "") -> str:
    """RSA/PKCS#1 v1.5 加密后 base64（通行证手机号、区号、密码都要过这一层）。

    纯 Python 实现（pow/随机填充），不再依赖 pycryptodome，
    避免用户机器上 `No module named 'Crypto'` 导致发码/登录直接失败。
    输出与 pycryptodome 的 PKCS1_v1_5 完全等价（服务端只认标准填充）。
    """
    n, e, k = _parse_rsa_pubkey(pem or PASSPORT_PUB_KEY)
    msg = text.encode("utf-8")
    if len(msg) > k - 11:
        raise ValueError("待加密数据过长")
    pad_len = k - 3 - len(msg)
    ps = bytearray()
    while len(ps) < pad_len:
        b = os.urandom(1)
        if b != b"\x00":          # PKCS#1 v1.5 要求填充字节非零
            ps += b
    em = b"\x00\x02" + bytes(ps) + b"\x00" + msg
    c = pow(int.from_bytes(em, "big"), e, n)
    return base64.b64encode(c.to_bytes(k, "big")).decode()


def _rand_name(n=6) -> str:
    return "".join(random.sample(string.ascii_uppercase + string.digits, n))


def _extract_set_cookies(headers) -> dict:
    """从响应 headers 批量提取 Set-Cookie 为 dict（多值用 headers.get_all 兼容）。"""
    out = {}
    items = []
    get_all = getattr(headers, "get_all", None)
    if get_all:
        items = [v for raw in (get_all("Set-Cookie") or []) for v in raw.split(",")]
    else:
        for name, val in headers.items():
            if name.lower() == "set-cookie":
                items.extend(val.split(","))
    for part in items:
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip().split(";")[0]
    return out


def parse_cookie_str(cookie_str: str) -> dict:
    """解析 "k1=v1; k2=v2" 形式 Cookie 字符串为字典。"""
    out = {}
    for seg in cookie_str.replace("\n", ";").split(";"):
        seg = seg.strip()
        if not seg or "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _pick_cookies(cookies: dict) -> dict:
    """从 Set-Cookie / 响应 data 中筛出 USEFUL_KEYS 相关内容，返回可用 Cookie 字典。"""
    useful = {}
    for k, v in cookies.items():
        if not isinstance(v, str):
            continue
        key = k.split("=")[-1].strip()
        if key in USEFUL_KEYS and v:
            useful[key] = v
    return useful


def _normalize_tokens(cookies: dict, data: dict):
    """部分接口把 token 放在响应 data 中，这里合并进 cookies（不覆盖已存在的）。
    data 形如 {tokens: {..., stoken_v2: ...}, 或键直接平铺}"""
    d = data or {}
    tokens = d.get("tokens") if isinstance(d.get("tokens"), dict) else d
    if not isinstance(tokens, dict):
        return cookies
    for k, v in tokens.items():
        if k in USEFUL_KEYS and isinstance(v, str) and v and k not in cookies:
            cookies[k] = v
    # 兼容 aigis/ticket 回填（让 cookies 形如 cookie_token_v2+ticket 的“半 token”也保留）
    for k in ("ticket", "aigis"):
        if isinstance(tokens.get(k), str) and tokens.get(k):
            cookies.setdefault(k + "_v2" if False else k, tokens[k])
    # 网页登录的 login_ticket 可能在 Set-Cookie 也可能在 data 里，统一按 login_ticket 收口
    for k in ("login_ticket", "loginTicket"):
        v = tokens.get(k)
        if isinstance(v, str) and v and not cookies.get("login_ticket"):
            cookies["login_ticket"] = v
    return cookies


def _fill_cookie_token(cookies: dict, device_id: str) -> dict:
    """网页登录只下发 stoken 时，用 stoken 换回 cookie_token（账号入库必需）。

    接口：GET https://api-takumi.mihoyo.com/auth/api/getCookieAccountInfoBySToken?stoken=...
    成功返回 data.cookie_token / data.account_id；失败保持原样，绝不伪造。
    """
    if not cookies:
        return cookies
    if cookies.get("cookie_token") or cookies.get("cookie_token_v2"):
        return cookies
    stoken = cookies.get("stoken_v2") or cookies.get("stoken") or ""
    if not stoken:
        return cookies
    url = COOKIE_TOKEN_BY_STOKEN_URL + "?" + urllib.parse.urlencode({"stoken": stoken})
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or
                cookies.get("stuid") or "")
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Cookie": f"stoken={stoken}; ltuid={ltuid}; account_id={ltuid}",
    }
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            d = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return cookies
    if d.get("retcode") != 0:
        return cookies
    dd = d.get("data") or {}
    token = dd.get("cookie_token") or ""
    if token:
        cookies["cookie_token"] = token
        aid = str(dd.get("account_id") or "")
        if aid:
            cookies["account_id"] = aid
            if not cookies.get("ltuid"):
                cookies["ltuid"] = aid
    return cookies


# -------------------- 扫码登录（App 端，对齐 TeyvatGuide passportReq.qrLogin） --------------------
# Web 端扫码（.../ma-cn-passport/web/...）只下发 ltoken_v2 / cookie_token_v2，不含 stoken，
# 米游币 signIn 属 App 高权限接口，一律 -100；TG 走 App 端扫码 + Capture UA，
# 扫码结果含 stoken，再用 stoken 换 ltoken_v2 / cookie_token_v2，米游币打卡才有凭据。
BBS_VERSION = "2.119.0"
CAPTURE_UA = f"Mozilla/5.0 miHoYoBBS/{BBS_VERSION} Capture/2.2.0"
APP_QR_CREATE_URL = ("https://passport-api.mihoyo.com/account/"
                     "ma-cn-passport/app/createQRLogin")
APP_QR_QUERY_URL = ("https://passport-api.mihoyo.com/account/"
                    "ma-cn-passport/app/queryQRLoginStatus")
SALT_X4 = "xV8v4Qu54lUKrEYFZkJhB8cuOh9Asafs"
# 设备名/型号：取本机真实信息，不再硬编码手机型号。
# 早期这里写死 "Xiaomi" / "MI 8"，被 _app_qr_headers / _exchange_headers 带进请求头，
# 米游社就把桌面端登录记成一台小米手机上登录。协议只要求这两个字段存在，不校验取值。
DEVICE_NAME = (platform.node() or "").strip() or "Windows-PC"
DEVICE_MODEL = "Windows " + (platform.release() or "10")


def _ds_x4(body: str, query: str = "") -> str:
    """米游社 X4 四参 DS（App 端自带算法，与 bbs 域一致）。"""
    t = int(time.time())
    r = str(random.randint(100000, 200000))
    raw = f"salt={SALT_X4}&t={t}&r={r}&b={body}&q={query}"
    return f"{t},{r},{hashlib.md5(raw.encode('utf-8')).hexdigest()}"


def _app_qr_headers(device: str, body: str) -> dict:
    return {
        "user-agent": CAPTURE_UA,
        "accept": "*/*",
        "accept-language": "zh-cn",
        "x-rpc-client_type": "3",
        "x-rpc-app_version": BBS_VERSION,
        "x-rpc-sdk_version": BBS_VERSION,
        "x-rpc-account_version": BBS_VERSION,
        "x-rpc-app_id": APP_ID,
        "x-rpc-game_biz": "bbs_cn",
        "x-rpc-device_id": device,
        "x-rpc-device_fp": mdev.device_fp() or device,
        "x-rpc-device_name": mdev.device_name(),
        "x-rpc-device_model": mdev.device_model(),
        "DS": _ds_x4(body),
        "content-type": "application/json",
    }


def _app_post(url: str, body: str, device: str) -> tuple:
    req = urllib.request.Request(url, data=body.encode("utf-8"),
                                 headers=_app_qr_headers(device, body),
                                 method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.headers


# 密码 / 短信验证码登录（app/loginByPassword、app/loginByMobileCaptcha）必须是
# client_type=2，与扫码通道的 client_type=3 不同：同一设备同一时刻只改这一个字段，
# client_type=2 返回 -3208（正常走到账号密码校验），client_type=3 返回 -3101
# 「请求频繁」—— 即 3 被服务端当风控请求直接拦掉，这才是密码登录一直拿不到 stoken 的根因。
# 另外 x-rpc-device_fp 必须是 getFp 注册过的指纹，用本地随机值同样会被拦。
APP_LOGIN_CLIENT_TYPE = "2"

# App 通道有服务端频次限制：同一设备隔几秒再发一次就返回 -3101，连续试探会把通道
# 限死好几分钟。这里做本地冷却，冷却期内直接回落 Web 通道，避免越试越登不上。
APP_LOGIN_COOLDOWN = 90
_app_login_last = [0.0]


def _app_login_cooldown_left() -> int:
    left = APP_LOGIN_COOLDOWN - (time.time() - _app_login_last[0])
    return int(left) if left > 0 else 0


def _app_login_mark() -> None:
    _app_login_last[0] = time.time()


def _app_login_fp(device_id: str) -> str:
    """登录用设备指纹：与扫码/签到共用本机持久指纹。

    旧实现优先走 generate_fp(device_id, "", fp_file)，返回值与本机 device_fp 不同
    （实测 38d81e252c37 vs 38d81e262c043），服务端会把密码登录记成另一台设备，
    加大 -3235 风控概率；扫码通道用的是 mdev.device_fp()，这里与其对齐。
    """
    fp = mdev.device_fp()
    if fp:
        return fp
    try:
        import mihoyo_notes
        fp = mihoyo_notes.generate_fp(device_id, "", mdev.fp_file()) or ""
        if fp:
            return fp
    except Exception:
        pass
    return device_id


def _login_trace(msg: str) -> None:
    """密码登录链路落盘留痕：万一 App 通道失败，事后可直接读日志定位 retcode。"""
    try:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "AutoPilotKit", "login_trace.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _app_pwd_headers(device: str, body: str, device_fp: str) -> dict:
    headers = _app_qr_headers(device, body)
    headers["x-rpc-client_type"] = APP_LOGIN_CLIENT_TYPE
    headers["x-rpc-device_fp"] = device_fp or headers.get("x-rpc-device_fp") or device
    return headers


def _app_post_pwd(url: str, body: str, device: str, device_fp: str) -> tuple:
    req = urllib.request.Request(url, data=body.encode("utf-8"),
                                 headers=_app_pwd_headers(device, body, device_fp),
                                 method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.headers


def _app_login_rc_message(rc, data: dict) -> str:
    """App 登录失败码转成可操作的中文提示，同时保留服务端原文便于排查。"""
    raw = (data or {}).get("message") or (data or {}).get("msg") or ""
    suffix = f"（服务端：{raw}）" if raw else ""
    if rc == -3101:
        return f"请求频繁，App 通道被限流 -3101{suffix}，请等几分钟或更换网络后重试"
    if rc == -3208:
        return (f"账号或密码错误 -3208{suffix}，"
                "App 通道只接受账号绑定的手机号或邮箱 + 密码，请核对后重试")
    if rc == -3001:
        return f"参数不合法 -3001{suffix}，多为设备指纹未注册，可重试一次"
    return _rc_message(data)


# token_type 数值 → Cookie 键名（App 扫码 tokens 列表只给 token_type，不给键名）
_TOKEN_TYPE_KEYS = {
    # type=1 是登录源票：扫码通道实测可直接当 stoken 用（保持原行为）；
    # 密码/短信通道的 type=1 随后会在 _app_login_cookies 里挪到 src_token 再换 type=4。
    "1": "stoken",
    "2": "ltoken",
    # type=3 才是 bbs 域真正认的 stoken（signIn 打卡只认它）；
    # 早先没有这条映射，服务端若以数字 3 下发 stoken 会被 USEFUL_KEYS 过滤整条丢弃，
    # 只剩 exchange 换出的 type=4 票冒充 stoken，打卡恒 -100。
    "3": "stoken",
    "4": "cookie_token",
    "stoken": "stoken",
    "ltoken": "ltoken",
    "cookie_token": "cookie_token",
}


def _app_tokens_of(data: dict) -> dict:
    """取 App 扫码响应里的 tokens（兼容 dict 与 list 两种结构）。

    服务端结构为 [{"token_type": 1, "token": "..."}]，token_type 是数字，
    必须先映射为 stoken/ltoken/cookie_token 再做 USEFUL_KEYS 过滤，
    否则 stoken 会被整条丢弃（表现为扫码登录后账号只有 ltoken/cookie_token）。
    """
    out = {}
    payload = data or {}
    toks = payload.get("tokens")
    # 密码/短信登录返回的是 data.token（单个对象，token_type=1 只是登录源票，
    # 必须先经 ma-cn-session/app/exchange 换成 type=4 才是 stoken），
    # 扫码返回的是 data.tokens（列表）。只读 tokens 会让密码登录成功也判成「未返回票据」。
    if not toks:
        single = payload.get("token")
        if isinstance(single, dict):
            toks = [single]
        elif isinstance(single, str) and single:
            toks = [{"token_type": 1, "token": single}]
    pairs = []
    if isinstance(toks, dict):
        pairs = list(toks.items())
    elif isinstance(toks, list):
        for item in toks:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("token_type") or item.get("key")
            val = item.get("token") or item.get("value")
            if name is None or not isinstance(val, str) or not val:
                continue
            pairs.append((name, val))
    for k, v in pairs:
        if not isinstance(v, str) or not v:
            continue
        raw_k = str(k).strip().lower()
        key = _TOKEN_TYPE_KEYS.get(raw_k, str(k))
        if key not in USEFUL_KEYS:
            continue
        # 源票（type=1）只能在 stoken 位空着时先占位，绝不允许覆盖服务端下发的真
        # stoken（type=3 / name=stoken）；否则 bbs 域最终塞的是源票，打卡恒 -100。
        if key == "stoken" and raw_k == "1" and str(out.get("stoken") or "").strip():
            continue
        out[key] = v
    return out


# -------------------- 扫码登录：对齐 TeyvatGuide --------------------
# TG 实际链路（tco-gameLogin.vue + passportReq.ts + takumiReq.ts）：
# 1. POST passport-api .../ma-cn-passport/app/createQRLogin   body {}
#    → data.url = user.mihoyo.com/login-platform/mobile.html?...&token_types=1
# 2. POST .../ma-cn-passport/app/queryQRLoginStatus           body {ticket}
#    → data.status: Created / Scanned / Confirmed
#    Confirmed 时服务端给出 data.tokens 与 data.user_info{aid, mid}
# 3. 有 game_token 时走 takumiReq.game.stoken 换 stoken：
#    POST api-takumi .../ma-cn-session/app/getTokenByGameToken  {account_id, game_token}
# 4. stoken 再换 ltoken_v2 / cookie_token_v2，5 个键齐备才落库
# hk4e combo 通道（TG hk4eReq.loginQr）只在 createQRLogin 不可用时回落。

HK4E_QR_FETCH_URL = ("https://hk4e-sdk.mihoyo.com/hk4e_cn/"
                     "combo/panda/qrcode/fetch")
HK4E_QR_QUERY_URL = ("https://hk4e-sdk.mihoyo.com/hk4e_cn/"
                     "combo/panda/qrcode/query")
HK4E_APP_ID = "4"            # 4=原神；bbs=true 时同一码同时登录米游社
GAME_TOKEN_URL = ("https://api-takumi.mihoyo.com/account/"
                  "ma-cn-session/app/getTokenByGameToken")

_QR_CHANNEL = {}             # ticket -> "app" | "hk4e"，决定轮询走哪条通道


def _hk4e_post(url: str, body: dict, device: str) -> tuple:
    """hk4e combo 通道请求（回落用）。"""
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    headers = {
        "user-agent": CAPTURE_UA,
        "content-type": "application/json",
        "accept": "*/*",
        "x-rpc-app_version": BBS_VERSION,
        "x-rpc-client_type": "5",
        "x-rpc-device_id": device,
        "x-rpc-device_fp": mdev.device_fp() or device,
    }
    req = urllib.request.Request(url, data=raw.encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8")), resp.headers


def _gtoken_cookies(uid: str, game_token: str, device: str) -> dict:
    """TG takumiReq.game.stoken：game_token 换 stoken，换不到抛出真实原因。"""
    data, _ = _hk4e_post(GAME_TOKEN_URL,
                         {"account_id": uid, "game_token": game_token}, device)
    rc = data.get("retcode")
    if rc != 0:
        msg = data.get("message") or data.get("msg") or ""
        raise RuntimeError(f"retcode={rc} {msg}".strip())
    d = data.get("data") or {}
    token = d.get("token") or ""
    if not token:
        raise RuntimeError("响应未下发 stoken")
    ui = d.get("user_info") if isinstance(d.get("user_info"), dict) else {}
    ck = {"stoken": token}
    aid = str(ui.get("aid") or uid or "")
    mid = str(ui.get("mid") or "")
    if aid:
        ck["stuid"] = aid
        ck["ltuid_v2"] = aid
    if mid:
        ck["mid"] = mid
        ck["ltmid_v2"] = mid
    return ck


def create_qrcode(device: str, fp: str = "") -> tuple:
    """生成扫码二维码：TG 主链路 app/createQRLogin（url 已带 token_types=1）。"""
    try:
        data, hdrs = _app_post(APP_QR_CREATE_URL, "{}", device)
        d = data.get("data") or {}
        if data.get("retcode") == 0 and d.get("url") and d.get("ticket"):
            _QR_CHANNEL[d["ticket"]] = "app"
            return d["url"], d["ticket"]
        # 扫码接口若被下发人机验证要求，必须说清是"验证"而不是笼统的 retcode 报错，
        # 否则用户只会反复刷新二维码（扫码通道拿不到 verifier 的 session，无法就地弹极验）。
        _hint = _verify_hint(hdrs)
        app_err = (f"retcode={data.get('retcode')} {data.get('message') or ''}".strip()
                   + ("（%s）" % _hint if _hint else ""))
    except Exception as e:                        # noqa: BLE001
        app_err = str(e)

    try:
        data, _ = _hk4e_post(HK4E_QR_FETCH_URL,
                             {"app_id": HK4E_APP_ID, "device": device}, device)
        d = data.get("data") or {}
        url = d.get("url") or ""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        ticket = (q.get("ticket") or [d.get("ticket") or ""])[0]
        if data.get("retcode") == 0 and url and ticket:
            _QR_CHANNEL[ticket] = "hk4e"
            return url, ticket
        hk_err = f"retcode={data.get('retcode')} {data.get('message') or ''}".strip()
    except Exception as e:                        # noqa: BLE001
        hk_err = str(e)

    raise RuntimeError(f"生成二维码失败：app 通道 {app_err}；hk4e 通道 {hk_err}")


def _confirmed_cookies(data: dict, headers, device: str) -> dict:
    """Confirmed 后按 TG 顺序把票取全：data.tokens → Set-Cookie → game_token 换 stoken。"""
    d = data or {}
    ck = {}
    try:
        ck.update(_app_tokens_of(d))
    except Exception:                             # noqa: BLE001
        pass
    try:
        served = _extract_set_cookies(headers)
    except Exception:                             # noqa: BLE001
        served = {}
    for k, v in served.items():
        if v:
            ck.setdefault(k, v)

    ui = d.get("user_info") if isinstance(d.get("user_info"), dict) else {}
    aid = str(ui.get("aid") or ui.get("mid") or "")
    mid = str(ui.get("mid") or "")
    gtoken = d.get("token") or d.get("game_token") or ""
    if not (aid and gtoken):
        payload = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        raw = payload.get("raw") or ""
        if isinstance(raw, str) and "{" in raw:
            try:
                info = json.loads(raw)
            except Exception:                     # noqa: BLE001
                info = {}
            if isinstance(info, dict):
                aid = aid or str(info.get("account_id") or info.get("uid") or "")
                mid = mid or str(info.get("mid") or "")
                gtoken = gtoken or info.get("game_token") or info.get("token") or ""

    if not (ck.get("stoken") or ck.get("stoken_v2")) and aid and gtoken:
        try:
            ck.update(_gtoken_cookies(aid, gtoken, device))
        except Exception as e:                    # noqa: BLE001
            ck["__error__"] = f"扫码已确认但换 stoken 失败：{e}"

    if aid:
        ck.setdefault("stuid", aid)
        ck.setdefault("ltuid_v2", aid)
        ck.setdefault("account_id", aid)
    if mid:
        ck.setdefault("mid", mid)
        ck.setdefault("ltmid_v2", mid)
    ck["device_id"] = ck.get("device_id") or device

    if not (ck.get("stoken") or ck.get("stoken_v2")):
        ck.setdefault("__error__",
                      "扫码已确认但服务端未下发 stoken，请重新扫码")
        return ck
    ck.pop("__error__", None)
    return _fill_tokens_by_stoken(ck)


def _verify_hint(headers) -> str:
    """扫码通道的验证要求提示：响应头带 x-rpc-aigis / X-Rpc-Verify 时给出可操作文案。

    TG 的扫码链路（tco-gameLogin.vue）只处理 -106 过期，没有任何验证分支，
    说明扫码正常不需要人机验证；这里仅作策略变更时的兜底识别，
    避免把"需要验证"错报成普通 retcode 错误，让用户知道该切短信登录。
    """
    hdr = {}
    try:
        for k, v in (headers or {}).items():
            hdr[str(k).lower()] = v
    except Exception:                             # noqa: BLE001
        return ""
    if hdr.get("x-rpc-aigis"):
        return "服务端要求人机验证，扫码通道无法就地弹极验，请改用短信验证码登录"
    if hdr.get("x-rpc-verify"):
        return "服务端要求安全验证，扫码通道无法就地完成，请改用短信验证码登录"
    return ""


def _query_app(device: str, ticket: str) -> tuple:
    """TG passportReq.qrLogin.query：app/queryQRLoginStatus。"""
    body = json.dumps({"ticket": ticket}, ensure_ascii=False, separators=(",", ":"))
    try:
        data, headers = _app_post(APP_QR_QUERY_URL, body, device)
    except Exception:                             # noqa: BLE001
        return -1, None, {}
    rc = data.get("retcode")
    if rc != 0:
        if rc in (-106, -3501):
            return -3501, "expired", {}
        hint = _verify_hint(headers)
        if hint:
            return rc, None, {"__error__": f"扫码查询失败（retcode={rc}）：{hint}"}
        return rc, None, {}
    d = data.get("data") or {}
    status = str(d.get("status") or "").lower()
    if status in ("init", "created", ""):
        return 0, "created", {}
    if status == "scanned":
        return 0, "scanned", {}
    if status != "confirmed":
        return 0, status, {}
    _QR_CHANNEL.pop(ticket, None)
    return 0, "confirmed", _confirmed_cookies(d, headers, device)


def _query_hk4e(device: str, ticket: str) -> tuple:
    """TG hk4eReq.loginQr.state：combo/panda/qrcode/query（回落通道）。"""
    try:
        data, headers = _hk4e_post(HK4E_QR_QUERY_URL,
                                   {"app_id": HK4E_APP_ID, "device": device,
                                    "ticket": ticket}, device)
    except Exception:                             # noqa: BLE001
        return -1, None, {}
    rc = data.get("retcode")
    if rc == -106:
        return -3501, "expired", {}
    if rc != 0:
        return rc, None, {}
    d = data.get("data") or {}
    stat = str(d.get("stat") or "").lower()
    status = {"init": "created", "scanned": "scanned",
              "confirmed": "confirmed"}.get(stat, stat or "created")
    if status != "confirmed":
        return 0, status, {}
    _QR_CHANNEL.pop(ticket, None)
    return 0, "confirmed", _confirmed_cookies(d, headers, device)


def query_qr_status(device: str, ticket: str) -> tuple:
    """轮询扫码状态。返回 (retcode, status, cookies)，status ∈ created/scanned/confirmed。"""
    if _QR_CHANNEL.get(ticket, "app") == "hk4e":
        return _query_hk4e(device, ticket)
    return _query_app(device, ticket)


# -------------------- stoken 换票（对齐 TeyvatGuide + 胡桃工具箱） --------------------
# 两份参考实现的服务端协议完全一致：
#   TeyvatGuide  passportReq.exchangeWebToken
#   胡桃工具箱    Web/Hoyolab/Passport/PassportTokenExchange.cs
#                 + PassportClient.ExchangeTokenAsync
# 共同点（本项目照此固化）：
#   1. 源票固定 stoken(1)，目标只能是 ltoken(2) 或 cookie_token(4)；
#   2. body 里 < > & = ' 一律转义成 \u003c 等形式（SerializeBody）；
#   3. DS = md5("salt=&t=&r=&b=body&q=")，client_type=2 + app_id + sdk_version 2.44.0。
# 服务端没有反向通道：ma-cn-session/app/exchange 以 ltoken 为源恒返回 -3001，
# 所以 stoken 丢了只能重新登录补齐，绝不能靠 ltoken 反换。can_exchange() 会直接
# 拦下这类请求，不浪费一次网络调用，也避免以后再有人尝试踩同一个坑。
PASSPORT_EXCHANGE_URL = ("https://passport-api.mihoyo.com/account/"
                         "ma-cn-session/app/exchange")
PASSPORT_DS_SALT = "JwYDpKvLj6MrMqqYU6jTKF17KNO2PXoS"
PASSPORT_SDK_VERSION = "2.44.0"
TOKEN_TYPE_STOKEN = 1
TOKEN_TYPE_LTOKEN = 2
TOKEN_TYPE_COOKIE = 4
# 胡桃工具箱的 TokenKind 枚举（SToken=1 / LToken=2 / CookieToken=4），仅便于日志阅读
TOKEN_KIND_NAMES = {TOKEN_TYPE_STOKEN: "stoken",
                    TOKEN_TYPE_LTOKEN: "ltoken",
                    TOKEN_TYPE_COOKIE: "cookie_token"}
EXCHANGE_DST_ALLOWED = (TOKEN_TYPE_LTOKEN, TOKEN_TYPE_COOKIE)


def can_exchange(src_type: int, dst_type: int) -> bool:
    """换票白名单：只允许 stoken → ltoken / cookie_token（与胡桃硬编码一致）。"""
    return src_type == TOKEN_TYPE_STOKEN and dst_type in EXCHANGE_DST_ALLOWED


def _exchange_body(stoken: str, mid: str, dst: int,
                   src_type: int = TOKEN_TYPE_STOKEN) -> str:
    raw = json.dumps({"dst_token_type": dst,
                      "src_token": {"token": stoken,
                                    "token_type": src_type},
                      "mid": mid},
                     ensure_ascii=False, separators=(",", ":"))
    for ch in "<>&='\u2028\u2029":
        raw = raw.replace(ch, "\\u%04x" % ord(ch))
    return raw


def _exchange_headers(body: str, device: str) -> dict:
    t = int(time.time())
    r = "".join(random.choices(string.ascii_letters + string.digits, k=6))
    digest = hashlib.md5(
        f"salt={PASSPORT_DS_SALT}&t={t}&r={r}&b={body}&q=".encode("utf-8")
    ).hexdigest()
    return {
        "accept": "application/json",
        "content-type": "application/json",
        "DS": f"{t},{r},{digest}",
        "user-agent": CAPTURE_UA,
        "x-rpc-app_version": BBS_VERSION,
        "x-rpc-client_type": "2",
        "x-rpc-app_id": APP_ID,
        "x-rpc-device_id": device,
        "x-rpc-device_fp": mdev.device_fp() or device,
        "x-rpc-device_name": mdev.device_name(),
        "x-rpc-device_model": mdev.device_model(),
        "x-rpc-game_biz": "bbs_cn",
        "x-rpc-sdk_version": PASSPORT_SDK_VERSION,
        "x-rpc-account_version": PASSPORT_SDK_VERSION,
        "x-rpc-lifecycle_id": mdev.lifecycle_id(),
    }


def exchange_token(token: str, mid: str, dst: int, device: str = "",
                   src_type: int = TOKEN_TYPE_STOKEN) -> tuple:
    """通用换票入口（等价胡桃工具箱 PassportClient.ExchangeTokenAsync）。

    返回 (retcode, message, token)，成功为 (0, "OK", token)。
    源票类型默认 stoken；除 stoken → ltoken / cookie_token 之外的组合在本地
    直接拦下、不发请求（服务端没有反向通道，实测恒 -3001）。
    """
    if not (token and mid):
        return -1, "缺少源票或 mid", ""
    if not can_exchange(src_type, dst):
        return -1, ("不支持的换票方向 %s → %s"
                    % (TOKEN_KIND_NAMES.get(src_type, src_type),
                       TOKEN_KIND_NAMES.get(dst, dst))), ""
    device = device or mdev.device_id()
    body = _exchange_body(token, mid, dst, src_type)
    req = urllib.request.Request(PASSPORT_EXCHANGE_URL, data=body.encode("utf-8"),
                                 headers=_exchange_headers(body, device),
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return -1, f"HTTP {e.code}", ""
    except Exception as e:
        return -1, f"换票网络异常: {e}", ""
    retcode = data.get("retcode")
    if retcode != 0:
        return retcode, str(data.get("message") or ""), ""
    tok = (((data.get("data") or {}).get("token") or {}).get("token") or "")
    if not tok:
        return -1, "换票响应缺少有效凭证", ""
    return 0, "OK", tok


def exchange_token_by_stoken(stoken: str, mid: str, dst: int,
                             device: str = "") -> tuple:
    """兼容旧调用：以 stoken 为源换 ltoken / cookie_token。"""
    return exchange_token(stoken, mid, dst, device, TOKEN_TYPE_STOKEN)

def _fill_tokens_by_stoken(cookies: dict, src_token: str = "",
                           src_type: int = TOKEN_TYPE_STOKEN) -> dict:
    """用登录直发的 type=1 源票换出 ltoken_v2（type=2）与 cookie_token_v2（type=4）。

    实测结论（2026-12-21 对齐 TeyvatGuide）：
    - type=1 源票（登录响应 data.token）本身就是打卡可用的 stoken，直接占据 stoken 位；
    - type=4（dst=4）只是 cookie_token_v2，有效期约 2 天，**不得**写进 stoken 位（打卡恒 -100）；
    - type=2（dst=2）是 ltoken_v2，有效期 1 年，用来续期。
    缺哪个换哪个，失败不阻断登录。已齐全则一个请求都不发（避免 -3101 限流）。
    """
    ck = dict(cookies or {})
    if not src_token:
        src_token = str(ck.get("src_token") or "").strip()
        if src_token:
            try:
                src_type = int(ck.get("src_token_type") or TOKEN_TYPE_STOKEN)
            except Exception:
                src_type = TOKEN_TYPE_STOKEN
        else:
            # 兼容旧数据与扫码通道：没有单独源票时，拿现有 stoken 当源（历史行为）
            src_token = str(ck.get("stoken") or ck.get("stoken_v2") or "")
    mid = ck.get("mid") or ck.get("stuid") or ck.get("ltuid_v2") or ""
    if not (src_token and mid):
        return ck
    device = ck.get("device_id") or mdev.device_id()
    if not ck.get("ltoken_v2"):
        rc, _msg, tok = exchange_token(src_token, mid, TOKEN_TYPE_LTOKEN, device, src_type)
        if rc == 0:
            ck["ltoken_v2"] = tok
    # exchange 换出的 type=4 票只能当 cookie_token_v2 / ltoken_v2 用：打卡接口认登录
    # 直发的 type=1 原票，type=4 塞进 stoken 位恒 -100（2026-12-21 实测）。此处永不写 stoken。
    if not ck.get("cookie_token_v2"):
        rc, _msg, tok = exchange_token(src_token, mid, TOKEN_TYPE_COOKIE, device, src_type)
        if rc == 0:
            ck["cookie_token_v2"] = tok
    if not ck.get("ltuid_v2"):
        ck["ltuid_v2"] = ck.get("stuid") or mid
    if not ck.get("account_id_v2"):
        ck["account_id_v2"] = ck.get("stuid") or mid
    if not ck.get("ltmid_v2"):
        ck["ltmid_v2"] = mid
    return ck


def _web_src_token(payload: dict) -> str:
    """从 Web 登录响应里取 type=1 源票（真票在 data.token.token）。

    data.login_ticket 恒为空字符串，只认它会让 Web 回落取票分支 100% 失效；
    但 login_ticket 仍保留为兜底，换不到源票时再用。
    """
    if not isinstance(payload, dict):
        return ""
    tok = payload.get("token")
    if isinstance(tok, dict):
        try:
            token_type = int(tok.get("token_type") or 0)
        except Exception:
            token_type = 0
        val = str(tok.get("token") or "").strip()
        if val and token_type in (0, TOKEN_TYPE_STOKEN):
            return val
        return ""
    if isinstance(tok, str):
        return tok.strip()
    return ""


def _apply_web_src(cookies: dict, payload: dict) -> dict:
    """把 Web 登录响应的 type=1 源票落到 src_token，并让它占据空的 stoken 位。

    type=1 原票本身可直接打卡；网页登录没有别的 stoken 来源，exchange 换出的
    type=4 只能当 cookie_token_v2，写进 stoken 位会恒 -100。
    """
    ck = dict(cookies or {})
    src = _web_src_token(payload)
    if src:
        ck["src_token"] = src
        ck.setdefault("src_token_type", str(TOKEN_TYPE_STOKEN))
        if not str(ck.get("stoken") or "").strip():
            ck["stoken"] = src
            ck["stoken_v2"] = src
    return ck


def fill_tokens_by_stoken(cookies: dict) -> dict:
    """对外入口：补齐 ltoken_v2 / cookie_token_v2，供登录收口处调用。"""
    return _fill_tokens_by_stoken(cookies)

def refresh_tokens(cookies: dict) -> dict:
    """胡桃式续期入口：以 stoken 为源，缺 ltoken_v2 / cookie_token_v2 就补哪个。

    等价胡桃工具箱 GetLTokenBySTokenAsync / GetCookieAccountAccountInfoBySTokenAsync
    的用途。stoken 本身无法由 ltoken 反换，缺失只能重新登录（见上方模块注释）。
    """
    return _fill_tokens_by_stoken(cookies)


# -------------------- 短信验证码登录 --------------------
def _verifier_headers(device_id: str, fp: str, aigis: str = "",
                      lifecycle_id: str = "") -> dict:
    """通行证 Web 登录请求头。

    实测（user.miyoushe.com/login-platform 抓包）要求 app_id=dw9y09jqjpxc、
    client_type=4、game_biz=plat_cn、sdk_version=2.57.0、x-rpc-source=v2.webLogin，
    并携带 device_id / device_fp / lifecycle_id；UA 必须是浏览器 UA（App UA 会被判非法）。
    """
    if not lifecycle_id:
        lifecycle_id = mdev.lifecycle_id()
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": UA,
        "x-rpc-app_id": WEB_APP_ID,
        "x-rpc-client_type": "4",
        "x-rpc-game_biz": WEB_GAME_BIZ,
        "x-rpc-sdk_version": WEB_SDK_VERSION,
        "x-rpc-source": "v2.webLogin",
        "x-rpc-device_id": device_id,
        "x-rpc-device_fp": fp,
        "x-rpc-device_name": mdev.device_name(),
        "x-rpc-device_model": mdev.device_model(),
        "x-rpc-device_os": mdev.device_os().replace(" ", "%20"),
        "x-rpc-lifecycle_id": lifecycle_id,
        "x-rpc-aigis": aigis or "",
        "x-rpc-mi_referrer": WEB_LOGIN_PAGE + "#/login/captcha",
        "Origin": "https://user.miyoushe.com",
        "Referer": "https://user.miyoushe.com/",
    }


def _verifier_post_full(url: str, body: dict, device_id: str, fp: str,
                        aigis: str = "", lifecycle_id: str = "") -> tuple:
    """同 _verifier_post，但额外返回响应头。

    密码登录命中风控时 retcode=-3235，唯一的验证入口是响应头 X-Rpc-Verify，
    只拿 body 会让风控信息彻底丢掉，所以这里把头也带出来。
    返回 (data, cookies, headers)，异常时 headers 为空字典。
    """
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers=_verifier_headers(device_id, fp, aigis, lifecycle_id),
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            cookies = _extract_set_cookies(resp.headers)
            headers = dict(resp.headers.items())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8")[:120]
        except Exception:
            pass
        return {"retcode": -1,
                "message": f"HTTP {e.code} {detail}".strip()}, {}, {}
    except Exception as e:
        return {"retcode": -1, "message": f"网络异常: {e}"}, {}, {}
    return data, _pick_cookies(cookies), headers


def _verifier_post(url: str, body: dict, device_id: str, fp: str,
                   aigis: str = "", lifecycle_id: str = "") -> tuple:
    data, cookies, _headers = _verifier_post_full(
        url, body, device_id, fp, aigis, lifecycle_id)
    return data, cookies


def _rc_message(data: dict) -> str:
    """把接口返回转成用户可读文案（优先服务端 message，其次错误码释义）。"""
    rc = data.get("retcode")
    msg = data.get("message") or data.get("msg") or ""
    if msg and msg not in ("OK", "ok"):
        return msg
    hint = RETCODE_HINTS.get(rc)
    if hint:
        return hint
    return msg or f"retcode={rc}"


def parse_aigis_header(raw) -> dict:
    """解析 x-rpc-aigis 响应头，对齐 TG 的 `JSON.parse(aigisData)`。

    TG（useLoginFlow.ts）拿到的是这样一个 JSON：
        {"session_id": "...", "data": "{\"gt\":\"...\",\"challenge\":\"...\"}"}
    其中 data 是字符串形式的极验参数（v3 有 challenge，v4 只有 gt + risk_type）。
    返回 {session_id, params(dict), raw(str)}，解析失败时 params 为空。
    """
    if isinstance(raw, (dict, list)):
        return {"session_id": "", "params": {}, "raw": json.dumps(raw, ensure_ascii=False)}
    text = str(raw or "").strip()
    if not text:
        return {"session_id": "", "params": {}, "raw": ""}
    session_id, params = "", {}
    try:
        outer = json.loads(text)
    except Exception:
        outer = None
    if isinstance(outer, dict):
        session_id = str(outer.get("session_id") or "")
        inner = outer.get("data")
        if isinstance(inner, dict):
            params = inner
        elif isinstance(inner, str):
            try:
                parsed = json.loads(inner)
                if isinstance(parsed, dict):
                    params = parsed
            except Exception:
                params = {}
    if not params and ("gt=" in text or "challenge=" in text):
        # 兜底：服务端偶尔直接给 query 串（gt=..&challenge=..），不是 JSON
        try:
            import urllib.parse as _up
            q = _up.parse_qs(text.lstrip("?"))
            params = {k: (v[0] if v else "") for k, v in q.items()}
        except Exception:
            params = {}
    return {"session_id": session_id, "params": params, "raw": text}


def build_aigis(session_id: str, validate) -> str:
    """按 TG 的写法拼 aigis：`${session_id};${btoa(JSON.stringify(gtRes))}`。

    validate 是极验回调拿到的结果对象（v3 的三个 geetest_ 字段，
    v4 的 lot_number / captcha_output / pass_token / gen_time）。
    """
    payload = validate if isinstance(validate, dict) else {}
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    b64 = base64.b64encode(body.encode("utf-8")).decode()
    return f"{session_id};{b64}"


def send_sms_captcha(phone: str, aigis: str = "") -> dict:
    """发送米游社短信验证码（App 通道 createLoginCaptcha，对齐 TeyvatGuide）。

    请求头 / 请求体与 TG 一字不差：passport-api.mihoyo.com 域、client_type=2、
    App 移动 UA，body 只有 RSA 加密的 area_code 与 mobile（不带 _t、不带 Origin）。
    返回 {ok, retcode, message, aigis, need_verify, throttled, ...}。

    need_verify 的判定与 TG 的 useLoginFlow.tryGetCaptcha 完全一致：
    只看响应头有没有 x-rpc-aigis，有才说明服务端要求人机验证，
    此时把 session_id 与极验参数交回界面弹极验，验证完成后用
    build_aigis() 拼出 aigis 再调用一次本函数。错误码不再当作验证信号。
    """
    device_id = mdev.device_id()
    body = {"area_code": _rsa_encrypt("+86"), "mobile": _rsa_encrypt(phone)}
    data, _cookies, resp_headers = _app_captcha_post(
        APP_CREATE_CAPTCHA_URL, body, device_id, _app_login_fp(device_id),
        aigis=aigis, with_biz=True)
    rc = data.get("retcode")
    d = data.get("data") if isinstance(data.get("data"), dict) else {}
    # TG：const aigisData = resp.headers.get("x-rpc-aigis"); 没有就当作普通失败
    raw_aigis = ""
    try:
        raw_aigis = (resp_headers or {}).get("x-rpc-aigis") or ""
    except Exception:
        raw_aigis = ""
    if not raw_aigis and isinstance(d.get("aigis"), (str, dict)):
        raw_aigis = d.get("aigis") or ""   # 服务端偶尔把它放进 body
    aigis_info = parse_aigis_header(raw_aigis)
    # 发码成功会下发 action_type，登录时必须原样回传，否则服务端回 -3001
    action_type = str(d.get("action_type") or "")
    if rc == 0 and action_type:
        _CAPTCHA_ACTION_TYPE[0] = action_type
    return {
        "ok": rc == 0,
        "retcode": rc,
        "message": _rc_message(data),
        "aigis": aigis_info["raw"],
        "session_id": aigis_info["session_id"],
        "gt_params": aigis_info["params"],
        "action_type": action_type,
        "need_verify": bool(aigis_info["raw"]),
        "throttled": rc == -3101,
    }


def login_by_captcha(phone: str, code: str, action_type: str = "",
                     aigis: str = "") -> dict:
    """短信验证码登录：只走 App 通道（对齐 TeyvatGuide loginByMobileCaptcha）。

    请求体 {area_code, mobile, action_type, captcha}（前两项 RSA 加密），
    请求头与发码同一套精简 App 头，成功时直接下发 stoken；
    失败即失败，不再回落 Web 通道（Web 链路只发 ltoken_v2，米游币打卡用不了）。
    返回 {ok, retcode, message, cookies, ltuid, has_stoken, stoken_note, via}。
    """
    # TG 的 action_type 来自发码响应 data.action_type，调用方不传时用最近一次发码的值
    if not action_type:
        action_type = _CAPTCHA_ACTION_TYPE[0]
    return app_login_by_captcha(phone, code, action_type, aigis)


# -------------------- App 通道登录（唯一能直发 stoken 的登录方式） --------------------
# 实测（2026-11）：passport 的 app/loginByPassword 用与 createQRLogin 同一套 App 头
# （app_id=bll8iq97cem8 + client_type=3 + x4 DS + RSA 密文 + is_crypto）时，
# 参数校验通过（假账号回 -3101 限流而非 -3001 参数不合法），说明接口结构可用；
# 而 web/loginByPassword 与 web/loginByMobileCaptcha 只下发 ltoken_v2 + cookie_token_v2，
# 没有 stoken 米游币打卡就永远 -100。所以登录收口顺序统一为「先 App，失败回落 Web」。
APP_LOGIN_PWD_URL = ("https://passport-api.mihoyo.com/account/"
                     "ma-cn-passport/app/loginByPassword")
APP_LOGIN_CAPTCHA_URL = ("https://passport-api.mihoyo.com/account/"
                         "ma-cn-passport/app/loginByMobileCaptcha")
# 发码与验证码登录严格对齐 TeyvatGuide（src/request/passportReq.ts 的
# createLoginCaptcha / loginByMobileCaptcha）：同域 App 通道、client_type=2、
# app_id=bll8iq97cem8、只带 device 四件套，不带 DS / sdk_version / x-rpc-source /
# mi_referrer，UA 用 App 移动端 UA。服务端据此按米游社 App 处理，登录直接下发 stoken。
APP_CREATE_CAPTCHA_URL = ("https://passport-api.mihoyo.com/account/"
                          "ma-cn-verifier/verifier/createLoginCaptcha")
TG_APP_UA = f"Mozilla/5.0 (Linux; Android 12) Mobile miHoYoBBS/{BBS_VERSION}"
# 发码成功返回的 action_type，登录接口必须原样回传（TG 由调用链透传，这里缓存一份）
_CAPTCHA_ACTION_TYPE = [""]


def _app_captcha_headers(device_id: str, fp: str, aigis: str = "",
                         with_biz: bool = False) -> dict:
    """验证码链路请求头：字段与 TG 完全一致，只保留必要的 App 头。"""
    headers = {
        "x-rpc-app_version": BBS_VERSION,
        "x-rpc-client_type": APP_LOGIN_CLIENT_TYPE,
        "x-rpc-app_id": APP_ID,
        "x-rpc-device_fp": fp or device_id,
        "x-rpc-device_name": mdev.device_name(),
        "x-rpc-device_id": device_id,
        "x-rpc-device_model": mdev.device_model(),
        "user-agent": TG_APP_UA,
    }
    # TG 传的是 undefined，axios 会整条丢掉该头；这里同样不发空头，
    # 免得风控把「存在但为空」的 x-rpc-aigis 当成非法挑战
    if aigis:
        headers["x-rpc-aigis"] = aigis
    # 发码接口比登录接口多这三个头（TG 里写死在 createLoginCaptcha 的 header 中）
    if with_biz:
        headers["content-type"] = "application/json"
        headers["referer"] = "https://user.miyoushe.com/"
        headers["x-rpc-game_biz"] = "hk4e_cn"
    return headers


def _app_captcha_post(url: str, body: dict, device_id: str, fp: str,
                      aigis: str = "", with_biz: bool = False) -> tuple:
    """App 通道 POST（无 DS 签名），返回 (data, cookies, 响应头)。"""
    raw_body = json.dumps(body, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        url, data=raw_body,
        headers=_app_captcha_headers(device_id, fp, aigis, with_biz),
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            cookies = _extract_set_cookies(resp.headers)
            resp_headers = resp.headers
    except urllib.error.HTTPError as e:
        # 风控挑战常见于非 200 响应，body 与 x-rpc-aigis 头都要保住，否则拿不到极验数据
        raw = ""
        try:
            raw = e.read().decode("utf-8")
        except Exception:
            pass
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"retcode": -1,
                      "message": f"HTTP {e.code} {raw[:120]}".strip()}
        return parsed, {}, e.headers
    except Exception as e:
        return {"retcode": -1, "message": f"网络异常: {e}"}, {}, {}
    return data, _pick_cookies(cookies), resp_headers


def _app_login_cookies(data: dict, headers, device_id: str) -> dict:
    """把 App 登录响应整理成可入库 Cookie（Set-Cookie + data.tokens 双来源）。

    注意 data.token（单对象）下发的 token_type=1 是**源票**，不是 stoken：
    这里只把它存进 src_token，真正的 stoken 由 _fill_tokens_by_stoken 换 type=4 得到。
    """
    cookies = _extract_set_cookies(headers)
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    single = payload.get("token") if isinstance(payload.get("token"), dict) else {}
    try:
        single_type = int(single.get("token_type") or 0)
    except Exception:
        single_type = 0
    single_tok = str(single.get("token") or "").strip()
    if not single_tok and isinstance(payload.get("token"), str) and payload["token"].strip():
        single_tok = payload["token"].strip()
        single_type = TOKEN_TYPE_STOKEN
    for k, v in _app_tokens_of(payload).items():
        cookies.setdefault(k, v)
    # 实测（2026-11-25）：type=1 单票本身就能当 stoken 用，bbs signIn 返回 retcode=0；
    # 而 exchange 换出的 type=4 票塞进 stoken 位打卡恒 -100。因此这里必须让 type=1
    # 占据 stoken 位并覆盖账号里的旧 type=4 假票，同时另存一份到 src_token 备用。
    # 仅当服务端同时下发 type=3（bbs 域真 stoken）时，type=1 不得覆盖它。
    if single_tok and single_type == TOKEN_TYPE_STOKEN:
        # 无条件覆盖：账号文件里的旧票若已被换票污染成 type=4，必须被本次登录的
        # type=1 原票顶掉，否则打卡继续 -100。
        cookies["stoken"] = single_tok
        cookies["stoken_v2"] = single_tok
        cookies.setdefault("src_token", single_tok)
        cookies.setdefault("src_token_type", str(single_type))
    # 密码登录还会单独给 login_ticket（有的账号没有），仅作 Cookie 字段留存，不再用于换 stoken
    _lt = payload.get("login_ticket")
    if isinstance(_lt, str) and _lt:
        cookies.setdefault("login_ticket", _lt)
    ui = payload.get("user_info") if isinstance(payload.get("user_info"), dict) else {}
    aid = str(ui.get("aid") or payload.get("aid") or "")
    uid = str(ui.get("uid") or payload.get("uid") or "")
    mid = str(ui.get("mid") or payload.get("mid") or "")
    if aid:
        cookies.setdefault("stuid", aid)
        cookies.setdefault("ltuid", aid)
        cookies.setdefault("ltuid_v2", aid)
        cookies.setdefault("account_id", aid)
        cookies.setdefault("account_id_v2", aid)
    elif uid:
        cookies.setdefault("stuid", uid)
        cookies.setdefault("ltuid", uid)
        cookies.setdefault("ltuid_v2", uid)
    if mid:
        cookies.setdefault("mid", mid)
        cookies.setdefault("ltmid_v2", mid)
    picked = _pick_cookies(cookies)
    # 诊断留痕：只记录服务端下发的 token_type 分布与最终键名，不写任何令牌值。
    # 打卡恒 -100 时靠这行判断服务端到底给没给 type=3（真 stoken）。
    try:
        _types = []
        for _t in (payload.get("tokens") or []):
            if isinstance(_t, dict):
                _types.append(str(_t.get("token_type") or _t.get("name") or "?"))
        if single_type:
            _types.insert(0, "1(single)")
        _login_trace("app tokens: types=%s keys=%s stoken=%s" % (
            ",".join(_types) or "-", ",".join(sorted(picked.keys())),
            bool(str(picked.get("stoken") or "").strip())))
    except Exception:
        pass
    # 只有真 stoken（type=4）才同步 stoken_v2；源票不进 stoken 位，避免 has_stoken 误报
    if picked.get("stoken") and not picked.get("stoken_v2"):
        picked["stoken_v2"] = picked["stoken"]
    picked.setdefault("device_id", device_id)
    if picked.get("stuid"):
        picked.setdefault("ltuid", picked["stuid"])
        picked.setdefault("ltuid_v2", picked["stuid"])
        picked.setdefault("account_id_v2", picked["stuid"])
    if picked.get("mid"):
        picked.setdefault("ltmid_v2", picked["mid"])
    return picked


def app_login_by_password(account: str, password: str) -> dict:
    """App 通道密码登录：成功时直接带 stoken，失败返回 ok=False 供上层回落 Web。"""
    left = _app_login_cooldown_left()
    if left > 0:
        return {"ok": False, "retcode": -3101, "cooldown": True,
                "message": f"App 通道冷却中（还需 {left} 秒），冷却期内只用普通登录态",
                "cookies": {}, "ltuid": "", "via": "app"}
    _app_login_mark()
    device_id = mdev.device_id()
    device_fp = _app_login_fp(device_id)
    body = json.dumps({"account": _rsa_encrypt(account),
                       "password": _rsa_encrypt(password),
                       "is_crypto": True}, separators=(",", ":"))
    try:
        data, headers = _app_post_pwd(APP_LOGIN_PWD_URL, body, device_id, device_fp)
    except Exception as e:
        return {"ok": False, "retcode": -1, "message": f"App 通道登录异常: {e}",
                "cookies": {}, "ltuid": "", "via": "app"}
    rc = data.get("retcode")
    if rc != 0:
        out = {"ok": False, "retcode": rc, "message": _app_login_rc_message(rc, data),
               "cookies": {}, "ltuid": "", "via": "app"}
        # -3235：风控拦截，验证信息只在响应头 X-Rpc-Verify，就地解析成可操作的验证状态，
        # 上层据此弹短信验证码输入框；这里不重试、也不回落 Web（没票一样过不去）。
        if rc == -3235:
            risk = risk_from_headers(headers)
            if risk:
                out["need_risk_verify"] = True
                out["risk"] = risk
        return out
    cookies = _app_login_cookies(data, headers, device_id)
    # 登录下发的是 type=1 原票（存 src_token），它本身就是可打卡的 stoken
    if not (cookies.get("src_token") or cookies.get("stoken")
            or cookies.get("stoken_v2")):
        return {"ok": False, "retcode": rc,
                "message": "App 通道登录未返回任何票据", "cookies": {}, "ltuid": "",
                "via": "app"}
    cookies = _fill_tokens_by_stoken(cookies)
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or cookies.get("stuid") or "")
    _has_st = bool(str(cookies.get("stoken") or cookies.get("stoken_v2") or "").strip())
    return {"ok": True, "retcode": 0,
            "message": "登录成功" if _has_st else "登录成功，但未换到 stoken",
            "cookies": cookies, "ltuid": ltuid, "via": "app",
            "has_stoken": _has_st,
            "stoken_note": ("已用登录源票换到 stoken" if _has_st else
                            "已登录，但换 stoken 未成功（多为 -3101 限流），米游币打卡暂不可用")}


def app_login_by_captcha(phone: str, code: str, action_type: str = "",
                         aigis: str = "") -> dict:
    """App 通道短信验证码登录（TG 同款请求头 / 请求体），成功即含 stoken。"""
    # 带 aigis 说明这是通过人机验证后的同一次尝试的重试，不该被本地冷却挡住
    left = 0 if aigis else _app_login_cooldown_left()
    if left > 0:
        return {"ok": False, "retcode": -3101, "cooldown": True,
                "message": f"App 通道冷却中（还需 {left} 秒），冷却期内只用普通登录态",
                "cookies": {}, "ltuid": "", "via": "app"}
    _app_login_mark()
    device_id = mdev.device_id()
    device_fp = _app_login_fp(device_id)
    body = {"area_code": _rsa_encrypt("+86"),
            "mobile": _rsa_encrypt(phone),
            "action_type": action_type,
            "captcha": str(code)}
    try:
        data, resp_cookies, resp_headers = _app_captcha_post(
            APP_LOGIN_CAPTCHA_URL, body, device_id, device_fp, aigis=aigis)
    except Exception as e:
        return {"ok": False, "retcode": -1, "message": f"App 通道登录异常: {e}",
                "cookies": {}, "ltuid": "", "via": "app"}
    rc = data.get("retcode")
    if rc != 0:
        # 与发码同一套判定：只有响应头 x-rpc-aigis 才是人机验证要求
        raw_aigis = ""
        try:
            raw_aigis = (resp_headers or {}).get("x-rpc-aigis") or ""
        except Exception:
            raw_aigis = ""
        aigis_info = parse_aigis_header(raw_aigis)
        return {"ok": False, "retcode": rc, "message": _app_login_rc_message(rc, data),
                "cookies": {}, "ltuid": "", "via": "app",
                "aigis": aigis_info["raw"],
                "session_id": aigis_info["session_id"],
                "gt_params": aigis_info["params"],
                "need_verify": bool(aigis_info["raw"])}
    # 第二个返回值是 Set-Cookie，第三个才是响应头（此前两者名实错位，丢了 Set-Cookie）
    cookies = _app_login_cookies(data, resp_headers, device_id)
    for _k, _v in (resp_cookies or {}).items():
        cookies.setdefault(_k, _v)
    if not (cookies.get("src_token") or cookies.get("stoken")
            or cookies.get("stoken_v2")):
        return {"ok": False, "retcode": rc,
                "message": "App 通道登录未返回任何票据", "cookies": {}, "ltuid": "",
                "via": "app"}
    cookies = _fill_tokens_by_stoken(cookies)
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or cookies.get("stuid") or "")
    _has_st = bool(str(cookies.get("stoken") or cookies.get("stoken_v2") or "").strip())
    return {"ok": True, "retcode": 0,
            "message": "登录成功" if _has_st else "登录成功，但未换到 stoken",
            "cookies": cookies, "ltuid": ltuid, "via": "app",
            "has_stoken": _has_st,
            "stoken_note": ("已用登录源票换到 stoken" if _has_st else
                            "已登录，但换 stoken 未成功（多为 -3101 限流），米游币打卡暂不可用")}


# -------------------- 密码登录风控验证（retcode=-3235）--------------------
# 密码登录命中风控时 loginByPassword 直接回 -3235 且 data=null，验证信息只放在
# 响应头 X-Rpc-Verify 里。必须按官方四步链补一次短信验证，风控解除后重登才出票：
#   1. markRiskAction              提交两个票据，标记要处理的风险
#   2. getActionTicketInfo         取验证方式（1=短信验证码）与被掩码的手机号
#   3. createMobileCaptchaBy...    下发短信验证码
#   4. verifyActionTicketPartly    提交用户输入的验证码
#   5. checkRiskVerified           下发 token_type=1 的票（真票在 data.token.token）
# 票据对应关系容易写反，这里固定为：
#   risk_ticket = X-Rpc-Verify 顶层 action_ticket   → markRiskAction 的 risk_ticket、checkRiskVerified 的 action_ticket
#   ticket      = verify_str.ticket（内层）          → markRiskAction 的 action_ticket、verifier 三个接口的 action_ticket
RISK_MARK_URL = PASSPORT_BASE + "account/ma-cn-passport/passport/markRiskAction"
RISK_INFO_URL = PASSPORT_BASE + "account/ma-cn-verifier/verifier/getActionTicketInfo"
RISK_SMS_URL = (PASSPORT_BASE +
                "account/ma-cn-verifier/verifier/createMobileCaptchaByActionTicket")
RISK_VERIFY_URL = (PASSPORT_BASE +
                   "account/ma-cn-verifier/verifier/verifyActionTicketPartly")
RISK_CHECK_URL = PASSPORT_BASE + "account/ma-cn-passport/app/checkRiskVerified"
RISK_ACTION_TYPE = "verify_for_component"
RISK_METHOD_SMS = 1
RISK_H5_REFERER = "https://user.mihoyo.com/"


def parse_verify_header(raw) -> dict:
    """解析 X-Rpc-Verify 响应头（密码登录 -3235 的唯一入口）。

    实测格式：{"action_ticket":"add1906…","verify_str":"{\\"ticket\\":\\"91c776…\\",
    \\"verify_type\\":\\"2\\",\\"risk_actions\\":[…]}"}，其中 verify_str 是二次编码的
    字符串。返回 {"ticket", "risk_ticket", "verify_type", "raw"}，解析不出返回 {}。
    """
    text = str(raw or "").strip()
    if not text:
        return {}
    try:
        outer = json.loads(text)
    except Exception:
        return {}
    if not isinstance(outer, dict):
        return {}
    risk_ticket = str(outer.get("action_ticket") or "")
    inner = outer.get("verify_str")
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except Exception:
            inner = {}
    if not isinstance(inner, dict):
        inner = {}
    ticket = str(inner.get("ticket") or "")
    verify_type = inner.get("verify_type")
    if not risk_ticket and not ticket:
        return {}
    return {"ticket": ticket, "risk_ticket": risk_ticket,
            "verify_type": verify_type, "raw": text}


def _risk_request(url: str, body=None, method: str = "POST",
                  h5: bool = False, with_headers: bool = False,
                  extra_headers=None) -> dict:
    """风控链请求：passport-api.mihoyo.com 域，App 设备头 + DS。

    verifier 三个接口额外要求 H5 浏览器 UA + user.mihoyo.com referer（文档实测），
    用 App UA 会被判非法；GET 的 DS 必须算在 query 上，否则直接 -3001。

    with_headers=True 时返回 (data, headers)：verifier 接口同样会用响应头
    x-rpc-aigis 要求先过极验，只读 body 会把这种"要验证"错报成普通失败码。
    extra_headers 用于回传 aigis 字符串（与 send_sms_captcha 一致走请求头）。
    """
    raw = (json.dumps(body, ensure_ascii=False, separators=(",", ":"))
           if body is not None else "")
    query = urllib.parse.urlsplit(url).query
    device = mdev.device_id()
    headers = {
        "user-agent": CAPTURE_UA,
        "accept": "*/*",
        "x-rpc-client_type": APP_LOGIN_CLIENT_TYPE,
        "x-rpc-app_version": BBS_VERSION,
        "x-rpc-sdk_version": BBS_VERSION,
        "x-rpc-account_version": BBS_VERSION,
        "x-rpc-app_id": APP_ID,
        "x-rpc-game_biz": "bbs_cn",
        "x-rpc-device_id": device,
        "x-rpc-device_fp": mdev.device_fp() or device,
        "x-rpc-device_name": mdev.device_name(),
        "x-rpc-device_model": mdev.device_model(),
        "DS": _ds_x4(raw, query),
        "content-type": "application/json",
    }
    if h5:
        headers["user-agent"] = UA
        headers["referer"] = RISK_H5_REFERER
        headers["origin"] = RISK_H5_REFERER.rstrip("/")
        headers["accept"] = "application/json, text/plain, */*"
    if extra_headers:
        for k, v in extra_headers.items():
            if v:
                headers[str(k).lower()] = v
    req = urllib.request.Request(
        url, data=(raw.encode("utf-8") if method.upper() == "POST" else None),
        headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return (data, resp.headers) if with_headers else data
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8")[:120]
        except Exception:
            pass
        err = {"retcode": -1, "message": f"HTTP {e.code} {detail}".strip()}
        return (err, e.headers) if with_headers else err
    except Exception as e:
        err = {"retcode": -1, "message": f"网络异常: {e}"}
        return (err, None) if with_headers else err


def risk_start(verify_raw) -> dict:
    """风控第 1–2 步：解析 X-Rpc-Verify → markRiskAction → getActionTicketInfo。

    返回验证状态字典（后续 risk_send_code / risk_finish 都用它作为入参）：
    {ok, ticket, risk_ticket, verify_method, mobile, aid, mid, message}
    """
    info = parse_verify_header(verify_raw)
    if not info:
        return {"ok": False, "message": "登录被风控拦截，但响应头里没有可用的验证信息"}
    ticket, risk_ticket = info.get("ticket") or "", info.get("risk_ticket") or ""
    state = {"ticket": ticket, "risk_ticket": risk_ticket,
             "verify_type": info.get("verify_type"),
             "verify_method": RISK_METHOD_SMS}
    if not ticket:
        state.update({"ok": False, "message": "风控验证票据缺失（verify_str.ticket 为空）"})
        return state
    mark = _risk_request(RISK_MARK_URL,
                         {"action_ticket": ticket, "risk_ticket": risk_ticket})
    if mark.get("retcode") != 0:
        state.update({"ok": False,
                      "message": "标记风控失败（%s）：%s" % (
                          mark.get("retcode"), mark.get("message") or "")})
        return state
    query = urllib.parse.urlencode({"action_ticket": ticket,
                                    "action_type": RISK_ACTION_TYPE})
    got = _risk_request(RISK_INFO_URL + "?" + query, None, "GET", h5=True)
    if got.get("retcode") != 0:
        state.update({"ok": False,
                      "message": "获取验证方式失败（%s）：%s" % (
                          got.get("retcode"), got.get("message") or "")})
        return state
    data = got.get("data") or {}
    vinfo = data.get("verify_info") or {}
    user = data.get("user_info") or {}
    methods = []
    for combo in (vinfo.get("verify_method_combinations") or []):
        for m in (combo.get("verify_methods") or []):
            try:
                m = int(m)
            except Exception:
                continue
            if m not in methods:
                methods.append(m)
    chosen = vinfo.get("chosen_methods") or []
    method = RISK_METHOD_SMS
    for m in (chosen or methods):
        try:
            method = int(m)
        except Exception:
            continue
        break
    state.update({"ok": True, "verify_method": method,
                  "mobile": str(user.get("mobile") or ""),
                  "aid": str(user.get("aid") or ""),
                  "mid": str(user.get("mid") or ""),
                  "status": str(vinfo.get("status") or ""),
                  "message": "已获取风控验证方式"})
    return state


def _risk_verify_payload(headers) -> dict:
    """verifier 接口要求人机验证时，把 x-rpc-aigis 头解析成 UI 能直接弹框的载荷。

    判定口径与 send_sms_captcha 完全一致：只看响应头有无 aigis，
    错误码本身不作为验证信号；没有 aigis 就返回空字典，不影响原有报错。
    """
    hdr = {}
    try:
        for k, v in (headers or {}).items():
            hdr[str(k).lower()] = v
    except Exception:                             # noqa: BLE001
        return {}
    raw = hdr.get("x-rpc-aigis") or ""
    if not raw:
        return {}
    info = parse_aigis_header(raw)
    if not info["raw"]:
        return {}
    return {"need_verify": True, "aigis": info["raw"],
            "session_id": info["session_id"], "gt_params": info["params"]}


def risk_send_code(state: dict, aigis: str = "") -> dict:
    """风控第 3 步：按 action_ticket 下发短信验证码。

    aigis 为空即首次发码；若返回 need_verify=True，说明服务端要求先过极验，
    UI 弹框拿到 validate 后用 build_aigis() 拼串回填 aigis 再调一次本函数。
    """
    ticket = str((state or {}).get("ticket") or "")
    if not ticket:
        return {"ok": False, "message": "缺少风控票据，无法发送验证码"}
    data, headers = _risk_request(
        RISK_SMS_URL,
        {"action_ticket": ticket, "action_type": RISK_ACTION_TYPE}, h5=True,
        with_headers=True, extra_headers={"x-rpc-aigis": aigis})
    rc = data.get("retcode")
    if rc != 0:
        out = {"ok": False, "retcode": rc,
               "message": "发送验证码失败（%s）：%s" % (rc, data.get("message") or "")}
        out.update(_risk_verify_payload(headers))
        return out
    return {"ok": True, "retcode": 0, "message": "验证码已发送",
            "mobile": (state or {}).get("mobile") or ""}


def risk_submit_code(state: dict, code: str, aigis: str = "") -> dict:
    """风控第 4–5 步：提交验证码 → checkRiskVerified 换出 token_type=1 的票。

    返回 {ok, login_ticket, aid, mid, message}。login_ticket 为本接口下发的
    会话票（真票在 data.token.token，data.login_ticket 字段恒为空）。
    提交码阶段同样可能被要求人机验证，aigis 用法与 risk_send_code 相同。
    """
    ticket = str((state or {}).get("ticket") or "")
    code = str(code or "").strip()
    if not ticket:
        return {"ok": False, "message": "缺少风控票据，无法提交验证码"}
    if not code:
        return {"ok": False, "message": "验证码为空"}
    try:
        method = int((state or {}).get("verify_method") or RISK_METHOD_SMS)
    except Exception:
        method = RISK_METHOD_SMS
    data, headers = _risk_request(
        RISK_VERIFY_URL,
        {"action_ticket": ticket, "action_type": RISK_ACTION_TYPE,
         "verify_method": method, "mobile_captcha": code}, h5=True,
        with_headers=True, extra_headers={"x-rpc-aigis": aigis})
    rc = data.get("retcode")
    if rc != 0:
        out = {"ok": False, "retcode": rc,
               "message": "验证码未通过（%s）：%s" % (rc, data.get("message") or "")}
        out.update(_risk_verify_payload(headers))
        return out
    risk_ticket = str((state or {}).get("risk_ticket") or "")
    if not risk_ticket:
        return {"ok": False, "message": "缺少顶层 action_ticket，无法换取登录票"}
    checked = _risk_request(RISK_CHECK_URL, {"action_ticket": risk_ticket})
    rc = checked.get("retcode")
    if rc != 0:
        return {"ok": False, "retcode": rc,
                "message": "验证已通过但换取登录票失败（%s）：%s" % (
                    rc, checked.get("message") or "")}
    body = checked.get("data") or {}
    token = body.get("token") or {}
    user = body.get("user_info") or {}
    tok = str(token.get("token") or "")
    if not tok:
        return {"ok": False, "retcode": rc, "message": "验证已通过但接口未下发登录票"}
    try:
        ttype = int(token.get("token_type") or 0)
    except Exception:
        ttype = 0
    # 风控态与正常态口径一致：checkRiskVerified 的 data 与 App 登录同构
    # （data.token 单对象 / data.tokens 列表 + token_type 数字），直接复用正常态的
    # _app_tokens_of 做 token_type→stoken/ltoken/cookie_token 映射，
    # 两态差别只在于风控态要先走完验证链才拿得到这份 data。
    mapped = _app_tokens_of(body)
    out = {"ok": True, "retcode": 0,
           "src_token": tok, "src_token_type": ttype, "token_type": ttype,
           "tokens": mapped,
           "aid": str(user.get("aid") or body.get("aid")
                      or (state or {}).get("aid") or ""),
           "mid": str(user.get("mid") or body.get("mid")
                      or (state or {}).get("mid") or ""),
           "message": "身份验证通过"}
    # 映射没能产出 stoken 时把票据留作 login_ticket 字段备查；login_ticket 换票路径已移除，
    # 不再用它补 stoken（token_types=3 换回的是 cookie_token 票种，会让打卡恒 -100）。
    if not mapped.get("stoken"):
        out["login_ticket"] = tok
    return out


def risk_from_headers(headers) -> dict:
    """从响应头里取 X-Rpc-Verify 并走完前两步，拿不到返回 {}。"""
    raw = ""
    try:
        for k, v in (headers or {}).items():
            if str(k).lower() == "x-rpc-verify":
                raw = v
                break
    except Exception:
        raw = ""
    if not str(raw or "").strip():
        return {}
    return risk_start(raw)


# -------------------- 密码登录（loginByPassword，RSA） --------------------
def login_by_password(phone: str, password: str) -> dict:
    """密码登录：先 App 通道（直发 stoken），失败再回落 Web 通道（login_ticket 兜底）。

    Web 通道 body {"account": RSA, "password": RSA, "is_crypto": True}；
    返回 {ok, retcode, message, cookies, ltuid, has_stoken, stoken_note, via}。

    命中风控（-3235）时额外返回 need_risk_verify=True 与 risk 状态字典，
    上层拿 risk 走 risk_send_code / risk_finish 完成短信验证后即可拿到 stoken。
    """
    _app = app_login_by_password(phone, password)
    _login_trace("pwd app: ok=%s retcode=%s cooldown=%s msg=%s" % (
        _app.get("ok"), _app.get("retcode"), _app.get("cooldown"),
        (_app.get("message") or "").replace("\n", " ")[:200]))
    if _app.get("ok"):
        return _app
    # 风控拦截：验证信息已经解析成可操作状态，直接交给上层弹验证框
    if _app.get("need_risk_verify"):
        return _app
    # App 通道是唯一能直发 stoken 的密码通道，失败原因必须留给上层展示：
    # 只回落到 Web 会让用户以为「登录成功」，实际打卡永远 -100。
    _app_rc = _app.get("retcode")
    _app_msg = _app.get("message") or ""
    print(f"[米游社登录] App 通道密码登录未通过：retcode={_app_rc} {_app_msg}；回落 Web 通道")
    device_id = mdev.device_id()
    body = {"account": _rsa_encrypt(phone),
            "password": _rsa_encrypt(password),
            "is_crypto": True}
    data, cookies, headers = _verifier_post_full(
        LOGIN_PWD_URL, body, device_id, _device_fp(device_id))
    if data.get("retcode") != 0:
        out = {"ok": False, "retcode": data.get("retcode"),
               "message": _rc_message(data), "cookies": {}, "ltuid": "",
               "app_retcode": _app_rc, "app_message": _app_msg}
        if data.get("retcode") == -3235:
            risk = risk_from_headers(headers)
            if risk:
                out["need_risk_verify"] = True
                out["risk"] = risk
        return out
    _payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    cookies = _normalize_tokens(cookies, _payload)
    cookies = {k: v for k, v in cookies.items() if k in USEFUL_KEYS}
    if not cookies.get("ltuid") and cookies.get("stuid"):
        cookies["ltuid"] = cookies["stuid"]
    if not cookies.get("ltuid_v2") and cookies.get("stuid"):
        cookies["ltuid_v2"] = cookies["stuid"]
    if not cookies.get("account_id_v2") and cookies.get("stuid"):
        cookies["account_id_v2"] = cookies["stuid"]
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    cookies["device_id"] = device_id
    cookies = _fill_cookie_token(cookies, device_id)
    # Web 登录的真票在 data.token.token（token_type=1）：它本身就是能打卡的 stoken，
    # 由 _apply_web_src 直接占 stoken 位，不再走 exchange / login_ticket 换票。
    cookies = _apply_web_src(cookies, _payload)
    if cookies.get("src_token"):
        cookies = _fill_tokens_by_stoken(cookies)
    _st = ensure_stoken(cookies)
    cookies = _st.get("cookies") or cookies
    _login_trace("pwd web: ltuid=%s has_stoken=%s note=%s app_rc=%s" % (
        ltuid, bool(_st.get("has_stoken")),
        (_st.get("reason") or "").replace("\n", " ")[:160], _app_rc))
    return {"ok": True, "retcode": 0, "message": "登录成功",
            "cookies": cookies, "ltuid": ltuid,
            "has_stoken": bool(_st.get("has_stoken")),
            "stoken_note": _st.get("reason", ""),
            "app_retcode": _app_rc, "app_message": _app_msg}


def _web_pwd_login_once(phone: str, password: str) -> dict:
    """Web 通道密码登录一次，返回 {retcode, data, cookies, headers, device_id}。"""
    device_id = mdev.device_id()
    body = {"account": _rsa_encrypt(phone),
            "password": _rsa_encrypt(password),
            "is_crypto": True}
    data, cookies, headers = _verifier_post_full(
        LOGIN_PWD_URL, body, device_id, _device_fp(device_id))
    return {"retcode": data.get("retcode"), "data": data, "cookies": cookies,
            "headers": headers, "device_id": device_id}


def risk_finish(risk: dict, code: str, phone: str = "",
                password: str = "", aigis: str = "") -> dict:
    """风控验证收口：提交验证码 → 取登录票 → 重新登录补齐完整 Cookie。

    风控态与正常态共用同一套取票映射（_app_tokens_of 按 token_type 归位）：
    checkRiskVerified 下发的 data 与 App 登录响应同构，验证通过后把 type=1 源票存
    src_token，再换出 type=4（stoken / cookie_token_v2）与 type=2（ltoken_v2）；
    映射不出任何票据时才退回 login_ticket 换票。
    风控解除后 Web 通道密码登录会直接 retcode=0 下发 ltoken_v2 / cookie_token_v2，
    因此再补一次完整登录覆盖，保证入库的 Cookie 是全套的。
    返回结构与 login_by_password 成功一致；验证码错误时原样带回 need_risk_verify，
    若服务端要求极验，则同时带回 aigis/session_id/gt_params 供 UI 弹框。
    """
    sub = risk_submit_code(risk, code, aigis)
    if not sub.get("ok"):
        out = {"ok": False, "retcode": sub.get("retcode"),
               "message": sub.get("message") or "验证未通过",
               "cookies": {}, "ltuid": "",
               "need_risk_verify": True, "risk": risk, "via": "risk"}
        if sub.get("need_verify"):
            out.update({"need_verify": True, "aigis": sub.get("aigis") or "",
                        "session_id": sub.get("session_id") or "",
                        "gt_params": sub.get("gt_params") or {}})
        return out
    cookies = {}
    device_id = mdev.device_id()
    src = str(sub.get("src_token") or "")
    try:
        src_type = int(sub.get("src_token_type") or 0)
    except Exception:
        src_type = 0
    tokens = dict(sub.get("tokens") if isinstance(sub.get("tokens"), dict) else {})
    if src and src_type == TOKEN_TYPE_STOKEN:
        # type=1 单票实测可直接当 stoken 打卡（signIn retcode=0），保留在 stoken 位，
        # 同时另存一份 src_token；若 tokens 里已有 type=3 真票则不动它。
        tokens.setdefault("stoken", src)
    ticket = str(sub.get("login_ticket") or "")
    aid = str(sub.get("aid") or (risk or {}).get("aid") or "")
    mid = str(sub.get("mid") or (risk or {}).get("mid") or "")
    note = "已通过短信身份验证"
    if tokens.get("stoken") or (src and src_type == TOKEN_TYPE_STOKEN):
        # 与正常态（App 通道 _app_login_cookies）同一口径：type=1 源票存 src_token，
        # 再由 exchange 换出 stoken（type=4）与 ltoken_v2 / cookie_token_v2。
        # 风控态与正常态的唯一差别在于：这份 data 要先走完验证链才拿得到。
        cookies = dict(tokens)
        cookies["device_id"] = device_id
        if src and src_type == TOKEN_TYPE_STOKEN:
            cookies["src_token"] = src
            cookies["src_token_type"] = str(src_type)
        if aid:
            cookies["ltuid"] = cookies["ltuid_v2"] = cookies["stuid"] = aid
            cookies["account_id_v2"] = aid
        if mid:
            cookies["mid"] = cookies["ltmid_v2"] = mid
        if cookies.get("stoken") and not cookies.get("stoken_v2"):
            cookies["stoken_v2"] = cookies["stoken"]
        if mid:
            cookies = _fill_tokens_by_stoken(cookies)
            if not str(cookies.get("stoken") or "").strip():
                note = "已通过短信身份验证，但未换到 stoken（多为 -3101 限流），请稍后扫码补票"
        else:
            note = "已通过短信身份验证并拿到源票，但缺少 mid，未能换出 stoken"
        _login_trace("risk src: type=%s aid=%s mid=%s keys=%s stoken=%s "
                     "ltoken_v2=%s cookie=%s"
                     % (src_type, aid, mid, ",".join(sorted(tokens)),
                        bool(cookies.get("stoken")),
                        bool(cookies.get("ltoken_v2")),
                        bool(cookies.get("cookie_token_v2"))))
    elif ticket:
        cookies = {"login_ticket": ticket, "device_id": device_id}
        if aid:
            cookies["ltuid"] = cookies["ltuid_v2"] = cookies["stuid"] = aid
        if mid:
            cookies["mid"] = cookies["ltmid_v2"] = mid
        _st = ensure_stoken(cookies)
        cookies = _st.get("cookies") or cookies
    # 风控态下重登 loginByPassword 极易被 -3101 限流叠加，只有在源票没换出
    # stoken、或 ltoken_v2 / cookie_token_v2 仍缺时才补一次完整登录。
    _need_retry = not (
        str(cookies.get("stoken") or cookies.get("stoken_v2") or "").strip()
        and cookies.get("ltoken_v2") and cookies.get("cookie_token_v2"))
    if phone and password and _need_retry:
        retry = _web_pwd_login_once(phone, password)
        if retry.get("retcode") == 0:
            _wpayload = (retry.get("data") or {}).get("data") or {}
            wc = _normalize_tokens(retry.get("cookies") or {}, _wpayload)
            wc = {k: v for k, v in wc.items() if k in USEFUL_KEYS}
            wc["device_id"] = retry.get("device_id") or mdev.device_id()
            wc = _fill_cookie_token(wc, wc["device_id"])
            wc = _apply_web_src(wc, _wpayload)
            if wc.get("src_token"):
                wc = _fill_tokens_by_stoken(wc)
            _st2 = ensure_stoken(wc)
            wc = _st2.get("cookies") or wc
            cookies.update({k: v for k, v in wc.items() if v})
            note = "已通过短信身份验证并重新登录"
        else:
            note = ("已通过短信身份验证，但重登未成功（%s）；"
                    "已用验证票换取可用凭据" % (retry.get("retcode"),))
    cookies = _fill_tokens_by_stoken(cookies)
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    has_st = bool(str(cookies.get("stoken") or cookies.get("stoken_v2") or "").strip())
    return {"ok": True, "retcode": 0, "message": note, "cookies": cookies,
            "ltuid": ltuid, "has_stoken": has_st, "via": "risk",
            "risk_verified": True,
            "stoken_note": note if has_st else "验证已通过，但本次未换到 stoken"}


# -------------------- 设备指纹（对齐 mihoyo_notes） --------------------
def _device_fp(device_id: str, cookie_str: str = "") -> str:
    """本机设备指纹（mihoyo_device 持久化，同一台电脑永恒不变）。

    旧实现每次都走 generate_fp(device_id, cookie_str, "")：fp_file 为空 →
    状态读写全部失败 → 每次都新建 seed 调 getFp，返回一个全新指纹，
    服务端据此把每次登录都当成新设备。现在统一返回本机指纹。
    """
    fp = mdev.device_fp()
    if fp:
        return fp
    from mihoyo_notes import generate_fp
    try:
        return generate_fp(device_id or mdev.device_id(), cookie_str, mdev.fp_file())
    except Exception:
        return ""


# -------------------- 登录成功入库（对齐 mihoyo_notes 账号存储） --------------------
def save_login_cookies(cookies: dict, display_name: str,
                       accounts_dir: str) -> dict:
    """把登录拿到的完整 Cookie 写入 accounts/<ltuid>.json（含 device_id / 指纹 / 游戏UID）。

    accounts_dir: 便签/签到共用目录 %APPDATA%\\AutoPilotKit\\accounts
    返回 {ltuid, name, file, uid, has_stoken}；失败抛 RuntimeError。
    """
    import mihoyo_notes
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    if not ltuid:
        raise RuntimeError("登录未返回 ltuid/ltuid_v2，无法写入账号存储")
    os.makedirs(accounts_dir, exist_ok=True)
    acc = dict(cookies)
    acc["ltuid_v2"] = ltuid
    acc.setdefault("_display_name", (display_name or "").strip() or ltuid)
    device_id = acc.get("device_id") or mdev.device_id()
    acc["device_id"] = device_id
    # 登录只拿到长期令牌（ltoken_v2 等），按胡桃做法现场换出 CookieToken 一并落库，
    # 否则 luna 签到会因缺 cookie_token 直接 -100。换不到不阻塞登录，如实记录。
    stoken_err = ""
    try:
        _et = ensure_cookie_token(acc, accounts_dir="", persist=False)
        if _et.get("ok"):
            acc.update(_et.get("added") or {})
        else:
            stoken_err = _et.get("reason") or ""
    except Exception as e:
        stoken_err = str(e)
    # 拉取米游社真实昵称/头像，覆盖登录时传入的占位名（如「未命名·8910」）；
    # 拿不到只打印原因，绝不阻断入库。
    try:
        _prof = fetch_user_profile(acc)
        _nick = str(_prof.get("nickname") or "").strip()
        if _nick:
            acc["_profile_name"] = _nick
            acc["_display_name"] = _nick
        if is_real_avatar(_prof.get("avatar_url")):
            acc["_avatar_url"] = _prof["avatar_url"]
    except Exception as e:
        print(f"[米游社昵称] {display_name} 获取失败：{e}")
    fp_file = os.path.join(accounts_dir, f".fp_{ltuid}.json")
    cookie_str = ";".join(f"{k}={v}" for k, v in acc.items()
                          if not k.startswith("_") and not k.startswith("challenge_")
                          and k not in ("src_token", "src_token_type"))
    fp = mihoyo_notes.generate_fp(device_id, cookie_str, fp_file)
    uid = ""
    uid_err = ""
    try:
        uid = mihoyo_notes.get_game_uid(acc, device_id, fp, fp_file)
    except Exception as e:
        uid_err = str(e)
    if uid:
        acc["_game_uid"] = uid
    path = os.path.join(accounts_dir, f"{ltuid}.json")
    mihoyo_notes.save_account_json(path, acc)
    has_stoken = bool(acc.get("stoken") or acc.get("stoken_v2"))
    # 米游币打卡只认含 stoken 的 Cookie：把落库结果打进日志，
    # 扫码出来到底带没带 stoken 一眼可见，省得事后靠签到现在猜。
    if not has_stoken:
        print(f"[米游社登录] {acc['_display_name']} 未拿到 stoken"
              f"（本次登录只有 ltoken/cookie_token），米游币打卡将无法执行；"
              f"请改用扫码 / 手机验证码登录，让服务端直发 type=1 原票占位")
    else:
        print(f"[米游社登录] {acc['_display_name']} 已拿到 stoken，米游币打卡可用")
    return {
        "ltuid": ltuid,
        "name": acc["_display_name"],
        "file": path,
        "uid": uid,
        "uid_err": uid_err,
        "has_stoken": has_stoken,
        "has_cookie_token": bool(acc.get("account_id") and acc.get("cookie_token")),
        "cookie_token_err": stoken_err,
    }


# ==================== 账号凭据链（对齐胡桃 CookieExtension）====================
# 胡桃把账号凭据分两层：SToken（长期，stoken+stuid+mid）用于刷新；CookieToken
# （account_id + cookie_token）才是 luna 签到等接口唯一认的凭据。
# 扫码/密码/短信登录只拿到 ltoken_v2 这类长期令牌，需要现场用 SToken 换出 CookieToken；
# 换不到时如实报错（绝不伪造 token），提示用户重新登录。
STOKEN_COOKIE_TOKEN_URLS = (
    PASSPORT_BASE + "account/auth/api/getCookieAccountInfoBySToken",
    "https://api-takumi.mihoyo.com/account/auth/api/getCookieAccountInfoBySToken",
)
STOKEN_LTOKEN_URLS = (
    PASSPORT_BASE + "account/auth/api/getLTokenBySToken",
    "https://api-takumi.mihoyo.com/account/auth/api/getLTokenBySToken",
)
# 可作为 SToken 使用的 Cookie 键（v2 优先，兼容 v1 老账号）
STOKEN_KEYS = ("stoken_v2", "stoken", "ltoken_v2", "ltoken")


def _stoken_triplet(cookies: dict) -> dict:
    """提取 SToken 三元组（对齐胡桃 STokenCookie：stuid + stoken + mid）。"""
    stoken = ""
    for k in STOKEN_KEYS:
        v = str(cookies.get(k) or "").strip()
        if v:
            stoken = v
            break
    stuid = str(cookies.get("stuid") or cookies.get("ltuid_v2")
                or cookies.get("ltuid") or "").strip()
    mid = str(cookies.get("mid") or cookies.get("ltmid_v2")
              or cookies.get("ltmid") or "").strip()
    return {"stoken": stoken, "stuid": stuid, "mid": mid}


def _passport_get(url: str, params: dict, cookies: dict,
                  timeout: int = 15) -> dict:
    """GET 版 passport 接口（stoken 同时走 query 与 Cookie，对齐 BBSTools 拼法）。"""
    t = _stoken_triplet(cookies)
    parts = []
    if t["stuid"]:
        parts.append(f"stuid={t['stuid']}")
    if t["stoken"]:
        parts.append(f"stoken={t['stoken']}")
    if t["mid"]:
        parts.append(f"mid={t['mid']}")
    headers = {
        "User-Agent": UA,
        "Accept": "application/json",
        "Referer": "https://user.mihoyo.com/",
    }
    if parts:
        headers["Cookie"] = "; ".join(parts)
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v})
    full = url + ("&" if "?" in url else "?") + query
    req = urllib.request.Request(full, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"retcode": e.code, "message": f"HTTP {e.code}"}
    except Exception as e:
        return {"retcode": -999, "message": str(e)}


def fetch_cookie_token_by_stoken(cookies: dict, log_func=None) -> dict:
    """用 SToken 换取 CookieToken（对齐胡桃 GetCookieTokenBySToken）。

    成功返回 {"ok": True, "cookie_token", "account_id", "via"}；
    失败返回 {"ok": False, "reason"}。
    """
    t = _stoken_triplet(cookies)
    if not t["stoken"]:
        return {"ok": False,
                "reason": "账号缺少 stoken/ltoken_v2，无法换取 CookieToken"}
    reasons = []
    for url in STOKEN_COOKIE_TOKEN_URLS:
        data = _passport_get(url, {"stoken": t["stoken"]}, cookies)
        body = data.get("data") if isinstance(data.get("data"), dict) else {}
        ct = str(body.get("cookie_token") or "")
        if data.get("retcode") == 0 and ct:
            uid = str(body.get("uid") or body.get("account_id") or "") or t["stuid"]
            return {"ok": True, "cookie_token": ct, "account_id": uid, "via": url}
        reasons.append(f"{url.split('/')[2]} retcode={data.get('retcode')} "
                       f"{data.get('message') or ''}".strip())
    return {"ok": False, "reason": "；".join(dict.fromkeys(reasons)) or "接口无有效响应"}


def fetch_ltoken_by_stoken(cookies: dict) -> dict:
    """用 SToken 换取 v1 LToken（对齐胡桃 GetLTokenBySToken）。

    成功返回 {"ok": True, "ltoken", "via"}；失败返回 {"ok": False, "reason"}。
    """
    t = _stoken_triplet(cookies)
    if not t["stoken"]:
        return {"ok": False, "reason": "账号缺少 stoken/ltoken_v2"}
    reasons = []
    for url in STOKEN_LTOKEN_URLS:
        data = _passport_get(url, {"stoken": t["stoken"]}, cookies)
        body = data.get("data") if isinstance(data.get("data"), dict) else {}
        lt = str(body.get("ltoken") or "")
        if data.get("retcode") == 0 and lt:
            return {"ok": True, "ltoken": lt, "via": url}
        reasons.append(f"{url.split('/')[2]} retcode={data.get('retcode')} "
                       f"{data.get('message') or ''}".strip())
    return {"ok": False, "reason": "；".join(dict.fromkeys(reasons)) or "接口无有效响应"}


def ensure_cookie_token(cookies: dict, accounts_dir: str = "",
                        persist: bool = True, log_func=None) -> dict:
    """确保 cookies 带 luna 签到可用的 CookieToken（account_id + cookie_token）。

    对齐胡桃 CookieExtension.TryGetCookieToken：已有直接用；没有则用 SToken 现场兑换，
    兑换成功后按需写回账号文件（DPAPI）。
    返回 {"ok", "added", "cookies", "reason"}，ok=False 时 cookies 原样返回。
    """
    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    acc = dict(cookies or {})
    # cookie_token_v2 与 cookie_token 在 luna 通道等效（account_id + 该值即通过），
    # 只认 v1 会让「只有 v2」的账号每次都被拉去换票并报换票失败。
    if (str(acc.get("account_id") or acc.get("ltuid_v2") or acc.get("ltuid") or "")
            and str(acc.get("cookie_token") or acc.get("cookie_token_v2") or "")):
        return {"ok": True, "added": {}, "cookies": acc,
                "reason": "已存在 CookieToken"}
    res = fetch_cookie_token_by_stoken(acc, log_func=log_func)
    if not res.get("ok"):
        _log(f"[凭据] 用 SToken 换取 CookieToken 失败：{res.get('reason')}")
        return {"ok": False, "added": {}, "cookies": acc,
                "reason": res.get("reason") or "换取 CookieToken 失败"}
    added = {"cookie_token": res["cookie_token"]}
    if res.get("account_id"):
        added["account_id"] = res["account_id"]
    acc.update(added)
    _log(f"[凭据] 已用 SToken 换出 CookieToken"
         f"（account_id={acc.get('account_id')}）")
    if persist and accounts_dir:
        path = os.path.join(
            accounts_dir, f"{acc.get('ltuid_v2') or acc.get('ltuid')}.json")
        if os.path.isfile(path):
            try:
                import mihoyo_notes
                mihoyo_notes.save_account_json(path, acc)
                _log("[凭据] CookieToken 已写回账号文件")
            except Exception as e:
                _log(f"[凭据] CookieToken 写回账号文件失败：{e}")
    return {"ok": True, "added": added, "cookies": acc, "reason": "已换取 CookieToken"}



def ensure_stoken(cookies: dict, log_func=None) -> dict:
    """登录收口：确认 stoken 位放的是能打卡的 type=1 原票。

    实测结论（2026-12-21，对齐 TeyvatGuide）：
    - App 扫码 / 密码通道下发的 token_type=1 本身就是能打卡的 stoken，直接占 stoken 位；
    - exchange 换出的 type=4 只是 cookie_token_v2，写进 stoken 位打卡恒 -100；
    - login_ticket + getMultiTokenByLoginTicket(token_types=3) 换回的是 cookie_token
      票种，同样让打卡恒 -100，该补票路径已整体移除。
    因此这里不再发任何换票请求，只做归位：stoken 空时用本次登录的 src_token 顶上。
    返回 {"ok", "has_stoken", "reason", "cookies"}。
    """
    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    ck = dict(cookies or {})
    st = str(ck.get("stoken") or ck.get("stoken_v2") or "").strip()
    if not st:
        src = str(ck.get("src_token") or "").strip()
        if src:
            ck["stoken"] = src
            ck["stoken_v2"] = src
            ck.setdefault("src_token_type", str(TOKEN_TYPE_STOKEN))
            _log("[登录] stoken 位为空，已用本次登录下发的 type=1 原票顶上")
            return {"ok": True, "has_stoken": True,
                    "reason": "已用登录下发的 type=1 原票补齐 stoken", "cookies": ck}
        return {"ok": False, "has_stoken": False,
                "reason": "本次登录未拿到 type=1 原票，请改用扫码 / 手机验证码登录补票",
                "cookies": ck}
    if not ck.get("src_token"):
        ck["src_token"] = st
        ck.setdefault("src_token_type", str(TOKEN_TYPE_STOKEN))
    return {"ok": True, "has_stoken": True,
            "reason": "登录已直接下发 stoken", "cookies": ck}

# ==================== HoYoLAB 国际服（OverSeas）====================
# 参考社区已验证实现（genshin.py / TeyvatGuide）：国际服域名 + OVERSEAS DS 盐。
HL_PASSPORT_BASE = "https://api-account-os.hoyoverse.com/"
HL_LOGIN_PWD_URL = HL_PASSPORT_BASE + "account/ma-cn-passport/web/loginByPassword"
HL_BBS_INFO_URL = ("https://bbs-api-os.hoyoverse.com/"
                   "community/user/wapi/getUserFullInfo")
HL_BINDING_URL = ("https://hk4e-api-os.hoyoverse.com/binding/api/"
                  "getUserGameRolesByCookie?game_biz=hk4e_global")
HL_DS_SALT = "6s25p5ox5y14umn1p61aqyyvbvvl3lrt"
HL_APP_VERSION = "1.5.0"
HL_ORIGIN = "https://www.hoyolab.com"
# 国际服网页 Cookie 常见键（hoyolab.com / account.hoyoverse.com）
HL_USEFUL_KEYS = (
    "ltuid_v2", "ltoken_v2", "ltmid_v2", "cookie_token_v2",
    "account_id", "account_mid_v2", "ltuid", "ltoken", "ltmid",
    "cookie_token", "stoken", "stoken_v2", "mid", "stuid", "stmid",
    "mi18nLang", "_MHYUUID",
)


def _hl_ds() -> str:
    """国际服 GET 型 DS（OVERSEAS 盐，社区 genshin.py 同算法）。"""
    t = str(int(time.time()))
    r = "".join(random.choices(string.ascii_letters, k=6))
    h = hashlib.md5(
        f"salt={HL_DS_SALT}&t={t}&r={r}".encode()).hexdigest()
    return f"{t},{r},{h}"


_hl_fp_cache = ""
_HL_FP_FILE = ".hl_device_fp.json"


def _hl_fp() -> str:
    """国际服设备指纹（public-data-api.hoyoverse.com getFp），失败返回 ""。

    指纹落盘缓存（<data_dir>/.hl_device_fp.json），同一台电脑永恒不变；
    旧实现只做进程内缓存，每次启动 App 都换一个新指纹 → 国际服账号被判新设备。
    """
    global _hl_fp_cache
    if _hl_fp_cache:
        return _hl_fp_cache
    import mihoyo_notes
    root = mdev.data_dir()
    path = os.path.join(root, _HL_FP_FILE) if root else ""
    st = {}
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                st = json.load(f) or {}
        except Exception:                        # noqa: BLE001
            st = {}
    if st.get("fp"):
        _hl_fp_cache = str(st["fp"])
        return _hl_fp_cache
    seed_id = str(st.get("seed_id") or uuid.uuid4())
    seed_time = str(st.get("seed_time") or int(time.time() * 1000))
    body = {
        "seed_id": seed_id,
        "device_id": mihoyo_notes.gen_hex(16),
        "bbs_device_id": mdev.device_id(),
        "platform": "1",
        "seed_time": seed_time,
        "ext_fields": mihoyo_notes._ext_fields(),
        "app_name": "bbs_global",
        "device_fp": mihoyo_notes.gen_hex(13),
    }
    device_id = mdev.device_id()
    headers = {
        "User-Agent": UA,
        "x-rpc-app_version": HL_APP_VERSION,
        "x-rpc-client_type": "5",
        "x-rpc-language": "zh-cn",
        "x-rpc-device_id": device_id,
        "Content-Type": "application/json",
        "Referer": HL_ORIGIN + "/",
        "Origin": HL_ORIGIN,
        "Cookie": f"DEVICEFP_SEED_ID={seed_id};"
                  f"DEVICEFP_SEED_TIME={seed_time};"
                  f"DEVICEFP=;",
    }
    req = urllib.request.Request(
        "https://public-data-api.hoyoverse.com/device-fp/api/getFp",
        data=json.dumps(body).encode("utf-8"),
        headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        fp = (data.get("data") or {}).get("device_fp") or ""
    except Exception:
        fp = ""
    if fp:
        _hl_fp_cache = fp
        if path:
            try:
                os.makedirs(root, exist_ok=True)
                _tmp = path + ".tmp"
                with open(_tmp, "w", encoding="utf-8") as f:
                    json.dump({"fp": fp, "seed_id": seed_id,
                               "seed_time": seed_time}, f)
                    try:
                        f.flush()
                        os.fsync(f.fileno())
                    except Exception:
                        pass
                os.replace(_tmp, path)
            except Exception:                    # noqa: BLE001
                pass
    return fp


def _hl_headers(cookies: dict) -> dict:
    """HoYoLAB 网页 App 请求头（真实接口通用，对齐 bbs-api-os 要求）。"""
    from mihoyo_notes import _cookie_str
    ck = {k: v for k, v in cookies.items()
          if not k.startswith("_") and not k.startswith("challenge_")}
    h = {
        "User-Agent": UA,
        "x-rpc-app_version": HL_APP_VERSION,
        "x-rpc-client_type": "5",
        "x-rpc-language": "zh-cn",
        "x-rpc-lang": "zh-cn",
        "x-rpc-device_id": mdev.device_id(),
        "ds": _hl_ds(),
        "Referer": HL_ORIGIN + "/",
        "Origin": HL_ORIGIN,
        "Content-Type": "application/json",
        "Cookie": _cookie_str(ck),
    }
    fp = _hl_fp()
    if fp:
        h["x-rpc-device_fp"] = fp
    return h


def _hl_api_get(url: str, cookies: dict) -> dict:
    """国际服 GET 请求（真实接口，异常/HTTP错误如实上抛）。"""
    req = urllib.request.Request(url, headers=_hl_headers(cookies))
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _hl_error_to_text(e: Exception) -> str:
    """把国际服请求异常翻译成可执行提示。

    国际服接口（bbs-api-os / api-account-os.hoyoverse.com）对非海外
    出口 IP 返回 "Denied by region_block"（HTTP 403）或隐藏端点（404），
    与签名/指纹无关；需代理或海外网络才能直连。
    """
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode("utf-8", "ignore")
            if "region_block" in body:
                return ("服务器地域策略拒绝（region_block）：HoYoLAB 国际服接口"
                        "需非中国大陆网络直连，请开启代理/海外网络后重试")
        except Exception:
            pass
        if e.code == 404:
            return ("国际服接口 HTTP 404（可能触发地域策略隐藏端点），"
                    "请开启代理/海外网络后重试")
        if e.code == 403:
            return ("国际服接口 HTTP 403（可能地域风控），"
                    "请开启代理/海外网络后重试")
    return str(e)


def hl_fetch_profile(cookies: dict) -> dict:
    """获取 HoYoLAB 账号公开资料（真实接口 getUserFullInfo）。

    返回 {nickname, avatar_url, uid}；Cookie 无效/过期如实抛错。
    """
    # 与国服同口径：优先 account_id，缺失才回退 ltuid
    uids = _bbs_uid_candidates(cookies)
    if not uids:
        raise RuntimeError("Cookie 缺少 account_id/ltuid，无法获取国际服资料")
    ltuid = uids[0]
    try:
        data = _hl_api_get(f"{HL_BBS_INFO_URL}?uid={ltuid}&gids=2", cookies)
    except Exception as e:
        raise RuntimeError(_hl_error_to_text(e))
    if data.get("retcode") != 0:
        raise RuntimeError(
            f"国际服资料接口失败 retcode={data.get('retcode')} "
            f"{data.get('message') or data.get('msg') or ''}".strip()
            + ("（Cookie 可能无效或已过期）" if data.get("retcode") in
               (-100, 10001, 10101) else ""))
    payload = data.get("data") or {}
    info = payload.get("user_info") or {}
    if not info:
        info = (payload.get("user") or {}).get("info") or {}
    return {
        "nickname": info.get("nickname") or "",
        # 与国服同一口径（TG getUserAvatar），国际服 user_info 同样带 avatar_ext
        "avatar_url": avatar_of_user_info(info) or info.get("avatar_url") or "",
        "uid": str(info.get("uid") or ltuid),
    }


def hl_get_game_uid(cookies: dict) -> str:
    """国际服绑定列表取第一个原神（hk4e_global）游戏 UID。"""
    try:
        data = _hl_api_get(HL_BINDING_URL, cookies)
    except Exception as e:
        raise RuntimeError(_hl_error_to_text(e))
    if data.get("retcode") != 0:
        raise RuntimeError(
            f"国际服绑定列表失败 retcode={data.get('retcode')} "
            f"{data.get('message') or ''}")
    for role in (data.get("data") or {}).get("list") or []:
        if role.get("game_biz") == "hk4e_global":
            return str(role.get("game_uid") or "")
    raise RuntimeError("未找到原神（hk4e_global）绑定角色")


def hl_save_cookie(cookie_str_in: str, display_name: str = "",
                   accounts_dir: str = "") -> dict:
    """HoYoLAB 手动 Cookie 真实入库：解析 → 真实验证资料 → 取游戏 UID → 落盘。

    账号写入 <accounts_dir>/hoyolab/<ltuid_v2>.json（与国服账号隔离子目录），
    返回 {ltuid, name, file, uid, has_stoken, profile}；失败抛 RuntimeError。
    """
    cookies = parse_cookie_str(cookie_str_in)
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    if not ltuid:
        raise RuntimeError("Cookie 中缺少 ltuid_v2/ltuid，请检查是否完整粘贴")
    if not (cookies.get("ltoken_v2") or cookies.get("cookie_token_v2")
            or cookies.get("ltoken") or cookies.get("cookie_token")):
        raise RuntimeError("Cookie 缺少登录令牌（ltoken_v2/cookie_token_v2），"
                           "请完整复制 hoyolab.com 的 Cookie")
    # 真实接口验证 Cookie 有效性 + 取资料
    prof = hl_fetch_profile(cookies)
    if not prof.get("nickname"):
        raise RuntimeError("国际服资料接口未返回昵称，Cookie 可能已失效")
    # 取游戏 UID（失败不阻断入库，仅记录）
    uid, uid_err = "", ""
    try:
        uid = hl_get_game_uid(cookies)
    except Exception as e:
        uid_err = str(e)
    base = accounts_dir or _default_accounts_dir()
    hl_dir = os.path.join(base, "hoyolab")
    os.makedirs(hl_dir, exist_ok=True)
    acc = dict(cookies)
    acc["_region"] = "hoyolab"
    acc["_display_name"] = (display_name or "").strip() or \
        prof.get("nickname") or ltuid
    if prof.get("nickname"):
        acc["_profile_name"] = prof["nickname"]
    if is_real_avatar(prof.get("avatar_url")):
        acc["_avatar_url"] = prof["avatar_url"]
    if uid:
        acc["_game_uid"] = uid
    path = os.path.join(hl_dir, f"{ltuid}.json")
    import mihoyo_notes
    mihoyo_notes.save_account_json(path, acc)
    return {
        "ltuid": ltuid,
        "name": acc["_display_name"],
        "file": path,
        "uid": uid,
        "uid_err": uid_err,
        "has_stoken": bool(acc.get("stoken") or acc.get("stoken_v2")),
        "profile": prof,
    }


def hl_login_by_account(account: str, password: str) -> dict:
    """HoYoLAB 账号登录（国际服 loginByPassword，真实请求）。

    邮箱/用户名+密码 RSA 加密后请求国际服 passport；返回
    {ok, message, cookies, ltuid}。接口风险（验证码/aigis/公钥差异）
    会触发服务器错误时如实返回 message，绝不冒充成功。
    """
    device_id = mdev.device_id()
    hl_headers = {
        "Content-Type": "application/json",
        "User-Agent": UA,
        "x-rpc-app_version": HL_APP_VERSION,
        "x-rpc-client_type": "2",
        "x-rpc-device_id": device_id,
        "Referer": "https://www.hoyolab.com/",
    }
    fp = _hl_fp()
    if fp:
        hl_headers["x-rpc-device_fp"] = fp
    body = {"account": _rsa_encrypt(account),
            "password": _rsa_encrypt(password),
            "is_crypto": True}
    req = urllib.request.Request(
        HL_LOGIN_PWD_URL, data=json.dumps(body).encode("utf-8"),
        headers=hl_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
            cookies = _extract_set_cookies(resp.headers)
    except urllib.error.HTTPError as e:
        return {"ok": False, "message": _hl_error_to_text(e),
                "cookies": {}, "ltuid": ""}
    except Exception as e:
        return {"ok": False, "message": f"国际服登录接口异常："
                f"{_hl_error_to_text(e)}", "cookies": {}, "ltuid": ""}
    if data.get("retcode") != 0:
        return {"ok": False,
                "message": f"国际服登录失败 retcode={data.get('retcode')} "
                           f"{data.get('message') or ''}"
                           "（可改用手动输入 Cookie 登录）",
                "cookies": {}, "ltuid": ""}
    cookies = _normalize_tokens(cookies, data.get("data") or {})
    cookies = {k: v for k, v in cookies.items()
               if k in (USEFUL_KEYS + HL_USEFUL_KEYS)}
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    if not ltuid:
        return {"ok": False,
                "message": "国际服登录未返回 ltuid_v2，请改用手动 Cookie 方式",
                "cookies": {}, "ltuid": ""}
    cookies["device_id"] = device_id
    return {"ok": True, "message": "登录成功",
            "cookies": cookies, "ltuid": ltuid}


# -------------------- 账号资料/刷新（对齐胡桃工具箱） --------------------
BBS_INFO_URL = "https://bbs-api.mihoyo.com/user/wapi/getUserFullInfo"
BBS_REFERER = "https://bbs.mihoyo.com/"   # 胡桃 BbsReferer() 同值
BBS_GIDS = 2                              # 胡桃 UserFullInfoQuery 固定带 gids=2
AUTH_MULTI_TOKEN_URL = "https://api-takumi.mihoyo.com/auth/api/getMultiTokenBySToken"


def _app_headers(cookies: dict) -> dict:
    """米游社 App 请求头（对齐 mihoyo_notes APP_HEADERS，不带挑战路径污染）。

    Referer 改为 bbs.mihoyo.com（与胡桃 BbsReferer 一致），资料接口归属社区域，
    用 webstatic 的日程页 Referer 会落在另一套风控分组上。
    """
    from mihoyo_notes import APP_HEADERS
    h = dict(APP_HEADERS)
    h["Referer"] = BBS_REFERER
    h["Content-Type"] = "application/json"
    h["Cookie"] = ";".join(f"{k}={v}" for k, v in cookies.items()
                           if not k.startswith("_")
                           and not k.startswith("challenge_")
                           and k not in ("src_token", "src_token_type"))
    return h


def _parse_cookie_pair(s: str) -> tuple:
    """把 cookie 字符串片段解析为 (k, v)，解析失败返回 ("", "")。"""
    s = s.strip()
    if not s or "=" not in s:
        return "", ""
    k, v = s.split("=", 1)
    return k.strip(), v.strip()


def _bbs_uid_candidates(cookies: dict) -> list:
    """昵称接口的 uid 候选：首选手游社 account_id（胡桃称 Aid），其余回退。

    胡桃 UserFullInfoQuery 用的是 `user.Aid`，即 Cookie 里的 account_id；
    ltuid 是通行证 ID，与 Aid 并不总是相等（国际服/新注册更常不等），
    用错就会拿到 -20001「用户不存在」。这里按 Aid→ltuid→mid 依次兜底。
    只收纯数字值：ltmid_v2 形如 `0btte354yi_mhy`，不是 uid。
    """
    aid = str(cookies.get("account_id") or "").strip()
    if aid.isdigit():
        # 有 Aid 就只用它：这是胡桃的口径，回退其它 ID 会拉到别人资料
        return [aid]
    out = []
    for key in ("stuid", "ltuid_v2", "ltuid", "login_uid", "mid"):
        v = str(cookies.get(key) or "").strip()
        if v.isdigit() and v not in out:
            out.append(v)
    return out


# ---- App 通道原生接口签名（TG bbsReq.getCurrentUserInfo 同款口径）----
# TG 取当前账号头像是这条路：bbsReq.getCurrentUserInfo → user/api/getUserFullInfo，
# Cookie 只带 stuid/stoken/mid，client_type=2 + K2 签名式 DS，不依赖 ltoken/cookie_token。
SALT_K2 = "24cf11fb14a84f0683e7cadf7c788ba2"   # 米游社 2.119 版本线 salt
BBS_APP_INFO_URL = "https://bbs-api.mihoyo.com/user/api/getUserFullInfo"


def _ds_k2_sign() -> str:
    """K2 签名式 DS（与 TG getDS(isSign=True) 一致）：md5("salt=&t=&r=")。

    r 是 6 位随机字母数字串（TG getRandomString(6)），不是数字区间随机；
    带 body/query 的 X4 式 DS 是网页接口口径，混用会被判非法签名（-10001）。
    """
    t = int(time.time())
    chars = string.ascii_letters + string.digits
    r = "".join(random.choice(chars) for _ in range(6))
    raw = f"salt={SALT_K2}&t={t}&r={r}"
    return f"{t},{r},{hashlib.md5(raw.encode('utf-8')).hexdigest()}"


def _bbs_app_headers(ck: dict) -> dict:
    """App 通道请求头（TG getRequestHeader + getAppSignCookie 同款）。"""
    return {
        "user-agent": TG_APP_UA,
        "x-rpc-app_version": BBS_VERSION,
        "x-rpc-client_type": "2",
        "Referer": BBS_REFERER,
        "x-rpc-device_id": mdev.device_id(),
        "x-rpc-device_fp": mdev.device_fp(),
        "DS": _ds_k2_sign(),
        "Cookie": ";".join(f"{k}={v}" for k, v in sorted(ck.items())
                           if k not in ("src_token", "src_token_type")),
    }


def _bbs_app_profile(cookies: dict) -> dict:
    """用 SToken 三元组读当前账号资料（TG getCurrentUserInfo 的 Python 版）。

    只要 stoken + mid + stuid 就够：密码登录靠换票补到了 ltoken_v2/cookie_token_v2，
    走网页 wapi 也能成；短信验证码登录常换不到 web token，wapi 会返回未登录，
    于是头像落空——这才是「密码登录头像对、短信登录取不到」的根因。
    凭据不齐或请求失败返回 None，交给网页通道兜底，不在此抛异常。
    """
    t = _stoken_triplet(cookies)
    if not (t["stoken"] and t["stuid"] and t["mid"]):
        return None
    ck = {"stuid": t["stuid"], "stoken": t["stoken"], "mid": t["mid"]}
    url = f"{BBS_APP_INFO_URL}?uid={t['stuid']}"
    try:
        req = urllib.request.Request(url, headers=_bbs_app_headers(ck), method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[米游社资料] App 通道请求失败：{e}")
        return None
    if data.get("retcode") != 0:
        print(f"[米游社资料] App 通道 retcode={data.get('retcode')} "
              f"{data.get('message') or ''}".strip())
        return None
    info = (data.get("data") or {}).get("user_info") or {}
    return info or None


# TG 头像口径常量（src/enum/bbs.ts）
# avatarExtType：CUSTOM=0、GIF=3；avatarResType：WEBP=1、APNG=2、GIF=3、PNG=4
_AVATAR_EXT_GIF = 3
_AVATAR_RES_ORDER = (3, 1, 4)  # GIF → WEBP → PNG


def _avatar_fmt_of(item: dict) -> int:
    """把 resources[].format 统一成整数（接口给数字，个别分支可能给字符串）。"""
    v = item.get("format")
    if isinstance(v, bool):
        return -1
    if isinstance(v, int):
        return v
    s = str(v or "").strip().upper()
    try:
        return int(s)
    except (TypeError, ValueError):
        return {"GIF": 3, "WEBP": 1, "APNG": 2, "PNG": 4}.get(s, -1)


def avatar_of_user_info(info: dict) -> str:
    """按 TG getUserAvatar 口径从 user_info 取头像地址。

    avatar_ext 缺失 / avatar_type=CUSTOM(0) / 其它类型 → 直接用 avatar_url；
    动图（avatar_type=3，GIF）→ 按 GIF(3)→WEBP(1)→PNG(4)，每档 hd_resources 优先
    的顺序挑资源地址，找不到再退回 avatar_url。只读 avatar_url 会让动图/换装头像
    显示成静态首帧或失效图，这是与胡桃工具箱显示不一致的根因之一。
    """
    if not isinstance(info, dict):
        return ""
    base = str(info.get("avatar_url") or "")
    ext = info.get("avatar_ext")
    if not isinstance(ext, dict):
        return base
    try:
        atype = int(ext.get("avatar_type") or 0)
    except (TypeError, ValueError):
        atype = 0
    if atype != _AVATAR_EXT_GIF:
        return base
    for fmt in _AVATAR_RES_ORDER:
        for key in ("hd_resources", "resources"):
            items = ext.get(key)
            if not isinstance(items, list):
                continue
            for it in items:
                if isinstance(it, dict) and _avatar_fmt_of(it) == fmt:
                    url = str(it.get("url") or "")
                    if url:
                        return url
    return base


def _bbs_probe_profile(cookies: dict, uids: list) -> tuple:
    """按候选 uid 依次请求 getUserFullInfo，返回 (user_info, 失败原因列表)。"""
    import mihoyo_notes
    errs = []
    for uid in uids:
        headers = _app_headers(cookies)
        headers["DS"] = mihoyo_notes.get_ds({"uid": uid})
        url = f"{BBS_INFO_URL}?uid={uid}&gids={BBS_GIDS}"
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            errs.append(f"uid={uid} 请求失败：{e}")
            continue
        if data.get("retcode") != 0:
            errs.append(f"uid={uid} retcode={data.get('retcode')} "
                        f"{data.get('message') or ''}".strip())
            continue
        payload = data.get("data") or {}
        info = payload.get("user_info") or {}
        if not info:
            info = (payload.get("user") or {}).get("info") or {}
        if info.get("nickname") or info.get("avatar_url"):
            return info, errs
        errs.append(f"uid={uid} 未返回昵称")
    return None, errs


def _refresh_tokens_in_memory(cookies: dict) -> dict:
    """仅用 SToken 换出 ltoken/cookie_token 到内存（不落盘），换不到返回空字典。"""
    if not _stoken_triplet(cookies).get("stoken"):
        return {}
    out = dict(cookies)
    got = False
    ct = fetch_cookie_token_by_stoken(cookies)
    if ct.get("ok"):
        out["cookie_token"] = out["cookie_token_v2"] = ct["cookie_token"]
        aid = str(ct.get("account_id") or "").strip()
        if aid.isdigit():
            out.setdefault("account_id", aid)
        got = True
    lt = fetch_ltoken_by_stoken(cookies)
    if lt.get("ok"):
        out["ltoken"] = out["ltoken_v2"] = lt["ltoken"]
        got = True
    return out if got else {}


def fetch_user_profile(cookies: dict) -> dict:
    """获取米游社账号公开资料（对齐胡桃工具箱 UserFullInfoQuery）。

    请求口径与胡桃 Snap.Hutao 完全一致：
      GET bbs-api.mihoyo.com/user/wapi/getUserFullInfo?uid={accountId}&gids=2
    带 App 头（DS 按同一 uid 计算）+ Referer=bbs.mihoyo.com。
    即 uid 必须是 account_id，不能再无脑用 ltuid（相等只是常见巧合）。

    account_id 缺失或查不到时按 ltuid/mid 回退；Cookie 只剩 stoken 时
    先换出 ltoken/cookie_token 再重试一轮。

    返回 {nickname, avatar_url}；昵称形如 user_12345678 代表该账号尚未在
    米游社 App 完成初始化。全部失败抛 RuntimeError（汇总失败原因，不伪造数据）。
    """
    uids = _bbs_uid_candidates(cookies)
    errs = []
    # 先走 App 通道（只要 stoken 三元组）：短信验证码登录拿不到 web token 时
    # 网页 wapi 必然失败，这条通道才是各登录方式共用的稳路径。
    info = _bbs_app_profile(cookies)
    if info is None or not (info.get("nickname") or info.get("avatar_url")):
        if not uids:
            raise RuntimeError("Cookie 缺少 account_id/ltuid，无法获取用户资料")
        info, errs = _bbs_probe_profile(cookies, uids)
    if info is None:
        refreshed = _refresh_tokens_in_memory(cookies)
        if refreshed:
            info, more = _bbs_probe_profile(refreshed, uids)
            errs.extend(f"刷新令牌后重试：{x}" for x in more)
            if info is not None:
                for k in ("ltoken", "ltoken_v2", "cookie_token", "cookie_token_v2"):
                    if refreshed.get(k):
                        cookies[k] = refreshed[k]
    if info is None:
        raise RuntimeError("获取用户资料失败：" + "；".join(errs[-3:]))
    return {
        "nickname": str(info.get("nickname") or ""),
        # 头像按 TG getUserAvatar 口径解析（含 avatar_ext 动图资源），不再只取 avatar_url
        "avatar_url": avatar_of_user_info(info) or str(info.get("avatar_url") or ""),
    }


def refresh_cookies(cookies: dict, accounts_dir: str) -> dict:
    """用 SToken 刷新 Cookie（对齐胡桃：CookieToken + LToken 两条链路）。

    旧实现打的是 getMultiTokenBySToken，该端点已下线（实测 HTTP 404）；
    现改为胡桃同款：GET getCookieAccountInfoBySToken 换 cookie_token、
    GET getLTokenBySToken 换 ltoken，合并后写回账号存储。
    成功返回 {ltuid, file, name, updated, cookies}；
    两条链路都失败时抛异常（如实报错，不伪造成功）。
    """
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid") or "")
    t = _stoken_triplet(cookies)
    if not t["stoken"] or not ltuid:
        raise RuntimeError("账号缺少 stoken/ltuid，无法刷新 Cookie")
    added = {}
    reasons = []
    ct = fetch_cookie_token_by_stoken(cookies)
    if ct.get("ok"):
        added["cookie_token"] = ct["cookie_token"]
        if ct.get("account_id"):
            added["account_id"] = ct["account_id"]
    else:
        reasons.append("CookieToken：" + (ct.get("reason") or "换取失败"))
    lk = fetch_ltoken_by_stoken(cookies)
    if lk.get("ok"):
        added["ltoken"] = lk["ltoken"]
    else:
        reasons.append("LToken：" + (lk.get("reason") or "换取失败"))
    if not added:
        raise RuntimeError("刷新 Cookie 失败：" + "；".join(reasons) +
                           "（stoken 可能已失效，请重新登录）")
    merged = dict(cookies)
    merged.update(added)
    path = os.path.join(accounts_dir, f"{ltuid}.json")
    if os.path.isfile(path):
        import mihoyo_notes
        mihoyo_notes.save_account_json(path, merged)
    return {
        "ltuid": ltuid,
        "file": path,
        "name": merged.get("_display_name") or ltuid,
        "updated": ",".join(sorted(added)),
        "cookies": _pick_cookies(merged),
    }


# ==================== 网页登录通道入库（WebView 抓到的真实 Cookie）====================
# WebView 里登录成功后能拿到完整的 HttpOnly Cookie（document.cookie 读不到的那些），
# 这里负责把它们规整成项目统一的账号存储格式，并按服务区分流：
#   国服   -> accounts/<ltuid>.json（与扫码/短信登录同一套字段）
#   国际服 -> accounts/hoyolab/<ltuid_v2>.json
# 抓不到令牌就如实报错，绝不伪造。
# 账号令牌键：命中任意一个才算真正拿到了登录凭据
_TOKEN_KEYS = ("ltoken_v2", "ltoken", "cookie_token_v2", "cookie_token",
               "stoken", "stoken_v2", "login_ticket")
_WEB_EXTRA_KEYS = (
    "login_ticket", "login_uid", "login_ticket_v2", "account_id_v2",
    "device_id", "DEVICEFP", "DEVICEFP_SEED_ID", "DEVICEFP_SEED_TIME",
    "LANG", "mi18nLang", "_MHYUUID", "ltuid_v2", "ltmid_v2",
)


def normalize_web_cookies(cookies: dict) -> dict:
    """规整 WebView 抓到的网页 Cookie：只留登录/请求真正用得上的字段。"""
    keep = set(USEFUL_KEYS) | set(HL_USEFUL_KEYS) | set(_WEB_EXTRA_KEYS)
    out = {}
    for k, v in (cookies or {}).items():
        if not k or v is None or v == "":
            continue
        k = str(k)
        if k.startswith("_") or k.startswith("challenge_"):
            continue
        if k in keep:
            out[k] = str(v)
    return out


def detect_web_region(cookies: dict, region: str = "") -> str:
    """判定网页登录 Cookie 属于国际服还是国服（region 明确时以它为准）。"""
    if region in ("hoyolab", "cn"):
        return region
    acc = cookies or {}
    if acc.get("ltmid_v2") or acc.get("account_mid_v2"):
        return "hoyolab"
    if acc.get("login_ticket") or acc.get("login_uid"):
        return "cn"
    if acc.get("ltuid_v2") and not acc.get("ltuid"):
        return "hoyolab"
    return "cn"


def save_web_cookies(cookies: dict, region: str = "", display_name: str = "",
                     accounts_dir: str = "", log_func=None) -> dict:
    """把网页登录抓到的 Cookie 落入账号存储（国服/国际服自动分流）。

    返回 {"region","ltuid","name","file","uid","profile","warning"}；
    失败抛 RuntimeError（如实上抛，不伪造成功）。
    """
    def _log(m):
        if log_func:
            try:
                log_func(m)
            except Exception:
                pass

    acc = normalize_web_cookies(cookies)
    if not acc:
        raise RuntimeError("网页登录未读取到可用 Cookie，请重新登录")
    if not any(acc.get(k) for k in _TOKEN_KEYS):
        raise RuntimeError("网页登录未读取到登录令牌（ltoken/cookie_token），"
                           "请确认已在页面中完成登录")
    base = accounts_dir or _default_accounts_dir()
    reg = detect_web_region(acc, region)

    if reg == "hoyolab":
        saved = hl_save_cookie(";".join(f"{k}={v}" for k, v in acc.items()
                                        if k not in ("src_token", "src_token_type")),
                               display_name=display_name, accounts_dir=base)
        saved["region"] = "hoyolab"
        saved.setdefault("warning", "")
        _log(f"[网页登录] 国际服账号已入库：{saved.get('name')}")
        return saved

    # 国服：网页登录多半只下发 stoken，先用 stoken 换 cookie_token（入库/便签接口需要）
    acc = _fill_cookie_token(acc, str(acc.get("device_id") or ""))

    # 国服：不再用 login_ticket 换 stoken（token_types=3 换回的是 cookie_token 票种，
    # 塞进 stoken 位会让打卡恒 -100）。type=1 原票已在读取 Cookie 时占位，这里只做检查。
    if not (acc.get("stoken") or acc.get("stoken_v2")):
        src = str(acc.get("src_token") or "").strip()
        if src:
            acc["stoken"] = src
            acc["stoken_v2"] = src
            acc.setdefault("src_token_type", str(TOKEN_TYPE_STOKEN))
            _log("[网页登录] stoken 位为空，已用 type=1 原票顶上")
    saved = save_login_cookies(acc, (display_name or "").strip() or "网页登录", base)
    saved["region"] = "cn"
    warning = ""
    if not saved.get("has_stoken"):
        warning = ("本次网页登录未取得 SToken，无法自动刷新 Cookie；"
                   "如需长期免重新登录，建议改用扫码 / 手机验证码登录")
    # 补一次真实资料（昵称/头像），拉不到不影响入库
    try:
        prof = fetch_user_profile(acc)
        if prof.get("nickname") or prof.get("avatar_url"):
            import mihoyo_notes
            back = mihoyo_notes.load_account_json(saved["file"]) or {}
            if prof.get("nickname"):
                back["_profile_name"] = prof["nickname"]
            if is_real_avatar(prof.get("avatar_url")):
                back["_avatar_url"] = prof["avatar_url"]
            mihoyo_notes.save_account_json(saved["file"], back)
            saved["profile"] = prof
    except Exception as e:
        _log(f"[网页登录] 资料拉取失败（不影响登录）：{e}")
    saved["warning"] = warning
    if warning:
        _log("[网页登录] " + warning)
    _log(f"[网页登录] 国服账号已入库：{saved.get('name')}")
    return saved
