# -*- coding: utf-8 -*-
"""旅行工具窗口（米游社 App「旅行工具」同款入口页）。

设计：
- 自建的那一屏只做「入口导航」，等同于 App 旅行工具页的图标宫格；
  每个工具点进去都是米游社 / 米哈游的官方页面，不做二次复刻。
- 所有跳转都在同一个内嵌窗口内完成（target=_blank 也并入当前视图），
  顶部工具条提供 返回 / 前进 / 工具列表 / 刷新 / 系统浏览器 / 关闭。
- 复用 webview_checkin 的 WebEngine 可用性检查与 Cookie 注入逻辑，
  同一份持久化 profile，窗口内扫码一次长期有效。
"""

from __future__ import annotations

import html
import os

DEFAULT_TITLE = "旅行工具"

# ---------------------------------------------------------------------------
# 工具栏图标与配色
# 图标原图（白底单色 PNG）随包放在 src/assets/travel_icons，运行时按当前主题
# 重新着色：深色主题用浅灰图标，浅色主题用深灰图标，切换主题后立即重算。
# 不直接使用原图颜色，避免浅色主题下白图标隐形。
# ---------------------------------------------------------------------------
_ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "assets", "travel_icons")
_ICON_FILES = {
    "back": "back.png",
    "fwd": "fwd.png",
    "list": "list.png",
    "refresh": "refresh.png",
    "browser": "browser.png",
}
# 两套工具栏配色（深色 / 浅色）。浅色这套是配套自设计：工具栏取整窗相近的浅灰，
# 图标用深蓝灰，hover 用中性浅灰，与主界面浅色主题一致。
_TRAVEL_COLORS = {
    True: {   # 深色主题
        "bar": "#2C2C2C", "hover": "#3D3D3D", "press": "#4A4A4A",
        "ico": "#F2F2F2", "ico_h": "#FFFFFF", "ico_off": "#6E6E6E",
        "text": "#9E9E9E", "line": "#3A3A3A",
    },
    False: {  # 浅色主题
        "bar": "#F4F5F7", "hover": "#E4E7ED", "press": "#D9DCE3",
        "ico": "#5A6270", "ico_h": "#16181D", "ico_off": "#BFC5CE",
        "text": "#515867", "line": "#E4E7ED",
    },
}
_ICON_CACHE: dict = {}


def _is_dark_theme() -> bool:
    """当前是否深色主题；取主程序的主题标志，取不到时退回窗口亮度判断。"""
    try:
        import main as _m  # noqa: PLC0415 - 避免与主程序循环导入
        return bool(getattr(_m, "_THEME_DARK", True))
    except Exception:  # noqa: BLE001
        try:
            from PySide6.QtWidgets import QApplication  # noqa: PLC0415
            app = QApplication.instance()
            return app.palette().window().color().lightness() < 128
        except Exception:  # noqa: BLE001
            return True


def _travel_colors() -> dict:
    return _TRAVEL_COLORS[_is_dark_theme()]


def _tinted_icon(name: str, color: str, size: int = 18):
    """把图标按 color 重新着色（只保留 alpha 形状），结果按 (名, 色, 尺寸) 缓存。"""
    fn = _ICON_FILES.get(name)
    if not fn:
        return None
    path = os.path.join(_ICON_DIR, fn)
    if not os.path.exists(path):
        return None
    key = (name, color, size)
    hit = _ICON_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        from PySide6.QtCore import Qt  # noqa: PLC0415
        from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap  # noqa: PLC0415

        pm = QPixmap(path)
        if pm.isNull():
            return None
        # 放大两倍再绘制，高 DPI 缩放下边缘不糊
        src = pm.scaled(size * 2, size * 2, Qt.KeepAspectRatio,
                        Qt.SmoothTransformation)
        out = QPixmap(src.size())
        out.fill(Qt.transparent)
        _p = QPainter(out)
        _p.drawPixmap(0, 0, src)
        _p.setCompositionMode(QPainter.CompositionMode_SourceIn)
        _p.fillRect(out.rect(), QColor(color))
        _p.end()
        icon = QIcon(out)
        _ICON_CACHE[key] = icon
        return icon
    except Exception:  # noqa: BLE001
        return None


def _close_icon(color: str, size: int = 18):
    """关闭按钮图标：斜叉（素材里没有关闭图，用同一套线宽与色值现画）。"""
    key = ("__close__", color, size)
    hit = _ICON_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        from PySide6.QtCore import QPointF, Qt  # noqa: PLC0415
        from PySide6.QtGui import (QColor, QIcon, QPainter, QPen,  # noqa: PLC0415
                                   QPixmap)

        px = size * 2
        pm = QPixmap(px, px)
        pm.fill(Qt.transparent)
        _p = QPainter(pm)
        _p.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(QColor(color))
        pen.setWidthF(2.0 * 2)
        pen.setCapStyle(Qt.RoundCap)
        _p.setPen(pen)
        m = px * 0.30
        _p.drawLine(QPointF(m, m), QPointF(px - m, px - m))
        _p.drawLine(QPointF(px - m, m), QPointF(m, px - m))
        _p.end()
        icon = QIcon(pm)
        _ICON_CACHE[key] = icon
        return icon
    except Exception:  # noqa: BLE001
        return None

# 米游社「旅行工具」官方聚合页：胡桃工具箱 Snap Hutao 的「旅行工具」按钮打开的
# 就是这个地址（MiHoYoJSBridgeWebView2ContentProvider.ChineseSource），不自建宫格。
TOOLBOX_URL = ("https://webstatic.mihoyo.com/bbs/event/e20200511toolbox/index.html"
               "?game_biz=ys_cn")

# 该页是移动端 H5，桌面 UA 会被页面判定为「请使用米游社APP打开」，故伪装安卓 UA。
# 末尾的 miHoYoBBS/x.y.z 是米游社 App 标识，页面靠它解析 appVersion 决定走新版 JS 桥。
# 对齐胡桃工具箱 SaltConstants.CNVersion（网页桥算出的签名需与该版本号配套，否则服务端 5003）
APP_VERSION = "2.119.0"
MOBILE_UA = ("Mozilla/5.0 (Linux; Android 13; PGT-AN20 Build/TP1A.220905.001) "
             "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 "
             f"Mobile Safari/537.36 miHoYoBBS/{APP_VERSION}")

# 工具条目：(分组, 名称, 地址, 说明)
# 地址为空表示该工具只在米游社 App 内提供，网页端没有对应页面（点击给提示，不做死链）。
TOOLS = (
    ("工具", "原神战绩",
     "https://webstatic.mihoyo.com/app/community-game-records/index.html"
     "?bbs_presentation_style=no_header&game_id=2",
     "角色养成、区域探索、深境螺旋、抽卡记录"),
    ("工具", "旅行者札记", "", "每日活跃度与摩拉收入，仅米游社 App 内提供"),
    ("工具", "养成计算器",
     "https://act.mihoyo.com/ys/event/calculator/index.html",
     "角色 / 武器 / 圣遗物养成消耗计算"),
    ("工具", "阵容广场",
     "https://webstatic.mihoyo.com/ys/event/lineup-fe/index.html#/m/index",
     "查看与参考其他旅行者的配队方案"),
    ("工具", "归忆星旅", "", "旅途回忆相册，仅米游社 App 内提供"),
    ("工具", "卡牌广场",
     "https://webstatic.mihoyo.com/ys/event/bbs-lineup-qskp/index.html#/pc/home",
     "七圣召唤牌组分享与查询"),
    ("工具", "大地图",
     "https://act.mihoyo.com/ys/app/interactive-map/index.html#/map/2",
     "提瓦特大地图，材料与怪物点位、收集路线"),
    ("工具", "观测枢",
     "https://baike.mihoyo.com/ys/obc/",
     "角色、武器、任务词条与攻略库"),
    ("工具", "冒险互助", "", "求助与互助板块，仅米游社 App 内提供"),
    ("工具", "招募广场", "", "联机组队招募，仅米游社 App 内提供"),
    ("工具", "米游铺",
     "https://www.mihoyogift.com/ys",
     "官方周边商城"),
    ("工具", "壁纸", "", "官方壁纸以社区帖形式发布，仅米游社 App 内提供"),
    ("工具", "漫画",
     "https://ys.mihoyo.com/main/manga",
     "原神官方漫画"),
    ("工具", "客服", "", "游戏内问题反馈与客服工单，仅米游社 App 内提供"),
    ("工具", "留影叙佳期", "", "官方拍照分享活动，仅米游社 App 内提供"),
    ("工具", "电子杂志", "", "原神电子杂志，仅米游社 App 内提供"),
    ("工具", "千音雅集", "", "音乐小游戏，仅米游社 App 内提供"),
    ("小游戏", "飞行挑战", "", "风之翼飞行小游戏，仅米游社 App 内提供"),
    ("小游戏", "弦上回音", "", "节奏音游小游戏，仅米游社 App 内提供"),
)

# 窗口工具条上的快捷入口（保留原有常用直链）
QUICK = (
    ("原神社区", "https://www.miyoushe.com/ys/"),
    ("签到福利",
     "https://act.mihoyo.com/bbs/event/signin/hk4e/index.html"
     "?act_id=e202311201442471"),
)

_PROFILE = None
_PROFILE_NAME = "travel-tools"


def parse_cookie_str(cookie: str) -> dict:
    """把 ``a=1; b=2`` 形式的 Cookie 串解析成 dict（值中的 ``=`` 保留）。"""
    out = {}
    for part in str(cookie or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def tool_by_name(name: str):
    """按名称取工具条目；找不到返回 None。"""
    for item in TOOLS:
        if item[1] == name:
            return item
    return None


def webengine_ready():
    """WebEngine 是否可用，返回 (bool, 原因)。"""
    try:
        import webview_checkin as _wv
    except Exception as exc:  # noqa: BLE001 - 缺包时给出可读原因
        return False, f"内嵌浏览器模块不可用：{exc}"
    try:
        return bool(_wv.webengine_available()), ""
    except Exception as exc:  # noqa: BLE001
        return False, f"内嵌浏览器检测失败：{exc}"


def _profile_root() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "AutoPilotKit", "web_profile", "travel")
    try:
        os.makedirs(path, exist_ok=True)
    except Exception:  # noqa: BLE001 - 目录不可建时退回内存态
        pass
    return path


def shared_profile():
    """所有旅行工具窗口共用的持久化 profile，扫码登录一次即可长期复用。"""
    global _PROFILE
    if _PROFILE is not None:
        return _PROFILE
    from PySide6.QtWebEngineCore import QWebEngineProfile

    root = _profile_root()
    prof = QWebEngineProfile(_PROFILE_NAME)
    try:
        prof.setPersistentStoragePath(os.path.join(root, "storage"))
        prof.setCachePath(os.path.join(root, "cache"))
        prof.setPersistentCookiesPolicy(QWebEngineProfile.ForcePersistentCookies)
    except Exception:  # noqa: BLE001
        pass
    # 移动端 H5 只认手机 UA（对应 Snap Hutao 的 SetMobileUserAgent）
    try:
        prof.setHttpUserAgent(MOBILE_UA)
    except Exception:  # noqa: BLE001
        pass
    _PROFILE = prof
    return prof


# --------------------------------------------------------------------------- #
# 页面注入脚本：照 Snap Hutao 的 MiHoYoJavaScripts 三件套实现
#   1) InitializeJsInterfaceScript —— 暴露 window.MiHoYoJSInterface 并回填 cookie
#   2) HideScrollBarScript        —— 隐藏滚动条，视觉贴合 App
#   3) ConvertMouseToTouchScript  —— 鼠标事件转 touch，移动端 H5 才有点击响应
# --------------------------------------------------------------------------- #
_SCRIPT_PREFIX = "gmt-travel"

_JS_HIDE_SCROLLBAR = r"""
(function () {
  function apply() {
    if (!document.body) { document.addEventListener('DOMContentLoaded', apply); return; }
    var s = document.createElement('style');
    s.id = '__gmt_hide_scrollbar';
    s.textContent = '::-webkit-scrollbar{width:0px;height:0px;display:none!important}' +
                    'html,body{scrollbar-width:none;-ms-overflow-style:none}';
    (document.head || document.body).appendChild(s);
  }
  apply();
})();
"""

_JS_MOUSE_TO_TOUCH = r"""
(function () {
  if (window.__gmtTouchBridge) { return; }
  window.__gmtTouchBridge = true;
  function fire(type, e) {
    var t = document.createTouch(window, e.target, Date.now(), e.clientX, e.clientY,
                                 e.pageX, e.pageY, e.screenX, e.screenY);
    var list = document.createTouchList(t);
    var ev = document.createEvent('TouchEvent');
    ev.initTouchEvent(type, true, true, window, 0, false, false, false, false,
                      list, list, list, 1.0, 0, 0);
    e.target.dispatchEvent(ev);
  }
  function onEnd(type, e) {
    if (e.pointerType && e.pointerType !== 'mouse') { return; }
    if (type === 'mousedown') { fire('touchstart', e); }
    else if (type === 'mousemove') { if (e.buttons) { fire('touchmove', e); } }
    else { fire('touchend', e); }
  }
  ['mousedown', 'mousemove', 'mouseup'].forEach(function (t) {
    document.addEventListener(t, function (e) { onEnd(t, e); }, true);
  });
})();
"""


def _js_bridge(cookies=None):
    """生成 MiHoYoJSInterface 桩：把账号 Cookie 直接喂给页面，等价于胡桃的 JS 桥。"""
    import json

    cookie_map = dict(cookies or {})
    token = cookie_map.get("cookie_token", "")
    return r"""
(function () {
  if (window.__gmtBridgeReady) { return; }
  window.__gmtBridgeReady = true;
  var CK = __CK__;
  var CT = __CT__;
  // 关键：Qt 的 QWebEngineCookieStore.setCookie 在本项目实测里会被静默丢弃
  // （cookieAdded 一次都不触发、F12 里 document.cookie 也没有），所以不能只靠
  // CookieStore 注入登录态，必须在页面上下文里自己写一遍 document.cookie。
  // 按当前 hostname 选父域，保证 api-takumi / bbs-api 等子域请求也带上。
  function gmtSeedCookies() {
    try {
      var host = location.hostname || '';
      var dom = '';
      if (/(^|\.)mihoyo\.com$/.test(host)) { dom = '.mihoyo.com'; }
      else if (/(^|\.)miyoushe\.com$/.test(host)) { dom = '.miyoushe.com'; }
      else if (/(^|\.)hoyoverse\.com$/.test(host)) { dom = '.hoyoverse.com'; }
      if (!dom) { return; }
      var ok = [];
      for (var k in CK) {
        var v = CK[k];
        if (v === null || v === undefined || v === '') { continue; }
        v = String(v);
        // 值不做 URL 编码（后端按原始值校验），含分号/空白的键值只能跳过
        if (/[;\s]/.test(v)) { continue; }
        try {
          document.cookie = k + '=' + v + '; domain=' + dom +
            '; path=/; secure; samesite=none';
          ok.push(k);
        } catch (e) {}
      }
      window.__gmtSeededCookies = ok;
    } catch (e) {}
  }
  gmtSeedCookies();
  try { window.__gmtSeedCookies = gmtSeedCookies; } catch (e) {}
  // 严格对齐胡桃工具箱 JsResult<Cookie>(getCookieInfo) 的返回字段集合：
  // 只给 ltuid / ltuid_v2 / ltoken / ltoken_v2 / ltmid / ltmid_v2 /
  // login_ticket / cookie_token / cookie_token_v2。
  // 关键：绝不能把 stoken / stuid 透给页面。页面 miHoYoUserModel 一旦看到
  // stoken 就会改走「用 stoken 去 account 换 ltoken」的分支，换不到就一直停在
  // 「数据加载中」层（实测 #miHoYoUserModelLoading 常驻、#root 只有 modal 壳）。
  // account_id_v2 / account_mid_v2 / mid 是页面请求发出去时后端校验角色归属用的键
  // （TeyvatGuide 的规范字段集），缺了会让 index / dailyNote / gcg 返回 5003，
  // 而 act_calendar 这类不校验归属的接口照常 200。stoken / stuid 仍然不透给页面。
  var COOKIE_KEYS = ['ltuid', 'ltuid_v2', 'ltoken', 'ltoken_v2', 'ltmid',
                     'ltmid_v2', 'account_id_v2', 'account_mid_v2', 'mid',
                     'login_ticket', 'cookie_token', 'cookie_token_v2'];
  function cookieObj() {
    // 页面侧读的是 data.ltuid（键值对象），之前返回 [{name,value}] 数组时
    // data.ltuid 恒为 undefined，页面拿不到 uid 就直接按「未登录」走 10001。
    var d = {};
    for (var i = 0; i < COOKIE_KEYS.length; i++) {
      d[COOKIE_KEYS[i]] = CK[COOKIE_KEYS[i]] || '';
    }
    if (!d.ltuid) { d.ltuid = CK['ltuid_v2'] || CK['account_id'] || ''; }
    if (!d.account_id_v2) { d.account_id_v2 = d.ltuid_v2 || d.ltuid || ''; }
    if (!d.mid) { d.mid = CK['ltmid_v2'] || CK['ltmid'] || ''; }
    if (!d.account_mid_v2) { d.account_mid_v2 = d.mid || ''; }
    return d;
  }
  // ---- 请求头：字段集合与胡桃 GetHttpRequestHeaderAsync 保持一致 ----
  function gmtHeaders() {
    // 字段集取自 TeyvatGuide src/utils/network/getRequestHeader.ts：
    // 除 x-rpc-* 外还必须带 x-requested-with=com.mihoyo.hyperion 与
    // referer=https://webstatic.mihoyo.com，缺这两条部分接口直接 5003。
    return {
      'x-rpc-app_id': 'bll8iq97cem8',
      'x-rpc-client_type': '5',
      'x-rpc-device_id': CK['device_id'] || CK['deviceId'] ||
        'cb2b1b7b3f4b1f2b8b6d0a3d8f4e5c6d',
      'x-rpc-app_version': '__APPVER__',
      'x-rpc-sdk_version': '2.44.0',
      // TG 的 getDeviceInfo('device_fp') 首次初始化固定为 13 个 0，不能留空
      'x-rpc-device_fp': CK['device_fp'] || CK['_fp'] || '0000000000000',
      'x-requested-with': 'com.mihoyo.hyperion',
      'referer': 'https://webstatic.mihoyo.com'
    };
  }
  // ---- DS 签名：页面请求头里的 DS 由 App 桥给出，桩里必须自己算 ----
  function gmtMd5(str) {
    function add(x, y) {
      var l = (x & 0xFFFF) + (y & 0xFFFF);
      var m = (x >> 16) + (y >> 16) + (l >> 16);
      return (m << 16) | (l & 0xFFFF);
    }
    function rot(n, c) { return (n << c) | (n >>> (32 - c)); }
    function cmn(q, a, b, x, s, t) { return add(rot(add(add(a, q), add(x, t)), s), b); }
    function ff(a, b, c, d, x, s, t) { return cmn((b & c) | (~b & d), a, b, x, s, t); }
    function gg(a, b, c, d, x, s, t) { return cmn((b & d) | (c & ~d), a, b, x, s, t); }
    function hh(a, b, c, d, x, s, t) { return cmn(b ^ c ^ d, a, b, x, s, t); }
    function ii(a, b, c, d, x, s, t) { return cmn(c ^ (b | ~d), a, b, x, s, t); }
    function core(x, len) {
      x[len >> 5] = (x[len >> 5] || 0) | (0x80 << (len % 32));
      x[(((len + 64) >>> 9) << 4) + 14] = len;
      var i, oa, ob, oc, od;
      var a = 1732584193, b = -271733879, c = -1732584194, d = 271733878;
      for (i = 0; i < x.length; i += 16) {
        oa = a; ob = b; oc = c; od = d;
        a = ff(a, b, c, d, x[i], 7, -680876936); d = ff(d, a, b, c, x[i + 1], 12, -389564586);
        c = ff(c, d, a, b, x[i + 2], 17, 606105819); b = ff(b, c, d, a, x[i + 3], 22, -1044525330);
        a = ff(a, b, c, d, x[i + 4], 7, -176418897); d = ff(d, a, b, c, x[i + 5], 12, 1200080426);
        c = ff(c, d, a, b, x[i + 6], 17, -1473231341); b = ff(b, c, d, a, x[i + 7], 22, -45705983);
        a = ff(a, b, c, d, x[i + 8], 7, 1770035416); d = ff(d, a, b, c, x[i + 9], 12, -1958414417);
        c = ff(c, d, a, b, x[i + 10], 17, -42063); b = ff(b, c, d, a, x[i + 11], 22, -1990404162);
        a = ff(a, b, c, d, x[i + 12], 7, 1804603682); d = ff(d, a, b, c, x[i + 13], 12, -40341101);
        c = ff(c, d, a, b, x[i + 14], 17, -1502002290); b = ff(b, c, d, a, x[i + 15], 22, 1236535329);
        a = gg(a, b, c, d, x[i + 1], 5, -165796510); d = gg(d, a, b, c, x[i + 6], 9, -1069501632);
        c = gg(c, d, a, b, x[i + 11], 14, 643717713); b = gg(b, c, d, a, x[i], 20, -373897302);
        a = gg(a, b, c, d, x[i + 5], 5, -701558691); d = gg(d, a, b, c, x[i + 10], 9, 38016083);
        c = gg(c, d, a, b, x[i + 15], 14, -660478335); b = gg(b, c, d, a, x[i + 4], 20, -405537848);
        a = gg(a, b, c, d, x[i + 9], 5, 568446438); d = gg(d, a, b, c, x[i + 14], 9, -1019803690);
        c = gg(c, d, a, b, x[i + 3], 14, -187363961); b = gg(b, c, d, a, x[i + 8], 20, 1163531501);
        a = gg(a, b, c, d, x[i + 13], 5, -1444681467); d = gg(d, a, b, c, x[i + 2], 9, -51403784);
        c = gg(c, d, a, b, x[i + 7], 14, 1735328473); b = gg(b, c, d, a, x[i + 12], 20, -1926607734);
        a = hh(a, b, c, d, x[i + 5], 4, -378558); d = hh(d, a, b, c, x[i + 8], 11, -2022574463);
        c = hh(c, d, a, b, x[i + 11], 16, 1839030562); b = hh(b, c, d, a, x[i + 14], 23, -35309556);
        a = hh(a, b, c, d, x[i + 1], 4, -1530992060); d = hh(d, a, b, c, x[i + 4], 11, 1272893353);
        c = hh(c, d, a, b, x[i + 7], 16, -155497632); b = hh(b, c, d, a, x[i + 10], 23, -1094730640);
        a = hh(a, b, c, d, x[i + 13], 4, 681279174); d = hh(d, a, b, c, x[i], 11, -358537222);
        c = hh(c, d, a, b, x[i + 3], 16, -722521979); b = hh(b, c, d, a, x[i + 6], 23, 76029189);
        a = hh(a, b, c, d, x[i + 9], 4, -640364487); d = hh(d, a, b, c, x[i + 12], 11, -421815835);
        c = hh(c, d, a, b, x[i + 15], 16, 530742520); b = hh(b, c, d, a, x[i + 2], 23, -995338651);
        a = ii(a, b, c, d, x[i], 6, -198630844); d = ii(d, a, b, c, x[i + 7], 10, 1126891415);
        c = ii(c, d, a, b, x[i + 14], 15, -1416354905); b = ii(b, c, d, a, x[i + 5], 21, -57434055);
        a = ii(a, b, c, d, x[i + 12], 6, 1700485571); d = ii(d, a, b, c, x[i + 3], 10, -1894986606);
        c = ii(c, d, a, b, x[i + 10], 15, -1051523); b = ii(b, c, d, a, x[i + 1], 21, -2054922799);
        a = ii(a, b, c, d, x[i + 8], 6, 1873313359); d = ii(d, a, b, c, x[i + 15], 10, -30611744);
        c = ii(c, d, a, b, x[i + 6], 15, -1560198380); b = ii(b, c, d, a, x[i + 13], 21, 1309151649);
        a = ii(a, b, c, d, x[i + 4], 6, -145523070); d = ii(d, a, b, c, x[i + 11], 10, -1120210379);
        c = ii(c, d, a, b, x[i + 2], 15, 718787259); b = ii(b, c, d, a, x[i + 9], 21, -343485551);
        a = add(a, oa); b = add(b, ob); c = add(c, oc); d = add(d, od);
      }
      return [a, b, c, d];
    }
    var s = '';
    try { s = unescape(encodeURIComponent(String(str))); } catch (e) { s = String(str); }
    var x = [], i;
    for (i = 0; i < s.length; i++) {
      x[i >> 2] = (x[i >> 2] || 0) | (s.charCodeAt(i) << ((i % 4) * 8));
    }
    var w = core(x, s.length * 8), hex = '0123456789abcdef', out = '';
    for (i = 0; i < w.length * 32; i += 8) {
      var bt = (w[i >> 5] >>> (i % 32)) & 0xFF;
      out += hex.charAt((bt & 0xF0) >> 4) + hex.charAt(bt & 0x0F);
    }
    return out;
  }
  // 盐取值对齐胡桃工具箱 HoyolabOptions.Salts：
  //   Gen1(getDS) 用 SaltType.LK2 → CNLK2；Gen2(getDS2) 用 SaltType.X4。
  var SALT_LK2 = '8fb73233f73e200aa1f818b5705d4442';
  var SALT_X4 = 'xV8v4Qu54lUKrEYFZkJhB8cuOh9Asafs';
  function gmtQuery(o) {
    if (!o || typeof o !== 'object') { return typeof o === 'string' ? o : ''; }
    var ks = [], out = [], i, v;
    for (var k in o) { if (Object.prototype.hasOwnProperty.call(o, k)) { ks.push(k); } }
    ks.sort();
    for (i = 0; i < ks.length; i++) {
      v = o[ks[i]];
      if (v === undefined || v === null) { continue; }
      out.push(ks[i] + '=' + encodeURIComponent(v));
    }
    return out.join('&');
  }
  function gmtStamp() {
    // 对齐胡桃工具箱 DataSignOptions：r 取 [100000, 200000) 的数字串，且 100000 特判为 642367
    var n = 100000 + Math.floor(Math.random() * 100000);
    return { t: Math.floor(Date.now() / 1000), r: String(n === 100000 ? 642367 : n) };
  }
  function gmtDs1() {
    var s = gmtStamp();
    return s.t + ',' + s.r + ',' + gmtMd5('salt=' + SALT_LK2 + '&t=' + s.t + '&r=' + s.r);
  }
  function gmtDs2(p) {
    var s = gmtStamp();
    var q = gmtQuery(p && p.query ? p.query : '');
    var b = p && p.body ? (typeof p.body === 'string' ? p.body : JSON.stringify(p.body)) : '';
    return s.t + ',' + s.r + ',' + gmtMd5('salt=' + SALT_X4 + '&t=' + s.t + '&r=' + s.r + '&b=' + b + '&q=' + q);
  }
  // "f" 是固定 DS（页面在 $checkVersion 不通过时的兜底），这里保留同名常量
  var handlers = {
    getCookieInfo: function () { return { retcode: 0, message: 'OK', data: cookieObj() }; },
    getDs: function () { return { retcode: 0, message: 'OK', data: { DS: gmtDs1() } }; },
    getDS: function () { return { retcode: 0, message: 'OK', data: { DS: gmtDs1() } }; },
    getDS2: function (p) { return { retcode: 0, message: 'OK', data: { DS: gmtDs2(p) } }; },
    checkVersion: function () { return { retcode: 0, message: 'OK', data: true }; },
    getCookieToken: function () { return { retcode: 0, message: 'OK', data: CT }; },
    getCookieTokenByCookie: function () { return { retcode: 0, message: 'OK', data: CT }; },
    // 对齐胡桃工具箱 MiHoYoJSBridge.GetHttpRequestHeaderAsync 的字段集合：
    // 只给 app_id / client_type / device_id / app_version / sdk_version / device_fp，
    // 不带 X-Requested-With、Origin、Referer、x-rpc-channel、x-rpc-sys_version（多带会导致 5003）。
    getHttpRequestHeader: function () { return { retcode: 0, message: 'OK', data: gmtHeaders() }; },
    getHTTPRequestHeaders: function () { return { retcode: 0, message: 'OK', data: gmtHeaders() }; },
    getCurrentLocale: function () { return { retcode: 0, message: 'OK', data: 'zh-cn' }; },
    // JsResult<T> 的 T 是有类型的：胡桃侧 statusBarHeight 是 int、isFloatingWindow 是 bool，
    // 序列化后分别是 0 / false。之前给字符串 '0' / 'false'，页面里 'false' 是 truthy，
    // 会被当成「浮窗模式」而走异常分支（实测页面停在「数据加载中」不渲染业务 UI）。
    getStatusBarHeight: function () { return { retcode: 0, message: 'OK', data: 0 }; },
    isFloatingWindow: function () { return { retcode: 0, message: 'OK', data: false }; },
    getUserInfo: function () {
      return {
        retcode: 0,
        message: 'OK',
        data: {
          uid: CK['ltuid_v2'] || CK['ltuid'] || CK['account_id'] || '',
          nickname: '',
          level: 0,
          region: 'cn_gf01',
          isLogin: !!(CK['ltuid_v2'] || CK['ltuid'] || CK['cookie_token'])
        }
      };
    },
    getActionTicket: function () { return { retcode: 0, message: 'OK', data: '' }; },
    configure_share: function () { return { retcode: 0, message: 'OK' }; },
    share: function () { return { retcode: 0, message: 'OK' }; },
    eventTrack: function () { return { retcode: 0, message: 'OK' }; },
    showLoading: function () { return { retcode: 0, message: 'OK' }; },
    hideLoading: function () { return { retcode: 0, message: 'OK' }; },
    closePage: function () { return { retcode: 0, message: 'OK' }; },
    pushPage: function (p) { return goDeep(p); },
    openPage: function (p) { return goDeep(p); }
  };
  // 页面点条目发的是 mihoyobbs://webview?link=<urlencode 目标地址>，解出真实地址在当前视图打开。
  function goDeep(p) {
    var raw = (p && (p.page || p.url || p.link || '')) || '';
    var u = raw;
    var i = raw.indexOf('link=');
    if (i >= 0) {
      try { u = decodeURIComponent(raw.slice(i + 5).split('&')[0]); } catch (e) { u = raw; }
    }
    if (/^https?:/i.test(u)) {
      try { window.location.href = u; } catch (e) {}
    } else {
      try { window.__gmtDeepLink = raw; } catch (e) {}
    }
    return { retcode: 0, message: 'OK' };
  }
  function dispatch(msg) {
    if (typeof msg === 'string') {
      try { msg = JSON.parse(msg); } catch (e) { msg = { method: msg }; }
    }
    msg = msg || {};
    var method = msg.method || msg.api || '';
    var cb = msg.callback || msg.callbackName || '';
    try { (window.__gmtCalls = window.__gmtCalls || []).push(method); } catch (e) {}
    try { (window.__gmtMsgs = window.__gmtMsgs || []).push(
        (typeof msg === 'object' ? JSON.stringify(msg) : String(msg)).slice(0, 400)); } catch (e) {}
    var fn = handlers[method];
    var res = fn ? fn(msg.param || msg.payload || msg.data || {})
                 : { retcode: -1, message: 'unsupported method: ' + method };
    if (cb) {
      try {
        try {
          (window.__gmtCbLog = window.__gmtCbLog || []).push(
            cb + ':' + (typeof window.mhyWebBridge) + ':' + JSON.stringify(res).slice(0, 120));
        } catch (e) {}
        if (typeof window.mhyWebBridge === 'function') {
          window.mhyWebBridge(cb, res);
        }
      } catch (e) {}
      try {
        var f = window[cb];
        if (typeof f === 'function') { f(res); }
      } catch (e) {}
    }
    return res;
  }
  window.MiHoYoJSInterface = {
    postMessage: function (arg) { return dispatch(arg); },
    callHandler: function (name, param) { return dispatch({ method: name, param: param }); },
    closePage: function () { return dispatch({ method: 'closePage' }); }
  };
  try {
    window.chrome = window.chrome || {};
    if (!window.chrome.webview) {
      window.chrome.webview = { postMessage: function (arg) { dispatch(arg); } };
    }
  } catch (e) {}
})();
""".replace("__CK__", json.dumps(cookie_map, ensure_ascii=False)).replace(
        "__CT__", json.dumps(token, ensure_ascii=False)).replace(
        "__APPVER__", APP_VERSION)


def ensure_page_scripts(profile, cookies=None):
    """把三件套挂到 profile 上（DocumentCreation 注入，所有页面生效）。"""
    from PySide6.QtWebEngineCore import QWebEngineScript

    try:
        collection = profile.scripts()
    except Exception as exc:  # noqa: BLE001
        return f"注入脚本挂载失败：{exc}"

    names = (_SCRIPT_PREFIX, _SCRIPT_PREFIX + "-touch", _SCRIPT_PREFIX + "-scrollbar")
    try:
        for item in list(collection.toList()):
            if item.name() in names:
                collection.remove(item)
    except Exception:  # noqa: BLE001
        pass

    payload = ((_SCRIPT_PREFIX, _js_bridge(cookies)),
               (_SCRIPT_PREFIX + "-touch", _JS_MOUSE_TO_TOUCH),
               (_SCRIPT_PREFIX + "-scrollbar", _JS_HIDE_SCROLLBAR))
    for name, source in payload:
        script = QWebEngineScript()
        script.setName(name)
        script.setSourceCode(source)
        script.setInjectionPoint(QWebEngineScript.DocumentCreation)
        script.setWorldId(QWebEngineScript.MainWorld)
        # 桥脚本要进子帧：工具列表页与战绩页都是嵌在 iframe 里跑的，只注主帧
        # 时 iframe 内既拿不到 JS 桥、也写不进 Cookie，页面照样判未登录。
        script.setRunsOnSubFrames(name == _SCRIPT_PREFIX)
        collection.insert(script)
    return ""


def web_cookies(account_cookies) -> dict:
    """把账号 Cookie 整理成网页可用形态：剔除内部键，补齐 v1 常用别名。

    账号存储里主要存 v2 体系（ltoken_v2 / ltuid_v2 / ltmid_v2），
    网页侧部分页面仍读 ltuid / mid / account_id，这里补齐别名提高命中率。
    """
    ck = dict(parse_cookie_str(account_cookies) if isinstance(account_cookies, str)
              else (account_cookies or {}))
    out = {k: v for k, v in ck.items()
           if not str(k).startswith("_") and not str(k).startswith("challenge_")}
    # cookie_token / ltoken 这两条是网页版判「是否登录」的核心键：账号存储里
    # 只有 *_v2 版本，页面侧 JS 与小工具读的却是 v1 名字，缺了就会被判未登录
    # （战绩页表现为「登录后可查看战绩信息 1001」）。值完全相同，直接补别名。
    # account_id_v2 / account_mid_v2 是 TeyvatGuide 归一化后的规范 Cookie 键
    # （见 src/utils/bbs/TGBbs.ts 的 cookie 字段集），米游社战绩接口在缺这两个键
    # 时会拿不到角色归属，表现为 act_calendar 正常但 index / dailyNote / gcg
    # 一律 5003。取值与 ltuid_v2 / ltmid_v2 完全一致，直接互为别名。
    for src, dst in (("ltuid_v2", "ltuid"), ("stuid", "ltuid"),
                     ("ltuid_v2", "account_id_v2"), ("stuid", "account_id_v2"),
                     ("ltmid_v2", "mid"), ("ltmid_v2", "ltmid"),
                     ("ltmid_v2", "account_mid_v2"), ("mid", "account_mid_v2"),
                     ("account_id_v2", "account_id"), ("ltuid_v2", "account_id"),
                     ("cookie_token_v2", "cookie_token"),
                     ("ltoken_v2", "ltoken"),
                     ("stoken_v2", "stoken")):
        if not out.get(dst) and ck.get(src):
            out[dst] = ck[src]
    return out


# ---------------------------------------------------------------- 入口页 HTML

_ICON_COLORS = (
    ("#5B8DEF", "#7FA8F5"), ("#F0A64A", "#F6C483"), ("#59BD8E", "#8AD4B0"),
    ("#B084E8", "#C9ABF0"), ("#E8778C", "#F0A3B0"), ("#4FB3C6", "#86CFDC"),
)


def _agg_html() -> str:
    """生成「旅行工具」入口页 HTML（只有图标宫格，不含业务内容）。"""
    groups = []
    seen = []
    for item in TOOLS:
        if item[0] not in seen:
            seen.append(item[0])
    for grp in seen:
        cards = []
        idx = 0
        for g, name, url, desc in TOOLS:
            if g != grp:
                continue
            c1, c2 = _ICON_COLORS[idx % len(_ICON_COLORS)]
            idx += 1
            cls = "card" if url else "card off"
            attrs = f'data-url="{html.escape(url, quote=True)}"' if url else ""
            title = html.escape(name)
            tip = html.escape(desc)
            head = html.escape(name[:1])
            cards.append(
                f'<div class="{cls}" {attrs} title="{tip}">'
                f'<div class="ico" style="background:linear-gradient(140deg,{c1},{c2})">'
                f'{head}</div><div class="nm">{title}</div></div>'
            )
        groups.append(
            f'<div class="gtitle">{html.escape(grp)}</div>'
            f'<div class="grid">{"".join(cards)}</div>'
        )
    quick = "".join(
        f'<a class="qk" href="{html.escape(u, quote=True)}">{html.escape(n)}</a>'
        for n, u in QUICK
    )
    return """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>旅行工具</title>
<style>
*{box-sizing:border-box;-webkit-user-select:none;}
body{margin:0;background:#F5F6FA;color:#1F2430;
 font-family:"Microsoft YaHei UI","Microsoft YaHei",system-ui,sans-serif;}
.head{padding:18px 22px 12px;}
.head h1{margin:0;font-size:20px;font-weight:600;letter-spacing:.5px;}
.head p{margin:6px 0 0;font-size:12px;color:#7A8194;}
.qkrow{margin-top:10px;}
.qk{display:inline-block;margin-right:8px;padding:5px 12px;border-radius:14px;
 background:#fff;border:1px solid #E3E7F0;color:#3A62B8;text-decoration:none;
 font-size:12px;}
.qk:hover{background:#EDF2FE;border-color:#C7D6F5;}
.panel{margin:4px 22px 22px;background:#fff;border-radius:14px;
 padding:6px 18px 18px;box-shadow:0 2px 10px rgba(35,50,90,.06);}
.gtitle{margin:14px 0 10px;font-size:13px;font-weight:600;color:#5C6479;}
.grid{display:grid;gap:6px 4px;grid-template-columns:repeat(auto-fill,minmax(92px,1fr));}
.card{display:flex;flex-direction:column;align-items:center;gap:8px;
 padding:12px 6px 10px;border-radius:10px;cursor:pointer;transition:background .12s;}
.card:hover{background:#F3F6FD;}
.card.off{opacity:.42;}
.card.off:hover{background:transparent;}
.ico{width:44px;height:44px;border-radius:13px;color:#fff;font-size:18px;
 font-weight:600;display:flex;align-items:center;justify-content:center;
 box-shadow:0 2px 6px rgba(40,60,110,.14);}
.nm{font-size:12px;line-height:1.2;text-align:center;color:#2B3140;}
#toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%) translateY(20px);
 background:rgba(32,38,54,.92);color:#fff;padding:9px 16px;border-radius:8px;
 font-size:12.5px;opacity:0;pointer-events:none;transition:all .18s;max-width:78%;}
#toast.on{opacity:1;transform:translateX(-50%) translateY(0);}
</style></head><body>
<div class="head">
  <h1>旅行工具</h1>
  <p>点任意工具在当前窗口内打开官方页面，左上角「返回」回到这里。</p>
  <div class="qkrow">__QUICK__</div>
</div>
<div class="panel">__GROUPS__</div>
<div id="toast"></div>
<script>
var t = document.getElementById('toast'), tm = null;
function toast(msg){
  t.textContent = msg; t.classList.add('on');
  clearTimeout(tm); tm = setTimeout(function(){ t.classList.remove('on'); }, 1800);
}
document.addEventListener('click', function(e){
  var c = e.target.closest ? e.target.closest('.card') : null;
  if(!c) return;
  var u = c.getAttribute('data-url');
  if(u){ window.location.href = u; return; }
  var n = (c.querySelector('.nm')||{}).textContent || '该工具';
  toast('「' + n + '」只在米游社 App 内提供，网页端没有对应页面');
});
</script></body></html>""".replace("__GROUPS__", "".join(groups)).replace("__QUICK__", quick)


def home_url() -> str:
    """把入口页写入磁盘并返回 file:// 地址（保证历史回退可用）。"""
    path = os.path.join(_profile_root(), "tools.html")
    data = _agg_html()
    try:
        old = ""
        if os.path.exists(path):
            old = open(path, "r", encoding="utf-8").read()
        if old != data:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(data)
    except Exception:  # noqa: BLE001 - 写失败仍返回路径，由视图兜底
        pass
    try:
        from PySide6.QtCore import QUrl
        return QUrl.fromLocalFile(path).toString()
    except Exception:  # noqa: BLE001
        return "file:///" + path.replace("\\", "/")


# ---------------------------------------------------------------- 窗口

def fit_window_size(size, parent=None):
    """把期望窗口尺寸收敛到屏幕可用区域内。

    原先旅行工具窗口写死 430×860，而 1080p/864 高的小屏可用高度只有 824，
    窗口比屏幕还高：观感「放大化」，底部内容与按钮被屏幕边缘（任务栏）挡掉。
    这里按父窗口所在屏幕的可用区域做上限收敛，保证标题栏与窗口底部都完整可见。
    """
    try:
        want_w, want_h = int(size[0]), int(size[1])
    except Exception:  # noqa: BLE001
        want_w, want_h = 1120, 820
    avail = None
    try:
        from PySide6.QtGui import QGuiApplication
        scr = None
        try:
            if parent is not None:
                scr = parent.screen()
        except Exception:  # noqa: BLE001
            scr = None
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        avail = scr.availableGeometry()
    except Exception:  # noqa: BLE001
        avail = None
    if avail is not None:
        # 留 12% 余量：给标题栏、任务栏与窗口边框留出不被遮挡的空间
        cap_w = max(340, int(avail.width() * 0.92))
        cap_h = max(460, int(avail.height() * 0.88))
        want_w = min(want_w, cap_w)
        want_h = min(want_h, cap_h)
    return max(340, want_w), max(460, want_h)


def open_web_page(url, cookies=None, title=DEFAULT_TITLE, parent=None,
                  size=(1120, 820), home=None):
    """用当前账号 Cookie 打开内嵌页面窗口（非模态），跳转都在窗口内完成。

    ``home`` 为「工具列表」按钮的落点，不传则不起作用。
    返回 dict：ok / reason / dialog / injected。
    """
    ok, reason = webengine_ready()
    if not ok:
        return {"ok": False, "reason": reason, "dialog": None, "injected": 0}

    import webview_checkin as _wv
    from PySide6.QtCore import Qt, QTimer, QUrl
    from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
    from PySide6.QtWebEngineCore import QWebEnginePage
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import (
        QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
    )

    dlg = QDialog(parent)
    dlg.setWindowTitle(title or DEFAULT_TITLE)
    dlg.setObjectName("TravelWebDlg")
    _w, _h = fit_window_size(size, parent)
    try:
        dlg.resize(_w, _h)
    except Exception:  # noqa: BLE001
        dlg.resize(1120, 820)
    try:
        dlg.setMinimumSize(min(380, _w), min(520, _h))
    except Exception:  # noqa: BLE001
        pass

    # 顶部不设标题栏：系统原生标题栏去掉后也不再自绘标题条，
    # 窗口顶边就是那一条工具栏（图标靠左、关闭贴最右），
    # 工具栏空白处兼作拖动条，双击可在最大化与还原之间切换。
    dlg.setWindowFlag(Qt.FramelessWindowHint, True)
    dlg.setAttribute(Qt.WA_StyledBackground, True)
    root = QVBoxLayout(dlg)
    root.setContentsMargins(0, 0, 0, 0)
    root.setSpacing(0)

    # 工具栏容器用 QWidget + WA_StyledBackground：QSS 背景才会真正绘制，
    # 与窗口同色同排（左导航 / 右关闭），不会出现「顶部一条白块不跟主题切」。
    class _DragBar(QWidget):
        """工具栏：既放导航图标，也兼作无边框窗口的拖动条。"""

        def mousePressEvent(self, ev):  # noqa: N802
            if ev.button() == Qt.LeftButton:
                try:
                    wh = self.window().windowHandle()
                    if wh is not None:
                        wh.startSystemMove()
                        ev.accept()
                        return
                except Exception:  # noqa: BLE001
                    pass
            super().mousePressEvent(ev)

        def mouseDoubleClickEvent(self, ev):  # noqa: N802
            if ev.button() != Qt.LeftButton:
                super().mouseDoubleClickEvent(ev)
                return
            try:
                w = self.window()
                # 不用 showMaximized：无边框窗口在 Windows 上会连任务栏一起盖住，
                # 直接铺到屏幕可用区域，还原时恢复原位置尺寸。
                av = w.screen().availableGeometry()
                if getattr(w, "_travel_maxed", False):
                    geo = getattr(w, "_travel_normal_geo", None)
                    if geo is not None:
                        w.setGeometry(geo)
                    w._travel_maxed = False
                else:
                    w._travel_normal_geo = w.geometry()
                    w.setGeometry(av)
                    w._travel_maxed = True
                ev.accept()
            except Exception:  # noqa: BLE001
                super().mouseDoubleClickEvent(ev)

    bar_host = _DragBar()
    bar_host.setObjectName("TravelWebBar")
    bar_host.setAttribute(Qt.WA_StyledBackground, True)
    # 工具栏固定高度：否则 QWebEngineView 会抢走垂直空间，把这行压到 15px，
    # 26px 高的按钮被上下裁掉（表现为「按钮被挡住」）。
    try:
        bar_host.setFixedHeight(38)
    except Exception:  # noqa: BLE001
        pass
    bar = QHBoxLayout(bar_host)
    bar.setContentsMargins(6, 4, 6, 4)
    bar.setSpacing(2)

    status = QLabel("正在加载…")
    status.setObjectName("TravelWebStatus")
    # 窄窗口（430 宽的手机比例）下工具栏 6 个按钮 + 状态文字会挤爆一行，
    # 末尾的「用浏览器打开」「关闭」会被压到窗口外/被裁掉。状态文字改为可牺牲：
    # 让它吸收压缩量，按钮始终完整可见。
    try:
        from PySide6.QtWidgets import QSizePolicy
        status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        status.setMinimumWidth(0)
    except Exception:  # noqa: BLE001
        pass

    view = QWebEngineView(dlg)
    profile = shared_profile()

    # 脚本必须在 page 创建之前挂到 profile 上，否则新建页拿不到 DocumentCreation
    # 脚本（实测先建 page 再挂脚本时，页面里连 __gmtBridgeReady 都没有）。
    _web_ck = web_cookies(cookies)
    # 设备指纹一并喂给页面：JS 桥的 x-rpc-device_fp 取 CK['device_fp']，
    # 账号 Cookie 里没有这一项（指纹存在本机 .device_fp.json 全局档），
    # 不补的话页面请求带的是 TG 那套 13 个 0 的占位值，部分接口会 5003。
    try:
        from mihoyo_device import device_fp as _device_fp
        _fp_val = str(_device_fp() or "")
    except Exception:  # noqa: BLE001 - 指纹拿不到就用占位值，不影响打开页面
        _fp_val = ""
    if _fp_val and not _web_ck.get("device_fp"):
        _web_ck["device_fp"] = _fp_val
    _inject_err = ""
    injected = 0
    try:
        injected = int(_wv.inject_cookies(profile.cookieStore(), _web_ck) or 0)
    except Exception as exc:  # noqa: BLE001 - 注入失败也允许手动登录
        _inject_err = str(exc)

    # 三件套：JS 桥（喂 Cookie + DS 签名）+ 鼠标转触摸 + 隐藏滚动条
    _script_err = ""
    try:
        _script_err = ensure_page_scripts(profile, _web_ck) or ""
    except Exception as exc:  # noqa: BLE001
        _script_err = f"页面注入脚本挂载失败：{exc}"

    allowed = ("http", "https", "file", "about", "data", "blob", "chrome-error")

    class _TravelPage(QWebEnginePage):
        """窗口内跳转：新窗口请求并入当前视图，App 专用 scheme 直接拦下。"""

        console_log: list = []

        def javaScriptConsoleMessage(self, level, message, line, source):  # noqa: N802
            try:
                _TravelPage.console_log.append(f"[{level}] {message} @{source}:{line}")
                del _TravelPage.console_log[:-80]
            except Exception:  # noqa: BLE001
                pass

        def createWindow(self, _wtype):  # noqa: N802 - Qt 命名
            return view

        def acceptNavigationRequest(self, qurl, nav_type, is_main):  # noqa: N802
            try:
                scheme = qurl.scheme().lower()
            except Exception:  # noqa: BLE001
                scheme = ""
            if scheme and scheme not in allowed:
                status.setText(f"该链接需在米游社 App 内打开：{qurl.toString()[:80]}")
                return False
            return True

    page = _TravelPage(profile, view)
    view.setPage(page)

    from PySide6.QtCore import QSize
    from PySide6.QtGui import QIcon

    class _IconBtn(QPushButton):
        """工具栏图标按钮：无文字、无边框，图标颜色随主题与 hover 状态变化。"""

        def __init__(self, name, slot, tip="", size=18, draw_close=False):
            super().__init__("")
            self._name = name
            self._size = size
            self._draw_close = draw_close
            self.setObjectName("TravelToolBtn")
            self.setFixedSize(30, 30)
            self.setIconSize(QSize(size, size))
            self.setFlat(True)
            self.setFocusPolicy(Qt.NoFocus)
            self.setCursor(Qt.PointingHandCursor)
            if tip:
                self.setToolTip(tip)
            self.clicked.connect(slot)
            self._hover = False
            self.refresh()

        def _paint_icon(self, hover):
            c = _travel_colors()
            col = c["ico_h"] if hover else c["ico"]
            if self._draw_close:
                ic = _close_icon(col, self._size)
            else:
                ic = _tinted_icon(self._name, col, self._size)
            if ic is not None:
                self.setIcon(QIcon(ic))
            else:
                # 图标文件缺失时退回文字符号，功能不受影响
                self.setText({"back": "←", "fwd": "→", "list": "☰",
                              "refresh": "⟳", "browser": "↗"}.get(self._name, "✕"))

        def refresh(self, hover=None):
            if hover is not None:
                self._hover = bool(hover)
            self._paint_icon(self._hover)

        def enterEvent(self, ev):  # noqa: N802
            self.refresh(True)
            super().enterEvent(ev)

        def leaveEvent(self, ev):  # noqa: N802
            self.refresh(False)
            super().leaveEvent(ev)

    def _go_back():
        """返回上一页；回退无效（加载失败页 / 单页应用）时退到工具列表。"""
        before = view.url().toString()
        try:
            hist = view.history()
            can = bool(hist and hist.canGoBack())
        except Exception:  # noqa: BLE001
            can = False
        if can:
            view.back()

            def _verify():
                try:
                    if view.url().toString() == before and home:
                        view.load(QUrl(home))
                except Exception:  # noqa: BLE001
                    pass

            QTimer.singleShot(900, _verify)
            return
        if home:
            view.load(QUrl(home))

    def _go_home():
        if home:
            view.load(QUrl(home))

    def _go_fwd():
        try:
            hist = view.history()
            if hist and hist.canGoForward():
                view.forward()
        except Exception:  # noqa: BLE001
            pass

    # 与胡桃工具箱同款排布：左侧一组导航图标，右侧关闭，全部按钮与关闭同排。
    btn_back = _IconBtn("back", _go_back, "返回上一页 / 工具列表（Alt+←）")
    btn_fwd = _IconBtn("fwd", _go_fwd, "前进（Alt+→）")
    btn_reload = _IconBtn("refresh", lambda: view.reload(), "重新加载（F5）")
    btn_home = _IconBtn("list", _go_home, "回到旅行工具列表（Alt+Home）")
    btn_ext = _IconBtn("browser",
                       lambda: QDesktopServices.openUrl(
                           QUrl(view.url().toString() or url)),
                       "用系统默认浏览器打开当前页")
    btn_close = _IconBtn("close", lambda: dlg.close(), "关闭窗口（Esc）",
                         draw_close=True)

    _bar_btns = (btn_back, btn_fwd, btn_reload, btn_home, btn_ext, btn_close)
    for _b in _bar_btns[:-1]:
        bar.addWidget(_b)
    bar.addStretch(1)
    bar.addWidget(btn_close)

    status_host = QWidget()
    status_host.setObjectName("TravelWebStatusHost")
    status_host.setAttribute(Qt.WA_StyledBackground, True)
    _slay = QHBoxLayout(status_host)
    _slay.setContentsMargins(12, 0, 12, 3)
    _slay.setSpacing(0)
    status.setWordWrap(False)
    _slay.addWidget(status, 1)
    # 无边框窗口没有系统边框，右下角留一个抓握点用于手动调整大小。
    try:
        from PySide6.QtWidgets import QSizeGrip  # noqa: PLC0415

        _grip = QSizeGrip(status_host)
        _grip.setFixedSize(14, 14)
        _slay.addWidget(_grip, 0, Qt.AlignRight | Qt.AlignBottom)
    except Exception:  # noqa: BLE001
        pass
    try:
        status_host.setFixedHeight(19)
    except Exception:  # noqa: BLE001
        pass

    # 顶部只有工具栏一行，状态文字挪到窗口底部，避免顶边再堆第二行。
    root.addWidget(bar_host)
    root.addWidget(view, 1)
    root.addWidget(status_host)

    def _apply_theme(*_args):
        """工具栏 / 状态栏跟随主题：底色、分隔线、图标颜色一次性刷新。"""
        try:
            c = _travel_colors()
            # 窗口自身也要铺底色：无边框窗口不铺底时边缘会透出父窗口的白。
            dlg.setStyleSheet(
                "#TravelWebDlg { background: %s; }"
                "#TravelWebBar { background: %s; border-bottom: 1px solid %s; }"
                "#TravelWebStatusHost { background: %s;"
                " border-top: 1px solid %s; }"
                "#TravelWebStatus { background: transparent; color: %s;"
                " font-size: 12px; }"
                "QPushButton#TravelToolBtn { background: transparent;"
                " border: none; border-radius: 4px; padding: 0px; }"
                "QPushButton#TravelToolBtn:hover { background: %s; }"
                "QPushButton#TravelToolBtn:pressed { background: %s; }"
                % (c["bar"], c["bar"], c["line"], c["bar"], c["line"],
                   c["text"], c["hover"], c["press"]))
            # 首次调用发生在 show 之前，纯 QWidget 的 QSS 背景会因 polish
            # 时机问题不落笔（表现为工具栏透出父级白底），这里强制重刷一次。
            for _w in (bar_host, status_host):
                try:
                    _st = _w.style()
                    _st.unpolish(_w)
                    _st.polish(_w)
                    _w.update()
                except Exception:  # noqa: BLE001
                    pass
            for _b in _bar_btns:
                _b.refresh()
        except Exception:  # noqa: BLE001
            pass

    # show 之后再刷一次：show 之前对纯 QWidget 设 QSS 背景不落笔，
    # 表现为工具栏透出白底；延后一轮事件循环重设即可正常上色。
    QTimer.singleShot(0, _apply_theme)

    def _bind_theme_signal():
        """主程序切主题时同步重刷（主题单例可能尚未创建，取不到就跳过）。"""
        try:
            import main as _m  # noqa: PLC0415
            tm = _m.ThemeManager.instance()
        except Exception:  # noqa: BLE001
            return
        try:
            tm.theme_changed.connect(_apply_theme)
        except Exception:  # noqa: BLE001
            return

        def _unbind(*_a):
            try:
                tm.theme_changed.disconnect(_apply_theme)
            except Exception:  # noqa: BLE001
                pass

        try:
            dlg.destroyed.connect(_unbind)
        except Exception:  # noqa: BLE001
            pass

    _bind_theme_signal()

    if _inject_err:
        status.setText(f"Cookie 注入失败（可在窗口内手动登录）：{_inject_err}")
    if _script_err:
        status.setText(_script_err)

    def _on_loaded(ok_flag):
        try:
            u = view.url().toString()
            if u.startswith("file:"):
                status.setText("旅行工具 · 选择要打开的工具")
            elif u.endswith("/") or not u:
                status.setText("已加载")
            else:
                status.setText(("已加载 " if ok_flag else
                                "加载不完整，可按「← 返回」重来 ") + u[:96])
        except Exception:  # noqa: BLE001
            pass

    def _on_title(t):
        # 顶部没有标题条了，网页标题只用于任务栏 / 窗口切换器，
        # 且「旅行工具 - 旅行工具」这种重复拼法要去掉。
        try:
            _base = title or DEFAULT_TITLE
            _t = str(t or "").strip()
            if not _t or _t == _base or (not _base):
                dlg.setWindowTitle(_base or _t)
            elif _base in _t:
                dlg.setWindowTitle(_t)
            else:
                dlg.setWindowTitle(f"{_base} - {_t}")
        except Exception:  # noqa: BLE001
            pass

    view.loadFinished.connect(_on_loaded)
    view.titleChanged.connect(_on_title)

    for key, slot in (("Alt+Left", _go_back), ("Alt+Right", _go_fwd),
                      ("F5", lambda: view.reload()), ("Esc", lambda: dlg.close())):
        try:
            sc = QShortcut(QKeySequence(key), dlg)
            sc.activated.connect(slot)
        except Exception:  # noqa: BLE001
            pass
    if home:
        try:
            sc = QShortcut(QKeySequence("Alt+Home"), dlg)
            sc.activated.connect(_go_home)
        except Exception:  # noqa: BLE001
            pass

    view.load(QUrl(url))

    dlg.setAttribute(Qt.WA_DeleteOnClose, True)
    dlg._travel_profile = profile
    dlg._travel_view = view
    dlg._travel_is_webpage = True
    dlg.show()

    def _stack_index():
        """同一父窗口下已打开的旅行工具窗口数量（用于级联错开，避免完全重叠）。"""
        try:
            if parent is None:
                return 0
            return len([w for w in parent.findChildren(QDialog)
                        if w is not dlg and getattr(w, "_travel_is_webpage", False)
                        and w.isVisible()])
        except Exception:  # noqa: BLE001
            return 0

    def _center_on_screen():
        """把窗口（含标题栏）摆进屏幕可用区域中央。

        窗口接近屏幕高度时，Qt 默认位置会让 y=0，标题栏被屏幕顶边切掉，
        看起来像「窗口被放大到贴满屏幕、顶部按钮点不到」。
        同父窗口已开多个时，依次右下错开 26px，便于分辨是多个窗口而非一个大窗口。
        """
        try:
            from PySide6.QtGui import QGuiApplication
            scr = None
            try:
                scr = dlg.screen()
            except Exception:  # noqa: BLE001
                scr = None
            if scr is None:
                scr = QGuiApplication.primaryScreen()
            avail = scr.availableGeometry()
            fg = dlg.frameGeometry()
            off = 26 * min(_stack_index(), 6)
            x = avail.left() + max(0, (avail.width() - fg.width()) // 2) + off
            y = avail.top() + max(0, (avail.height() - fg.height()) // 2) + off
            x = min(x, avail.right() - fg.width() + 1)
            y = min(y, avail.bottom() - fg.height() + 1)
            dlg.move(max(avail.left(), x), max(avail.top(), y))
        except Exception:  # noqa: BLE001
            pass

    QTimer.singleShot(0, _center_on_screen)
    dlg.raise_()
    dlg.activateWindow()
    return {"ok": True, "reason": "", "dialog": dlg, "injected": injected}


def open_center(cookies=None, parent=None, size=(430, 860)):
    """打开米游社官方「旅行工具」页（与胡桃工具箱同一地址、同一套注入）。"""
    return open_web_page(TOOLBOX_URL, cookies, title=DEFAULT_TITLE, parent=parent,
                         size=size, home=home_url())


def open_tool(name, cookies=None, parent=None):
    """按工具名称直接打开对应官方页面（没有网页版的工具给提示）。"""
    item = tool_by_name(name)
    if not item:
        return {"ok": False, "reason": f"未找到工具：{name}", "dialog": None,
                "injected": 0}
    if not item[2]:
        return {"ok": False, "reason": f"「{name}」只在米游社 App 内提供",
                "dialog": None, "injected": 0}
    return open_web_page(item[2], cookies, title=item[1], parent=parent,
                         home=home_url())
