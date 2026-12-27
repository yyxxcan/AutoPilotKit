# -*- coding: utf-8 -*-
"""
网页通道签到 / 人机验证窗口（对齐胡桃 WebView 方案）
==================================================
HTTP 直连签到触发极验（gt/challenge）时，胡桃不再本地逆算，而是弹出一个内嵌
WebView，让用户在官方页面上手动拖滑块完成验证并直接完成签到。本模块复刻这一路：

  open_web_signin(cookies, uid, region) -> dict
    用账号 Cookie 注入 WebEngine Profile，打开官方 luna 签到页；
    用户在页面里点「签到」并过验证（验证通过后页面会自行重放请求）；
    关闭窗口后重新查 luna/info 判断是否真的签到成功，如实返回结果。

依赖：PySide6-WebEngine（Qt 6.12 起为独立包，`pip install PySide6-WebEngine`）。
缺少时 webengine_available() 返回 False，调用方应提示而不是崩溃。
"""
import os

# 官方网页签到页（与 luna act_id 对齐；webstatic 旧地址会 302 到这里）
WEB_SIGNIN_URL = (
    "https://act.mihoyo.com/bbs/event/signin/hk4e/index.html"
    "?bbs_auth_required=true&act_id={act_id}&uid={uid}&region={region}"
    "&bbs_presentation_style=fullscreen&mhy_presentation_style=fullscreen")
DEFAULT_ACT_ID = "e202311201442471"
COOKIE_DOMAINS = (".mihoyo.com", ".miyoushe.com", ".hoyoverse.com")


def webengine_available() -> tuple:
    """检查 QtWebEngine 是否可用。返回 (可用, 原因)。"""
    try:
        from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401
        from PySide6.QtWebEngineCore import QWebEngineProfile  # noqa: F401
    except Exception as e:
        return False, (f"缺少 QtWebEngine（{type(e).__name__}: {e}），"
                       "请安装 PySide6-WebEngine 后重试")
    return True, ""


def build_signin_url(uid: str, region: str = "", act_id: str = "") -> str:
    """拼官方网页签到地址（region 缺省按 UID 前缀推断）。"""
    region = region or ("cn_gf01" if str(uid).startswith(("1", "2")) else "cn_qd01")
    return WEB_SIGNIN_URL.format(act_id=act_id or DEFAULT_ACT_ID,
                                 uid=uid, region=region)


def cookie_items(cookies: dict) -> list:
    """整理出可下发给浏览器的 Cookie 键值（过滤内部字段）。"""
    out = []
    for k, v in (cookies or {}).items():
        if not k or k.startswith("_") or k.startswith("challenge_"):
            continue
        if v is None or v == "":
            continue
        out.append((str(k), str(v)))
    return out


def make_network_cookie(name: str, value: str, domain: str):
    """构造 QNetworkCookie（延迟导入，未装 QtWebEngine 时本函数不会被调用）。"""
    from PySide6.QtNetwork import QNetworkCookie
    c = QNetworkCookie(str(name).encode("utf-8"), str(value).encode("utf-8"))
    c.setDomain(domain)
    c.setPath("/")
    c.setSecure(True)
    try:
        c.setSameSite(QNetworkCookie.SameSite.SameSiteNoneMode)
    except Exception:
        pass
    return c


def inject_cookies(store, cookies: dict, domains=COOKIE_DOMAINS) -> int:
    """把账号 Cookie 注入 WebEngine CookieStore，返回注入条数。"""
    from PySide6.QtCore import QUrl
    items = cookie_items(cookies)
    n = 0
    for name, value in items:
        for dom in domains:
            try:
                store.setCookie(make_network_cookie(name, value, dom),
                                QUrl(f"https://{dom.lstrip('.')}"))
                n += 1
            except Exception:
                break
    return n


def open_web_signin(cookies: dict, uid: str, region: str = "", act_id: str = "",
                    parent=None, timeout_ms: int = 0) -> dict:
    """打开网页签到窗口（阻塞到用户关闭）。

    返回 {"ok","signed","detail","url","cookies_injected","closed_by_user"}。
    ok 仅表示窗口流程正常结束；signed 恒为 None（窗口本身不判定结果，绝不伪造
    成功），是否签到成功必须由调用方用 verify_signed() 复核 luna/info。
    """
    ok_engine, reason = webengine_available()
    if not ok_engine:
        return {"ok": False, "signed": None, "detail": reason, "url": "",
                "cookies_injected": 0, "closed_by_user": False}

    from PySide6.QtCore import QUrl, QTimer
    from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel,
                                   QPushButton)
    from PySide6.QtWebEngineWidgets import QWebEngineView

    url = build_signin_url(uid, region, act_id)
    holder = {"last_url": url}

    dlg = QDialog(parent)
    dlg.setWindowTitle(f"需要人机验证 - UID {uid}")
    dlg.resize(980, 760)
    # 置顶：签到过程中主窗口会被最小化、定时签到还会缩到托盘，本窗口若不置顶
    # 会被其它程序压在后面，用户看不到也就无从完成验证（历史上因此白等超时）。
    try:
        from PySide6.QtCore import Qt as _Qt
        dlg.setWindowFlag(_Qt.WindowStaysOnTopHint, True)
    except Exception:
        pass
    # 项目统一弹窗外壳：去原生边框 + 自绘深色标题条 + 同款主/次按钮
    # （原生标题栏是非客户区，QSS 改不到，深色主题下就是一条白带）
    try:
        from ui_dark_dialog import DlgShell
    except Exception:                     # 以包方式导入（python -m src.xxx）
        from .ui_dark_dialog import DlgShell
    shell = DlgShell(
        dlg, f"需要人机验证 - UID {uid}",
        hint=("本账号签到触发人机验证，需要您手动处理：\n"
              "1. 在下方页面里点一下签到按钮；\n"
              "2. 弹出滑块就按住拖到缺口；\n"
              "3. 完成后关闭本窗口，软件会自动复核是否签到成功。"))
    lay = shell.body
    lay.setContentsMargins(0, 0, 0, 0)     # 网页铺满，底部状态/按钮另有边距
    lay.setSpacing(0)

    # 独立 off-the-record Profile：不污染主程序缓存，关窗即丢弃登录态
    from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEnginePage
    profile = QWebEngineProfile(dlg)          # 不传名字 = 非持久化（off-the-record）
    view = QWebEngineView(dlg)
    view.setPage(QWebEnginePage(profile, view))
    store = profile.cookieStore()
    injected = inject_cookies(store, cookies)
    view.setUrl(QUrl(url))
    lay.addWidget(view, 1)

    shell.set_status(f"已注入 {injected} 个 Cookie")
    btn_reload = shell.add_button("刷新页面")
    btn_close = shell.add_button("完成验证", primary=True)

    btn_reload.clicked.connect(view.reload)
    btn_close.clicked.connect(dlg.accept)

    def _on_load(ok):
        if ok:
            cur = view.url().toString()
            holder["last_url"] = cur
            shell.set_status("页面已加载：" + cur[:80])

    def _on_title(title):
        # 页面脚本改标题时顺带提示，便于用户确认是否已登录成功
        if title:
            shell.set_status(title[:80])

    view.loadFinished.connect(_on_load)
    view.titleChanged.connect(_on_title)

    if timeout_ms and timeout_ms > 0:
        QTimer.singleShot(timeout_ms, dlg.accept)

    # 先 show 再 raise/activate：光靠 exec 内部 show 的窗口不会主动抢焦点，
    # 用户正在别的窗口时可能根本注意不到验证窗口已经弹出。
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    dlg.exec()
    return {"ok": True, "signed": None, "detail": "窗口已关闭",
            "url": holder["last_url"], "cookies_injected": injected,
            "closed_by_user": True}


# ---------------- 极验滑块（沿用登录区的实现，对齐 TG geetest.vue） -------------
# TG 的极验不是网页活动页，而是一个内嵌极验 SDK 的小窗：v3 用 gt.0.4.9.js +
# initGeetest(gt, challenge)，v4 用 gt4.js + initGeetest4(captchaId, riskType)。
# 这套壳已在登录（x-rpc-aigis）流程里生产使用，签到侧直接复用，
# 不再维护第二份 SDK 参数，避免两处初始化各自漂移。
GEETEST_TITLE_PREFIX = "GT_RESULT:"          # 兼容旧调用方的常量引用


def open_geetest(gt_data: dict, parent=None, timeout_ms: int = 0,
                 name: str = "") -> dict:
    """弹出内嵌极验滑块窗口（阻塞到验证完成 / 用户取消 / 超时）。

    gt_data 来自 mihoyo_checkin.create_verification()：
      v3：{"gt", "challenge", "new_captcha"}   → initGeetest + gt.0.4.9.js
      v4：{"gt", "risk_type", "use_v4": True}  → initGeetest4 + gt4.js
    name 是触发风控的账号名，写进窗口标题，用户一眼知道在给哪个号验证。
    返回 {"ok","result","detail"}：result 是极验 getValidate() 的原始对象，
    原样交给 verifyVerification 换 challenge；取消 / 超时一律 ok=False。
    """
    ok_engine, reason = webengine_available()
    if not ok_engine:
        return {"ok": False, "result": None, "detail": reason}
    data = dict(gt_data or {})
    if not str(data.get("gt") or "").strip():
        return {"ok": False, "result": None, "detail": "极验参数缺少 gt / captcha_id"}
    try:
        import webview_login as _wl
    except Exception:
        try:
            from . import webview_login as _wl
        except Exception as e:
            return {"ok": False, "result": None, "detail": f"极验窗口不可用：{e}"}
    try:
        win = _wl.open_geetest(
            "", data, parent=parent, title="需要人机验证", name=str(name or ""),
            timeout_s=int(timeout_ms / 1000.0) if timeout_ms and timeout_ms > 0 else 300)
    except Exception as e:
        return {"ok": False, "result": None, "detail": f"极验窗口异常：{e}"}
    val = win.get("validate") if isinstance(win, dict) else None
    if isinstance(win, dict) and win.get("ok") and isinstance(val, dict) and val:
        return {"ok": True, "result": val, "detail": "极验验证通过"}
    return {"ok": False, "result": None,
            "detail": str((win or {}).get("reason") or "极验滑块未完成（已取消或超时）")}


def verify_signed(cookies: dict, uid: str, data_dir: str = "") -> dict:
    """关窗后复核 luna/info，返回真实签到状态（不猜、不假定成功）。"""
    import mihoyo_checkin
    info = mihoyo_checkin.genshin_sign_info(dict(cookies or {}), str(uid),
                                            data_dir=data_dir or None)
    return {"retcode": info.get("retcode"), "is_sign": info.get("is_sign"),
            "message": info.get("message"), "total": info.get("total")}


def run_standalone(argv=None) -> int:
    """命令行入口：python -m src.webview_checkin <ltuid> [uid]

    读取本机账号存储里的 Cookie，打开网页签到窗口，关闭后打印 luna/info 复核结果。
    """
    import json
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("用法：python -m src.webview_checkin <米游社ID> [游戏 UID]")
        return 2
    ltuid = argv[0]
    import mihoyo_notes
    base = mihoyo_notes.data_root(os.environ.get("APPDATA", ""))
    acc_path = os.path.join(base, "accounts", f"{ltuid}.json")
    if not os.path.isfile(acc_path):
        print("找不到账号文件：", acc_path)
        return 2
    acc = mihoyo_notes.load_account_json(acc_path) or {}
    uid = argv[1] if len(argv) > 1 else str(acc.get("_game_uid") or "")
    if not uid:
        print("账号里没有游戏 UID，请在命令后面补一个 UID")
        return 2

    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    res = open_web_signin(acc, uid)
    print(json.dumps(res, ensure_ascii=False))
    try:
        import mihoyo_checkin
        info = mihoyo_checkin.genshin_sign_info(acc, uid, data_dir=base)
        print("luna/info 复核结果：", json.dumps(
            {k: info.get(k) for k in ("retcode", "is_sign", "message")},
            ensure_ascii=False))
    except Exception as e:
        print("复核失败：", e)
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(run_standalone())
