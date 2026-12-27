# -*- coding: utf-8 -*-
"""urllib 薄封装：只做「发一个 JSON、拿回一个 JSON」。

项目其它模块（mihoyo_checkin / gmt_backend）都用 urllib.request 而非 requests，
这里保持一致，不新增第三方依赖。特性：
  * 超时 8 秒（渠道限流时卡死会拖住发送线程）；
  * 默认走系统代理（urllib 自带 getproxies），企业内网代理可用；
  * 任何异常都折成 (code, text) 返回，不向外抛，交给渠道组织人话。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 8
UA = "AutoPilotKit/Notify (+python-urllib)"


def _norm(resp_bytes):
    try:
        return resp_bytes.decode("utf-8", "replace")
    except Exception:  # pragma: no cover
        return ""


def request(url, method="POST", payload=None, headers=None, timeout=TIMEOUT,
            form=False):
    """发一次请求。

    form=True 时按 application/x-www-form-urlencoded 提交（Qmsg 这类
    只认查询参数/表单参数的接口不解析 JSON body，用默认的 JSON 会被
    判成「消息不能为空」）。

    返回 (status, text, json_or_none)：
      status   HTTP 状态码；网络层失败返回 0
      text     响应正文（最多 800 字，够看清错误原因）
      json     能解析成 dict 时给 dict，否则 None
    """
    data = None
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update({k: v for k, v in headers.items() if v})
    if payload is not None:
        if form:
            data = urllib.parse.urlencode(
                {k: v for k, v in payload.items() if v is not None},
                encoding="utf-8").encode("utf-8")
            hdrs["Content-Type"] = "application/x-www-form-urlencoded; charset=utf-8"
        else:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=hdrs,
                                 method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = _norm(resp.read())
            status = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as e:
        body = _norm(e.read() or b"")
        status = int(getattr(e, "code", 0) or 0)
    except Exception as e:  # 连接失败 / 超时 / 证书
        return 0, "{}: {}".format(type(e).__name__, e), None
    obj = None
    try:
        obj = json.loads(body)
    except Exception:
        obj = None
    return status, body[:800], obj if isinstance(obj, dict) else obj


def quote(s):
    return urllib.parse.quote(str(s or ""), safe="")
