# -*- coding: utf-8 -*-
"""米游社便签 1034 人机验证（极验 v3）闭环。

背景：dailyNote / index / spiralAbyss 这类战绩详情接口在被判定为第三方请求时
返回 retcode=1034，必须完成一次极验（拖滑块）拿到 x-rpc-challenge，之后一段时间内
带该头请求才放行。派遣剩余时间、参量质变仪冷却只在 dailyNote 里有，所以要走这一步。

流程（与胡桃一致）：
1. GET  card/wapi/createVerification?is_high=true   -> gt + challenge
2. 内嵌 WebView 加载极验，用户拖滑块              -> geetest_challenge / geetest_validate
3. POST card/wapi/verifyVerification               -> x-rpc-challenge
4. 请求 dailyNote 时带 x-rpc-challenge 头

本模块只做取 challenge 的动作，业务重试由调用方负责。
"""

import json
import time
import urllib.error
import urllib.request

import mihoyo_notes as mn

WAPI = "https://api-takumi-record.mihoyo.com/game_record/app/card/wapi"
DAILY_NOTE_PATH = "/game_record/app/genshin/api/dailyNote"

# 未取到主程序主题时的兜底：按深色主题显示（主程序默认深色）
_DEFAULT_THEME = {"bg": "#3B3B3B", "fg": "#DCDCDC"}


class VerificationError(RuntimeError):
    """极验流程失败（网络、参数或用户取消）。"""


def _ctx(poller, cookies):
    """准备一次请求需要的 cookie / 设备指纹。"""
    ltuid = str(cookies.get("ltuid_v2") or cookies.get("ltuid"))
    device_id = cookies.get("device_id") or mn._fallback_device_id()
    fp_file = poller._fp_file(ltuid)
    fp = mn.generate_fp(device_id, mn._cookie_str(cookies), fp_file)
    return ltuid, device_id, fp, fp_file


def _full_cookie(cookies) -> str:
    """极验接口认全量 cookie，只有 stoken 会被当成第三方请求。"""
    pairs = [
        ("ltuid_v2", cookies.get("ltuid_v2") or cookies.get("ltuid")),
        ("ltmid_v2", cookies.get("ltmid_v2") or cookies.get("mid")),
        ("account_id_v2", cookies.get("account_id_v2")),
        ("account_mid_v2", cookies.get("account_mid_v2")),
        ("cookie_token_v2", cookies.get("cookie_token_v2")),
        ("ltoken_v2", cookies.get("ltoken_v2")),
        ("stoken_v2", cookies.get("stoken_v2")),
        ("stoken", cookies.get("stoken")),
        ("ltuid", cookies.get("ltuid")),
        ("ltmid", cookies.get("mid")),
        ("mid", cookies.get("mid")),
        ("cookie_token", cookies.get("cookie_token")),
    ]
    return "; ".join("{}={}".format(k, v) for k, v in pairs if v)


def create_verification(poller, cookies, challenge_path=DAILY_NOTE_PATH) -> dict:
    """取极验参数。返回 {gt, challenge}，失败抛 VerificationError。"""
    ltuid, device_id, fp, fp_file = _ctx(poller, cookies)
    query = {"is_high": "true"}
    headers = mn._base_headers(cookies, device_id, fp, fp_file)
    headers["Cookie"] = _full_cookie(cookies)
    headers["Referer"] = "https://webstatic.mihoyo.com/"
    headers["x-rpc-challenge_game"] = "2"
    headers["x-rpc-challenge_path"] = challenge_path
    headers["DS"] = mn.get_ds(query, salt=mn.SALT)
    url = WAPI + "/createVerification?is_high=true"
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:                                  # noqa: BLE001
        raise VerificationError("发起验证失败：{}".format(e))
    if data.get("retcode") != 0:
        raise VerificationError("发起验证失败：retcode={} {}".format(
            data.get("retcode"), data.get("message") or ""))
    payload = data.get("data") or {}
    if not payload.get("gt") or not payload.get("challenge"):
        raise VerificationError("验证参数不完整：{}".format(payload))
    return {"gt": str(payload["gt"]), "challenge": str(payload["challenge"])}


def verify_verification(poller, cookies, challenge, validate, gt="",
                        challenge_path=DAILY_NOTE_PATH) -> str:
    """提交滑块结果，换回 x-rpc-challenge。"""
    ltuid, device_id, fp, fp_file = _ctx(poller, cookies)
    body = {"geetest_challenge": challenge,
            "geetest_validate": validate,
            "geetest_seccode": "{}|jordan".format(validate)}
    headers = mn._base_headers(cookies, device_id, fp, fp_file)
    headers["Cookie"] = _full_cookie(cookies)
    headers["Referer"] = "https://webstatic.mihoyo.com/"
    headers["Content-Type"] = "application/json"
    headers["x-rpc-challenge_game"] = "2"
    headers["x-rpc-challenge_path"] = challenge_path
    headers["DS"] = mn.get_ds({}, body=body, salt=mn.SALT)
    raw = json.dumps(body).encode("utf-8")
    try:
        req = urllib.request.Request(WAPI + "/verifyVerification", data=raw,
                                     headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:                                  # noqa: BLE001
        raise VerificationError("提交验证失败：{}".format(e))
    if data.get("retcode") != 0:
        raise VerificationError("提交验证失败：retcode={} {}".format(
            data.get("retcode"), data.get("message") or ""))
    result = (data.get("data") or {}).get("challenge")
    if not result:
        raise VerificationError("验证通过但没有拿到 challenge：{}".format(data.get("data")))
    return str(result)


# ---------------------------------------------------------------------------
# 弹窗：内嵌 WebView 加载极验，用户拖滑块
# ---------------------------------------------------------------------------
_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"/>
<style>
 html,body{margin:0;padding:0;background:__BG__;overflow:hidden;}
 body{display:flex;align-items:flex-end;justify-content:center;height:100vh;
      padding-bottom:250px;box-sizing:border-box;overflow:hidden;}
 #tip{position:fixed;left:0;top:0;width:100%;height:100%;display:flex;
      align-items:center;justify-content:center;color:__FG__;background:__BG__;
      font:13px "Microsoft YaHei",sans-serif;text-align:center;padding:0 16px;}
 #captcha{position:relative;width:300px;min-height:44px;}
 /* 极验的全页点击层：白底 + 10px 浅灰阴影 + 边框，还比卡片偏右一圈，
    深色主题下会在卡片右侧露一块白、上下露两条白线 */
 .geetest_fullpage_click_box {
   background: transparent !important;
   box-shadow: none !important;
   border: 0 !important;
   outline: 0 !important;
 }

</style>
<script src="https://static.geetest.com/static/js/gt.0.4.9.js"></script>
</head><body>
<div id="tip">正在加载验证码…</div>
<div id="captcha"></div>
<script>
window.__gt_result = "";
window.__gt_error = "";
// 极验把浮层按 captcha 的偏移量自己定位，窗口比面板宽时整体偏右。
// 这里按实测矩形把浮层面板夹到视口正中（左右上下留白均等）。
function __centerBox() {
  var w = document.querySelector('.geetest_widget');
  if (!w) { return; }
  var r = w.getBoundingClientRect();
  if (r.width < 20 || r.height < 20) { return; }
  var dx = (window.innerWidth - r.width) / 2 - r.left;
  var dy = (window.innerHeight - r.height) / 2 - r.top;
  if (Math.abs(dx) < 1 && Math.abs(dy) < 1) { return; }
  var cl = parseFloat(w.style.left || '0') || 0;
  var ct = parseFloat(w.style.top || '0') || 0;
  w.style.left = (cl + dx) + 'px';
  w.style.top = (ct + dy) + 'px';
}
setInterval(__centerBox, 200);
window.onerror = function (m, src, line) {
  window.__gt_error = 'JS:' + m + ' @' + line;
};
window.addEventListener('unhandledrejection', function (e) {
  window.__gt_error = 'P:' + (e && e.reason ? String(e.reason) : 'unknown');
});
var GT = "__GT__";
var CH = "__CH__";
function boot(attempt) {
  if (typeof initGeetest !== 'function') {
    if (attempt < 60) { setTimeout(function () { boot(attempt + 1); }, 250); }
    else { document.getElementById('tip').innerText = '验证码脚本加载失败，请检查网络'; }
    return;
  }
  document.getElementById('tip').style.display = 'none';
  initGeetest({gt: GT, challenge: CH, new_captcha: true, offline: false,
               product: '__PRODUCT__', width: '300px', lang: 'zh-cn'}, function (obj) {
    obj.appendTo('#captcha');
    obj.onSuccess(function () {
      var v = obj.getValidate() || {};
      window.__gt_result = JSON.stringify({
        challenge: v.geetest_challenge || CH,
        validate: v.geetest_validate || '',
        seccode: v.geetest_seccode || ''});
    });
    obj.onError(function (e) { window.__gt_error = String(e); });
  });
}
boot(0);
</script></body></html>"""


def _build_dialog_classes():
    """延迟导入 QtWebEngine，未安装时返回 None，不拖累主程序启动。"""
    try:
        from PySide6.QtCore import Qt, QTimer, QUrl
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout
    except Exception:                                       # noqa: BLE001
        return None

    class GeetestDialog(QDialog):
        """极验滑块窗口。accepted 后 challenge / validate 两个属性可用。"""

        POLL_MS = 400
        LIFETIME_MS = 300000
        PRODUCT = "float"

        def __init__(self, parent, gt, challenge, account_name="", theme=None):
            super().__init__(parent)
            self.challenge = ""
            self.validate = ""
            self._err = ""
            self.setWindowTitle("米游社人机验证{}".format(
                " - " + account_name if account_name else ""))
            # 窗口本体与网页底色跟随主程序主题；极验面板本身是白卡，
            # 深色主题下只当它是浮在上面的卡片，不额外加白底。
            th = dict(_DEFAULT_THEME)
            if isinstance(theme, dict):
                th.update({k: v for k, v in theme.items() if v})
            self._bg = str(th.get("bg") or _DEFAULT_THEME["bg"])
            self._fg = str(th.get("fg") or _DEFAULT_THEME["fg"])
            self.setStyleSheet(
                "QDialog{{background:{0};}}"
                "QLabel{{color:{1};font-size:12px;background:transparent;}}".format(
                    self._bg, self._fg))
            # 置顶：主窗口上的浮屏日志等置顶窗会压住模态框，用户看不到滑块。
            # 先设 flags 再设模态，避免 setWindowFlags 把 windowModality 重置掉。
            self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
            self.setModal(True)
            self.resize(440, 560)

            lay = QVBoxLayout(self)
            lay.setContentsMargins(10, 8, 10, 8)
            lay.setSpacing(6)
            self._tip = QLabel("按提示完成验证，通过后自动提交（窗口已置顶）。", self)
            lay.addWidget(self._tip)

            self._view = QWebEngineView(self)
            lay.addWidget(self._view, 1)
            try:
                from PySide6.QtGui import QColor
                self._view.page().setBackgroundColor(QColor(self._bg))
            except Exception:                           # noqa: BLE001
                pass

            try:
                # QtWebEngine 自带 UA 会被极验判为异常客户端
                self._view.page().profile().setHttpUserAgent(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
            except Exception:                               # noqa: BLE001
                pass

            html = (_HTML.replace("__GT__", gt)
                 .replace("__CH__", challenge)
                 .replace("__BG__", self._bg)
                 .replace("__FG__", self._fg)
                 .replace("__PRODUCT__", self.PRODUCT))
            self._view.setHtml(html, QUrl("https://webstatic.mihoyo.com/"))

            self._timer = QTimer(self)
            self._timer.setInterval(self.POLL_MS)
            self._timer.timeout.connect(self._poll)
            self._timer.start()

            # 人不在电脑前时别把窗口一直挂着，超时自动关
            self._life = QTimer(self)
            self._life.setSingleShot(True)
            self._life.timeout.connect(self.reject)
            self._life.start(self.LIFETIME_MS)
            self._center_on_parent(parent)

        def _center_on_parent(self, parent):
            """居中到父窗口；没有父窗口就居中到屏幕，避免弹在屏幕外。"""
            try:
                g = None
                if parent is not None:
                    p = parent.window()
                    if p is not None and p.isVisible():
                        g = p.frameGeometry()
                if g is None:
                    from PySide6.QtWidgets import QApplication
                    scr = QApplication.primaryScreen()
                    if scr is not None:
                        g = scr.availableGeometry()
                if g is None:
                    return
                r = self.frameGeometry()
                r.moveCenter(g.center())
                self.move(r.topLeft())
            except Exception:                               # noqa: BLE001
                pass

        def showEvent(self, e):
            """保证窗口一定前置，不被主窗口或浮屏日志挡住。"""
            super().showEvent(e)
            try:
                self.raise_()
                self.activateWindow()
            except Exception:                               # noqa: BLE001
                pass

        def _poll(self):
            try:
                self._view.page().runJavaScript(
                    "(window.__gt_result||'')+'||'+(window.__gt_error||'')",
                    self._on_poll)
            except Exception:                               # noqa: BLE001
                pass

        def _on_poll(self, value):
            text = str(value or "")
            result, _, err = text.partition("||")
            if err:
                self._err = err
                try:
                    self._tip.setText("验证加载失败：{}".format(err[:60]))
                except Exception:                           # noqa: BLE001
                    pass
                return
            if not result:
                return
            try:
                d = json.loads(result)
            except Exception:                               # noqa: BLE001
                return
            validate = str(d.get("validate") or "")
            if not validate:
                return
            self.challenge = str(d.get("challenge") or "")
            self.validate = validate
            self._timer.stop()
            self.accept()

        def closeEvent(self, e):
            try:
                self._timer.stop()
            except Exception:                               # noqa: BLE001
                pass
            super().closeEvent(e)

    return GeetestDialog


def run_geetest_dialog(parent, gt, challenge, account_name="", theme=None) -> tuple:
    """弹出验证窗口，返回 (challenge, validate)；取消返回 ("", "")。"""
    cls = _build_dialog_classes()
    if cls is None:
        raise VerificationError("缺少 QtWebEngine 组件，无法弹出验证窗口")
    dlg = cls(parent, gt, challenge, account_name, theme)
    ok = dlg.exec()
    if not ok:
        return "", ""
    return dlg.challenge, dlg.validate


def verify_with_dialog(poller, cookies, parent=None, account_name="", theme=None) -> str:
    """完整流程：取参数 -> 弹窗 -> 换 challenge。返回 x-rpc-challenge，取消抛 VerificationError。"""
    info = create_verification(poller, cookies)
    ch, validate = run_geetest_dialog(parent, info["gt"], info["challenge"], account_name, theme)
    if not validate:
        raise VerificationError("已取消验证")
    return verify_verification(poller, cookies, ch, validate, gt=info["gt"])
