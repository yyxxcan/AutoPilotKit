# -*- coding: utf-8 -*-
"""
内嵌网页登录通道（对齐胡桃工具箱 WebView 登录方案）
==================================================
解决的问题：
  1) HoYoLAB 的 Google / Apple / Facebook / X 平台登录 —— 官方没有开放第三方
     OAuth，只能在浏览器里走完授权。旧实现只「打开系统浏览器 + 让用户 F12
     复制 Cookie」，用户根本拿不到完整 HttpOnly Cookie。
  2) 米游社手机验证码触发 aigis 人机验证（极验）——旧实现只提示「请在弹窗中
     完成安全验证」，但没有任何弹窗，用户卡死。
  3) 任何风控场景下的兜底登录 —— 走官方网页登录，登录后由本模块直接把
     Cookie 读出来交给登录入库链路。

本模块只做两件事：
  * open_web_login(...)  打开一个内嵌浏览器窗口，用户在里面完成登录/验证；
                         登录成功（Cookie 出现账号令牌）后自动读取并返回。
  * harvest_cookies(...) 从 WebEngine 的 CookieStore 读取目标域的完整 Cookie
                         （含 HttpOnly，document.cookie 读不到的那些）。

返回的 Cookie 一定来自真实浏览器会话，绝不构造/伪造；读不到就如实报错。

依赖：PySide6-WebEngine（Qt 6.9 起从 PySide6 拆出的独立包，
      `pip install PySide6-WebEngine`）。缺失时 webengine_available() 返回 False。
"""
import os
import json

# 国服 / 国际服 Cookie 归属域
CN_DOMAINS = (".mihoyo.com", ".miyoushe.com")
OS_DOMAINS = (".hoyoverse.com", ".hoyolab.com")

# 掩码成桌面 Chrome：QtWebEngine 默认 UA 带 "QtWebEngine" 字样，
# hoyoverse / Google 会对它降级甚至直接拒绝登录。
CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

# 各登录通道配置：
#   url       起始页
#   hint      窗口顶部提示
#   domains   只收这些域的 Cookie
#   done      自动完成判定：每组至少命中一个键，全部组命中即视为登录完成
LOGIN_TARGETS = {
    "mihoyo": {
        "title": "米游社网页登录",
        # 官方通行证登录平台（短信验证码 / 密码 / 扫码同一页），落在验证码登录 tab
        "url": ("https://user.miyoushe.com/login-platform/index.html"
                "?app_id=dw9y09jqjpxc&theme=passport&token_type=4&game_biz=plat_cn"
                "&message_origin=https%3A%2F%2Fuser.miyoushe.com"
                "&succ_back_type=message%3Alogin-platform%3Alogin-success"
                "&fail_back_type=message%3Alogin-platform%3Alogin-fail"
                "&ux_mode=popup&iframe_level=1#/login/captcha"),
        "hint": "在页面中完成米游社登录（手机验证码 / 密码 / 扫码均可），"
                "登录成功后会自动读取 Cookie 并关闭本窗口。",
        "domains": CN_DOMAINS,
        "done": (("ltuid_v2", "ltuid", "stuid"),
                 ("stoken_v2", "stoken", "ltoken_v2", "ltoken",
                  "cookie_token", "cookie_token_v2")),
    },
    "hoyolab": {
        "title": "HoYoLAB 网页登录",
        "url": "https://www.hoyolab.com/home",
        "hint": "点右上角「登录」，可用 Google / Apple / Facebook / X 或邮箱密码登录；"
                "登录成功后会自动读取 Cookie 并关闭本窗口。",
        "domains": OS_DOMAINS,
        "done": (("ltuid_v2", "ltuid", "account_id"),
                 ("ltoken_v2", "ltoken", "cookie_token_v2", "cookie_token")),
    },
    "aigis": {
        "title": "安全验证",
        "url": "",
        "hint": "请在页面中完成安全验证（拖动滑块 / 点击验证），完成后关闭本窗口。",
        "domains": CN_DOMAINS + OS_DOMAINS,
        "done": (),
    },
    "custom": {
        "title": "网页登录",
        "url": "",
        "hint": "请在页面中完成登录，完成后关闭本窗口。",
        "domains": CN_DOMAINS + OS_DOMAINS,
        "done": (),
    },
}

# 账号令牌键（判断「这一组 Cookie 是否真的能用来登录」）
_TOKEN_KEYS = ("ltoken_v2", "ltoken", "cookie_token_v2", "cookie_token",
               "stoken", "stoken_v2")


# ==================== 环境检查 ====================
def webengine_available() -> tuple:
    """检查 QtWebEngine 是否可用。返回 (可用, 原因)。"""
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
        from PySide6.QtWebEngineCore import QWebEngineProfile  # noqa: F401
    except Exception as e:
        return False, (f"缺少 QtWebEngine（{type(e).__name__}: {e}），"
                       "请执行 pip install PySide6-WebEngine 后重试")
    return True, ""


# ==================== 小工具 ====================
def _domain_match(domain: str, allowed) -> bool:
    """Cookie 域是否落在目标域内（.hoyolab.com 与 hoyolab.com 等价）。"""
    d = (domain or "").lstrip(".").lower()
    for a in allowed:
        a = a.lstrip(".").lower()
        if d == a or d.endswith("." + a):
            return True
    return False


def _qbytes(b) -> str:
    """QByteArray -> str（QNetworkCookie 的 name/value 是 QByteArray）。"""
    try:
        return bytes(b).decode("utf-8", "ignore")
    except Exception:
        return str(b or "")


def _satisfied(jar: dict, groups) -> bool:
    """自动完成判定：每组至少命中一个键。"""
    if not groups:
        return False
    for group in groups:
        if not any(jar.get(k) for k in group):
            return False
    return True


def _has_token(jar: dict) -> bool:
    """Cookie 里是否至少有一个账号令牌（没有就说明登录没走完）。"""
    return any(jar.get(k) for k in _TOKEN_KEYS)


def _detect_region(seen_domains) -> str:
    """按实际落 Cookie 的域判定服务区：hoyolab / cn / ""。"""
    os_hit = any(_domain_match(d, OS_DOMAINS) for d in seen_domains)
    cn_hit = any(_domain_match(d, CN_DOMAINS) for d in seen_domains)
    if os_hit and not cn_hit:
        return "hoyolab"
    if cn_hit and not os_hit:
        return "cn"
    return ""


def _app_data_root() -> str:
    """数据根目录：新名优先，仅有旧名目录时回退（兼容改名前数据）。"""
    base = os.environ.get("APPDATA", "") or os.path.expanduser("~")
    new_dir = os.path.join(base, "AutoPilotKit")
    if os.path.isdir(new_dir):
        return new_dir
    old_dir = os.path.join(base, "GenshinMultiAccountTool")
    if os.path.isdir(old_dir):
        return old_dir
    return new_dir


def _data_dir() -> str:
    """WebEngine 缓存目录（放程序自己的数据目录，不污染系统临时目录）。"""
    base = _app_data_root()
    p = os.path.join(base, "webview")
    try:
        os.makedirs(p, exist_ok=True)
    except Exception:
        return ""
    return p


# ==================== 核心：内嵌网页登录 ====================
def open_web_login(key: str = "hoyolab", parent=None, start_url: str = "",
                   title: str = "", timeout_s: int = 0, domains=None,
                   done_keys=None) -> dict:
    """打开内嵌浏览器完成网页登录，返回真实 Cookie。

    参数：
        key         LOGIN_TARGETS 里的通道名（mihoyo / hoyolab / aigis / custom）
        start_url   覆盖起始地址（如 aigis 的挑战页地址）
        title       覆盖窗口标题
        timeout_s   >0 时到点自动收口（防止用户忘关）
        domains     覆盖 Cookie 归属域（默认按通道配置）
        done_keys   覆盖自动完成判定组（默认按通道配置）

    返回：
        {"ok": bool, "cookies": {name: value}, "region": "cn"|"hoyolab"|"",
         "url": str, "reason": str, "count": int}
        ok=False 时 reason 说明真实原因（未完成登录 / 缺 WebEngine / 用户取消）。
    """
    ok_engine, engine_reason = webengine_available()
    if not ok_engine:
        return {"ok": False, "cookies": {}, "region": "", "url": "",
                "reason": engine_reason, "count": 0}

    from PySide6.QtCore import QUrl, QTimer
    from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                                   QPushButton)
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEnginePage

    cfg = LOGIN_TARGETS.get(key) or LOGIN_TARGETS["custom"]
    url = start_url or cfg.get("url") or ""
    if not url:
        return {"ok": False, "cookies": {}, "region": "", "url": "",
                "reason": "未提供网页登录地址", "count": 0}
    if domains:
        domains = tuple(domains)
    else:
        domains = tuple(cfg.get("domains") or (CN_DOMAINS + OS_DOMAINS))
    done_groups = tuple(done_keys) if done_keys else tuple(cfg.get("done") or ())

    # ---- 弹窗内的浏览器子类：OAuth 会 window.open，把它收回到同一窗口 ----
    class _PopupView(QWebEngineView):
        def createWindow(self, _type):
            return self

    jar = {}                 # name -> value（只收目标域）
    seen = set()             # 命中过的 Cookie 域，用于判服务区
    state = {"closing": False, "auto": False}

    dlg = QDialog(parent)
    # 项目统一弹窗外壳：去原生边框 + 自绘深色标题条 + 同款主/次按钮
    # （原生标题栏是非客户区，QSS 改不到，深色主题下就是一条白带）
    try:
        from ui_dark_dialog import DlgShell
    except Exception:                     # 以包方式导入（python -m src.xxx）
        from .ui_dark_dialog import DlgShell
    shell = DlgShell(dlg, title or cfg.get("title") or "网页登录",
                     hint=cfg.get("hint") or "")
    dlg.resize(560, 780)
    lay = shell.body
    lay.setContentsMargins(0, 0, 0, 0)     # 网页铺满，底部状态/按钮另有边距
    lay.setSpacing(0)

    # off-the-record profile：关窗即丢弃本次登录态，避免残留上一个账号
    profile = QWebEngineProfile(dlg)
    try:
        profile.setHttpUserAgent(CHROME_UA)
        profile.setHttpAcceptLanguage("zh-CN,zh;q=0.9")
    except Exception:
        pass

    view = _PopupView(dlg)
    view.setPage(QWebEnginePage(profile, view))
    lay.addWidget(view, 1)

    store = profile.cookieStore()

    def _on_cookie(cookie):
        try:
            dom = cookie.domain() or ""
            if not _domain_match(dom, domains):
                return
            name = _qbytes(cookie.name())
            val = _qbytes(cookie.value())
            if name and val:
                jar[name] = val
                seen.add(dom)
                shell.set_status(f"已读取 {len(jar)} 个 Cookie")
        except Exception:
            pass

    store.cookieAdded.connect(_on_cookie)

    shell.set_status("等待登录…")
    btn_reload = shell.add_button("刷新")
    btn_done = shell.add_button("完成登录", primary=True)
    btn_cancel = shell.add_button("取消")
    btn_done.setDefault(True)

    def _finish(code):
        if state["closing"]:
            return
        state["closing"] = True
        dlg.done(code)

    btn_reload.clicked.connect(view.reload)
    btn_done.clicked.connect(lambda: _finish(1))
    btn_cancel.clicked.connect(lambda: _finish(0))

    def _check_auto():
        """轮询：Cookie 里出现完整账号令牌即视为登录完成，自动收口。"""
        if state["closing"]:
            return
        if _satisfied(jar, done_groups) and _has_token(jar):
            state["auto"] = True
            shell.set_hint("检测到登录成功，正在读取完整 Cookie…")
            QTimer.singleShot(700, lambda: _finish(1))

    auto_timer = QTimer(dlg)
    auto_timer.setInterval(700)
    auto_timer.timeout.connect(_check_auto)
    auto_timer.start()
    if timeout_s and timeout_s > 0:
        QTimer.singleShot(int(timeout_s) * 1000, lambda: _finish(1))

    view.setUrl(QUrl(url))
    code = dlg.exec()

    # ---- 收口后补一次全量读取：HttpOnly Cookie 只在 CookieStore 里 ----
    def _drain():
        try:
            store.loadAllCookies()   # 触发 cookieAdded，把剩余 Cookie 全量补齐
        except Exception:
            pass

    if code == 1:
        _drain()
        # 给 cookieAdded 一点时间落地（本地信号，最多 400ms）
        from PySide6.QtCore import QEventLoop
        loop = QEventLoop()
        QTimer.singleShot(400, loop.quit)
        loop.exec()

    auto_timer.stop()
    try:
        view.stop()
    except Exception:
        pass

    if code != 1:
        return {"ok": False, "cookies": {}, "region": _detect_region(seen),
                "url": "", "reason": "已取消网页登录", "count": 0}

    if not jar:
        return {"ok": False, "cookies": {}, "region": _detect_region(seen),
                "url": "", "reason": "未读取到任何 Cookie，可能未完成登录",
                "count": 0}
    if not _has_token(jar):
        return {"ok": False, "cookies": dict(jar), "region": _detect_region(seen),
                "url": "", "reason": "未读取到登录令牌（ltoken/cookie_token），"
                                    "登录可能未完成", "count": len(jar)}
    return {"ok": True, "cookies": dict(jar), "region": _detect_region(seen),
            "url": "", "reason": "已读取网页登录 Cookie", "count": len(jar),
            "auto": state["auto"]}


def open_aigis(aigis_url: str, parent=None, title: str = "安全验证") -> dict:
    """打开人机验证窗口（短信验证码触发 aigis 时使用）。

    aigis_url 由米游社接口返回，可能是完整挑战页地址，也可能是 gt 参数串。
    只打开真实地址，不伪造验证结果；用户手动完成验证后关闭窗口即返回。
    """
    url = str(aigis_url or "").strip()
    if url.startswith("//"):
        url = "https:" + url
    elif url and not url.lower().startswith("http"):
        # 不是完整地址（如 gt=xxx&challenge=xxx），无法直接当页面打开
        return {"ok": False, "cookies": {}, "region": "", "url": "",
                "reason": "本次接口返回的人机验证不是可直接打开的挑战页地址，"
                          "请改用「网页登录」方式完成登录", "count": 0}
    if not url:
        return {"ok": False, "cookies": {}, "region": "", "url": "",
                "reason": "没有人机验证地址", "count": 0}
    return open_web_login("aigis", parent=parent, start_url=url, title=title)


# ==================== 极验（TeyvatGuide 同款 aigis 通道） ====================
# TG 拿到的 x-rpc-aigis 头形如 {"session_id": "...", "data": "{\"gt\":..,\"challenge\":..}"}，
# 本身不是可打开的网页地址，只能按参数在本地拉起极验 SDK 让用户拖滑块。
# 验证成功后用 getValidate() 的结果拼 aigis（session_id;base64(validate)）重试接口。
_GEETEST_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<style>
html,body{margin:0;padding:0;height:100%;background:#2A2A2A;
  font-family:system-ui,"Microsoft YaHei",sans-serif}
/* 顶部固定说明条：先告诉用户要做什么，再放验证面板，避免只看到一块空白 */
#tip{position:fixed;left:0;right:0;top:0;padding:8px 12px;box-sizing:border-box;
  background:#3A3A3A;color:#FFD479;font-size:13px;line-height:1.5;
  text-align:center;white-space:pre-line;z-index:99999}
#verify{position:fixed;left:0;right:0;top:0;bottom:0;padding-top:52px;
  box-sizing:border-box;overflow:auto;
  display:flex;align-items:flex-start;justify-content:center}
</style></head><body>
<div id="tip">正在加载安全验证，请稍候…</div><div id="verify"></div>
<script>
(function(){
  var TIP = document.getElementById('tip');
  window.__apkValidate = null;
  window.__apkGeetestError = '';
  function done(res){ window.__apkValidate = res || null; TIP.textContent = '验证完成'; }
  function fail(msg){ window.__apkGeetestError = String(msg || 'unknown');
    TIP.textContent = '安全验证加载失败：' + TIP.textContent; }
  __APK_SCRIPT__
})();
</script>
</body></html>"""


def _geetest_script(params: dict, session_id: str) -> str:
    """按 aigis 参数生成加载极验 SDK 的脚本（v3 有 challenge，v4 只有 gt）。

    v3/v4 都用 popup（覆盖式弹层）并主动 showCaptcha()：float 在独立窗口里
    只会先渲染一个「点击按钮开始验证」的小条，用户依然看不到要验证什么；
    popup 直接展开题目，且不依赖调用方额外点按钮。
    另外保留一次「兜底点击」：popup 若仍停在按钮态，自动点掉按钮展开面板。
    """
    gt = str(params.get("gt") or params.get("captcha_id") or "")
    challenge = str(params.get("challenge") or "")
    if challenge:
        return (
            "var s=document.createElement('script');"
            "s.src='https://static.geetest.com/static/js/gt.0.4.9.js';"
            "s.onload=function(){initGeetest({gt:%s,challenge:%s,offline:false,"
            "new_captcha:true,https:true,product:'popup',"
            "width:'300px',lang:'zh-cn'},function(c){"
            "var bump=function(){try{if(c.showBox){c.showBox();}"
            "else if(c.showCaptcha){c.showCaptcha();}}catch(e){}"
            "setTimeout(function(){try{var box=document.querySelector('.geetest_panel');"
            "if(!(box&&box.getBoundingClientRect().height>80)){"
            "var b=document.querySelector('.geetest_btn');if(b){b.click();}}}"
            "catch(e){}},700);};"
            "c.onReady(function(){"
            "TIP.textContent='请按下方提示完成验证：点选题目要求的图片，"
            "或按住滑块拖到最右端';bump();});"
            "c.onSuccess(function(){done(c.getValidate());});"
            "c.onError(function(e){fail((e&&(e.msg||e.code))||'verify error');});"
            "c.appendTo('#verify');});};"
            "s.onerror=function(){fail('无法加载极验 v3 SDK，请检查网络或代理');};"
            "document.head.appendChild(s);"
            % (json.dumps(gt), json.dumps(challenge)))
    return (
        "var s=document.createElement('script');"
        "s.src='https://static.geetest.com/v4/gt4.js';"
        "s.onload=function(){initGeetest4({captchaId:%s,riskType:%s,product:'popup',"
        "nextWidth:'320px',lang:'zho',protocol:'https://',"
        "userInfo:JSON.stringify({session_id:%s})},function(c){"
        # popup 建好后仍可能停在按钮态：主动 show 一次，再兜底点一次按钮
        "var bump=function(){try{"
        "if(c.showCaptcha){c.showCaptcha();}else if(c.showBox){c.showBox();}}"
        "catch(e){}"
        "setTimeout(function(){try{"
        "var box=document.querySelector('.geetest_box');"
        "if(!(box&&box.getBoundingClientRect().height>80)){"
        "var b=document.querySelector('.geetest_btn');if(b){b.click();}"
        "if(c.showCaptcha){c.showCaptcha();}}}"
        "catch(e){}},700);};"
        "if(c.onReady){c.onReady(function(){"
        "TIP.textContent='请按下方提示完成验证（拖动滑块 / 依次点选要求的图片）';"
        "bump();});}else{bump();}"
        "c.onSuccess(function(){done(c.getValidate());});"
        "c.onError(function(e){fail((e&&(e.msg||e.code))||'verify error');});"
        "c.appendTo('#verify');});};"
        "s.onerror=function(){fail('无法加载极验 v4 SDK，请检查网络或代理');};"
        "document.head.appendChild(s);"
        % (json.dumps(gt), json.dumps(str(params.get("risk_type") or "slide")),
           json.dumps(session_id or "")))


def open_geetest(session_id: str = "", params=None, parent=None,
                 title: str = "安全验证", timeout_s: int = 300,
                 name: str = "") -> dict:
    """弹出极验滑块，返回 getValidate() 的结果（对齐 TG 的 geetest.vue）。

    params 是 x-rpc-aigis 里解析出来的极验参数；session_id 一起带进去。
    name 是触发风控的账号名，写进标题和提示，避免用户不知道在给谁验证。
    返回 {"ok": bool, "validate": dict, "reason": str}。
    ok=True 时调用方应 build_aigis(session_id, validate) 拿到 aigis 串再重试接口。
    """
    ok_engine, engine_reason = webengine_available()
    if not ok_engine:
        return {"ok": False, "validate": {}, "reason": engine_reason}
    params = params if isinstance(params, dict) else {}
    if not (params.get("gt") or params.get("captcha_id")):
        return {"ok": False, "validate": {},
                "reason": "接口返回的安全验证参数不完整（缺少 gt/captcha_id）"}

    from PySide6.QtCore import QUrl, QTimer, Qt
    from PySide6.QtWidgets import QDialog, QApplication
    from PySide6.QtWebEngineWidgets import QWebEngineView

    who = str(name or "").strip()
    dlg = QDialog(parent)
    # 验证窗要足够大：九宫格点选题型比滑块高得多，420×460 会把题目挤出可视区
    # （实测 500×660 才完整露出九宫格 + 底部确认条），再留些余量
    dlg.resize(520, 740)
    dlg.setMinimumSize(460, 620)
    # 走项目统一弹窗外壳：原生标题栏是非客户区、QSS 改不到，深色主题下就是一条白带
    try:
        from ui_dark_dialog import DlgShell
    except Exception:
        from .ui_dark_dialog import DlgShell
    _title = f"需要人机验证 · {who}" if who else title
    shell = DlgShell(dlg, _title,
                     hint=("请在下方完成安全验证：按住滑块拖到最右端，或按图片提示依次点选。"
                           "验证通过会自动继续签到；点「取消验证」则跳过该账号。"))
    lay = shell.body
    lay.setContentsMargins(0, 0, 0, 0)     # 网页铺满，底部状态/按钮另有边距
    lay.setSpacing(0)
    view = QWebEngineView(dlg)
    lay.addWidget(view, 1)
    btn = shell.add_button("取消验证")
    shell.set_status(f"等待验证：{who}" if who else "等待验证")

    state = {"validate": None, "closed": False}

    def _cancel():
        state["closed"] = True
        dlg.reject()

    btn.clicked.connect(_cancel)
    try:
        dlg.finished.connect(lambda _r: state.__setitem__("closed", True))
    except Exception:
        pass

    html = _GEETEST_PAGE.replace("__APK_SCRIPT__", _geetest_script(params, session_id))
    # origin 伪装成官方域名：极验 SDK 会校验来源，file:// 会被拒
    view.setHtml(html, QUrl("https://user.miyoushe.com/"))

    def _poll():
        if state["closed"] or state["validate"]:
            return
        def _cb(val):
            if not val:
                return
            try:
                got = json.loads(val)
            except Exception:
                return
            if isinstance(got, dict) and got:
                state["validate"] = got
                state["closed"] = True
                dlg.accept()
        try:
            view.page().runJavaScript(
                "window.__apkValidate ? JSON.stringify(window.__apkValidate) : ''",
                _cb)
        except Exception:
            pass

    def _check_loaded():
        """6 秒还没渲染出验证面板就把原因写到状态栏，别让用户对着空白窗口发呆。"""
        if state["closed"] or state["validate"]:
            return
        def _cb(res):
            try:
                has_panel = bool(res)
            except Exception:
                has_panel = False
            if not has_panel and not state["closed"]:
                shell.set_status("验证面板未加载出来：请检查网络/代理后点取消重试")
        try:
            view.page().runJavaScript(
                "!!(document.querySelector('.geetest_panel,.geetest_box,"
                ".geetest_holder,.geetest_captcha'))", _cb)
        except Exception:
            pass

    timer = QTimer(dlg)
    timer.timeout.connect(_poll)
    timer.start(400)
    warm = QTimer(dlg)
    warm.setSingleShot(True)
    warm.timeout.connect(_check_loaded)
    warm.start(6000)
    if timeout_s and timeout_s > 0:
        killer = QTimer(dlg)
        killer.setSingleShot(True)
        killer.timeout.connect(_cancel)
        killer.start(int(timeout_s) * 1000)

    # 签到跑在后台线程，主窗口多半是最小化或被游戏盖住：不置顶等于没弹
    def _bring_front():
        try:
            dlg.raise_()
            dlg.activateWindow()
        except Exception:
            pass
        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes as _wt
                _u = ctypes.windll.user32
                hwnd = int(dlg.winId())
                # HWND_TOPMOST = -1，按指针宽度取补码，避免 32/64 位下溢出
                _mask = (1 << (8 * ctypes.sizeof(ctypes.c_void_p))) - 1
                # SWP_NOSIZE(0x0001) | SWP_NOMOVE(0x0002) = 不改变尺寸和位置
                _u.SetWindowPos(_wt.HWND(hwnd), ctypes.c_void_p(-1 & _mask),
                                0, 0, 0, 0, 0x0003)
            except Exception:
                pass
    try:
        scr = QApplication.primaryScreen()
        if scr is not None:
            geo = scr.availableGeometry()
            dlg.move(geo.center().x() - dlg.width() // 2,
                     max(geo.top(), geo.center().y() - dlg.height() // 2))
    except Exception:
        pass
    QTimer.singleShot(0, _bring_front)

    dlg.exec()
    timer.stop()
    if state["validate"]:
        return {"ok": True, "validate": state["validate"], "reason": ""}
    return {"ok": False, "validate": {}, "reason": "未完成安全验证（已取消或超时）"}
