# -*- coding: utf-8 -*-
"""通知分发器：队列 + 单发送线程 + 去重 + 限流 + 重试。

为什么单线程：并发发多路渠道既无收益，又容易撞各自的服务端限流；
串行一条条发，配合每渠道独立节流，稳定性最好，也不会在事件回调里卡住 UI。

流程：
  emit() → NotifyMessage → 入队
    线程 → 取消息
         → 静音判定（urgent 放行）
         → 去重判定（同 profile×event×account，窗口内丢弃；urgent 放行）
         → 取 Profile → 逐渠道
              → 渠道限流等待（min_interval / 每分钟配额）
              → channel.send()，失败按 1s/4s/12s 重试，4xx 不重试
         → 写发送日志
"""

from __future__ import annotations

import copy
import hashlib
import queue
import re
import threading
import time

from . import base as _base
from . import store as _store
from . import events as _events
from .message import NotifyMessage

RETRY_DELAYS = (1, 4, 12)
MAX_QUEUE = 200
# 写发送日志前先把磁盘上更新的配置段合回来：投递途中用户可能在界面上加了配置
MERGE_ON_LOG = ("profiles", "accounts", "tasks", "log")

# ---- 合并发送（攒单）：一个账号一轮动作的所有通知攒成一条汇总 ----
# 除加急（人机验证、渠道故障）、测试消息外一律先进缓冲，避免一条一条发撞平台次数限制。
DIGEST_SKIP_EVENTS = ("notify.test",)
# 虽然是警告级，但已经判失败，不要压到窗口末尾，立刻单独发
DIGEST_NOW_EVENTS = ("bg.fail", "notify.dropped")
# 批次收尾事件：收到它们说明这一轮已经跑完，缩短等待尽快出手
DIGEST_TAIL_EVENTS = ("checkin.end", "task.end", "task.error")
# 任务执行过程明细：只进汇总，绝不单条推送；攒到任务收尾（task.end/task.error）再合并成一条
DIGEST_STEP_EVENTS = ("task.step",)
# 过程行里出现这些字样就算这一步没成，用来给结果行算出「成功 / 部分失败」
_STEP_BAD_RE = re.compile(u"✗|✘|×|失败|出错|异常|超时")
DIGEST_STEP_MAX_WAIT = 3600.0  # 含过程明细的批次最多压多久，任务再长也兜底发一次
DIGEST_WINDOW = 90.0      # 最后一条进来后静默多少秒合并发出
DIGEST_MAX_WAIT = 900.0   # 第一条进来最多等多久
DIGEST_TAIL_DELAY = 20.0  # 收到收尾事件后最多再等多久
DIGEST_MAX_ITEMS = 200    # 攒到这么多就不等了
DIGEST_MAX_LINES = 100    # 合并文本最多逐条列多少行（含一条龙/调度组逐项过程）
SELF_WARN_GAP = 1800.0    # 同一个自身故障事件半小时内只告警一次

def _actionable(detail):
    """从渠道返回的长错误里挑一句能行动的提示。"""
    s = str(detail or "").strip()
    if not s:
        return ""
    s = re.sub(r"\s+", " ", s)
    return s[:160]

def _is_bad(msg):
    """异常 / 加急消息：汇总里排前面。"""
    try:
        return _events.level_of(msg.event) in (_events.LEVEL_ERROR, _events.LEVEL_URGENT)
    except Exception:
        return False

def _digest_owner(msg):
    """这条消息属于哪个账号（展示用账号名，没有就退回绑定键）。"""
    extra = getattr(msg, "extra", None) or {}
    name = str(extra.get("display") or "").strip()
    if name:
        return name
    return str(getattr(msg, "account", "") or "").strip()

def _digest_brief(msg):
    """汇总里的单行：去掉 [签到] 这类域前缀，以及重复出现的账号名。"""
    text = str(getattr(msg, "text", "") or "").strip()
    s = re.sub(r"^\[[^\]]{1,10}\]\s*", "", text)
    # 拿不到账号时模板会填「未知账号」，汇总里没必要显示
    s = re.sub(u"^未知账号\\s*[·\\-—：:]?\\s*", "", s)
    owner = _digest_owner(msg)
    if owner and s.startswith(owner):
        s = s[len(owner):].lstrip(" ·-—：:")
    return s or text

def _digest_task_name(msg):
    """任务类明细的任务名：优先用可读标签，否则从绑定键里剥前缀（auto:/sched:/ck:）。"""
    key = str(getattr(msg, "event", "") or "")
    try:
        ev = _events.EVENTS.get(key)
    except Exception:
        ev = None
    group = str(getattr(ev, "group", "") or "") if ev is not None else ""
    if group != "任务" and not key.startswith("task."):
        return ""
    extra = getattr(msg, "extra", None) or {}
    name = str(extra.get("task_label") or "").strip()
    if name:
        return name
    raw = str(extra.get("task") or "").strip()
    for p in ("auto:", "sched:", "ck:"):
        if raw.startswith(p):
            return raw[len(p):].strip()
    return raw


def build_digest_text(msgs):
    """把攒下的消息合成一条：按账号分组，异常置顶，一个账号一段。"""
    msgs = [m for m in (msgs or []) if m is not None]
    if not msgs:
        return ""
    if len(msgs) == 1:
        return str(msgs[0].text or "")
    order = sorted(msgs, key=lambda m: (0 if _is_bad(m) else 1,
                                        float(getattr(m, "ts", 0) or 0)))
    groups = []
    index = {}
    for m in order:
        owner = _digest_owner(m)
        if owner not in index:
            index[owner] = len(groups)
            groups.append((owner, []))
        groups[index[owner]][1].append(m)
    # 签到开始 / 签到结束这类批次消息本身不带账号，本轮只有一个账号时
    # 它们讲的就是那个账号的事，直接并进去，别另起一个「执行记录」组
    _named = [o for o, _ in groups if o]
    if len(_named) == 1:
        _tgt = _named[0]
        _extra = []
        _merged = []
        for _o, _items in groups:
            if _o == _tgt:
                _merged.append([_tgt, list(_items)])
            elif not _o:
                _extra.extend(_items)
            else:
                _merged.append([_o, list(_items)])
        if _extra:
            for _g in _merged:
                if _g[0] == _tgt:
                    _g[1].extend(_extra)
                    _g[1].sort(key=lambda m: float(getattr(m, "ts", 0) or 0))
            groups = [(o, its) for o, its in _merged]
    bad_n = sum(1 for m in msgs if _is_bad(m))
    kinds = []
    for m in msgs:
        ev = _events.EVENTS.get(str(getattr(m, "event", "") or ""))
        g = str(getattr(ev, "group", "") or "") if ev is not None else ""
        if g and g not in kinds:
            kinds.append(g)
    kind_txt = ""
    if kinds:
        kind_txt = " · {}".format("、".join(kinds) if len(kinds) <= 3
                                  else "{} 类".format(len(kinds)))
    head = "[通知汇总] {}{} · 共 {} 条".format(time.strftime("%m-%d %H:%M"),
                                              kind_txt, len(msgs))
    today = time.strftime("%m-%d")

    def _when(m):
        """每条过程的发生时刻：当天只显示时分秒，跨天才带日期。"""
        try:
            t = float(getattr(m, "ts", 0) or 0)
        except Exception:
            t = 0.0
        if t <= 0:
            t = time.time()
        lt = time.localtime(t)
        if time.strftime("%m-%d", lt) == today:
            return time.strftime("%H:%M:%S", lt)
        return time.strftime("%m-%d %H:%M", lt)
    if bad_n:
        head += " · 异常 {}".format(bad_n)
    lines = [head]
    shown = 0
    results = []    # (账号, 任务名称, 结果文本)，结果统一收进第三个模块
    lines.append("")
    lines.append("【执行流程】")
    for owner, items in groups:
        if shown >= DIGEST_MAX_LINES:
            break
        # 这个账号本轮已经有逐项过程明细了，收尾行就不再重复一遍整段明细
        has_step = any(str(getattr(x, "event", "") or "") in DIGEST_STEP_EVENTS
                       for x in items)
        if has_step:
            # 有过程明细时整段按时间线读，异常不再单独置顶（头部已写异常条数）
            items = sorted(items, key=lambda m: float(getattr(m, "ts", 0) or 0))
        step_n = sum(1 for x in items
                     if str(getattr(x, "event", "") or "") in DIGEST_STEP_EVENTS)
        # 结果要能一眼看出成没成：数一下过程里带 ✗/失败 的和带 ✓ 的各有多少
        step_ok = step_bad = 0
        for x in items:
            if str(getattr(x, "event", "") or "") not in DIGEST_STEP_EVENTS:
                continue
            t = str(_digest_brief(x) or "")
            if _STEP_BAD_RE.search(t):
                step_bad += 1
            elif u"✓" in t or u"√" in t:
                step_ok += 1
        lines.append("")
        lines.append("■ {}".format(owner or "执行记录"))
        seen_titles = set()
        for m in items:
            if shown >= DIGEST_MAX_LINES:
                break
            # 明细可能是多行（一条龙 / 调度组逐项），首行带点，后续行缩进对齐
            rows = str(_digest_brief(m) or "").split("\n")
            ev_key = str(getattr(m, "event", "") or "")
            # 过程明细按时间逐行列出即可，不再每条后面挂一遍任务名
            tname = "" if ev_key in DIGEST_STEP_EVENTS else _digest_task_name(m)
            before = len(lines)
            if ev_key in ("task.end", "task.error", "checkin.end"):
                # 收尾事件不在这里写结论，只登记到结果模块
                title = tname or ""
                if not title:
                    # 签到这类没有任务名的事件，用文案里的域标签当名字
                    raw = str(getattr(m, "text", "") or "")
                    if raw.startswith(u"[") and u"]" in raw:
                        title = raw[1:raw.index(u"]")].strip()
                det_rows = rows[1:]
                ok_n, bad_n = step_ok, step_bad
                if not has_step and det_rows:
                    # 没有过程明细时，用收尾里自带的明细行统计成功/失败条数
                    ok_n = sum(1 for r in det_rows
                               if (u"✓" in r or u"√" in r)
                               and not _STEP_BAD_RE.search(r))
                    bad_n = sum(1 for r in det_rows if _STEP_BAD_RE.search(r))
                if ev_key == "checkin.end" and not bad_n and not ok_n:
                    if _STEP_BAD_RE.search(rows[0]):
                        bad_n = 1
                if ev_key == "task.error":
                    reason = " ".join((det_rows[0] if det_rows else rows[0]).split())
                    if len(reason) > 40:
                        reason = reason[:40] + u"…"
                    status = u"失败 · {}".format(reason)
                    det_rows = det_rows[1:]
                elif bad_n:
                    if not ok_n and not has_step:
                        # 一项都没成功，就别写「部分失败」，直接算失败并带上原因
                        reason = " ".join(rows[0].split())
                        if len(reason) > 40:
                            reason = reason[:40] + u"…"
                        status = u"失败 · {}".format(reason)
                    else:
                        total = step_n if has_step else (ok_n + bad_n)
                        status = u"部分失败 · {}/{} 项成功".format(ok_n, total)
                elif ok_n or step_n:
                    status = u"成功 · {} 项完成".format(step_n or ok_n)
                else:
                    status = u"成功"
                results.append((owner, title, status))
                if has_step:
                    # 过程上面已经逐行列过，流程模块不再重复收尾
                    continue
                # 没有过程明细时，收尾自带的明细就是唯一的过程，列进流程模块
                if ev_key == "task.error":
                    tag = u"出错"
                elif ev_key == "checkin.end":
                    tag = u"失败" if bad_n else u"成功"
                else:
                    tag = u"完成"
                # 同组上面已经出现过这个名字（比如「开始 签到」），这里就不再重复
                show_name = bool(title) and title not in seen_titles
                if title:
                    seen_titles.add(title)
                lines.append("· {} {}{}".format(
                    _when(m),
                    "{} ".format(title) if show_name else "",
                    tag))
                for r in det_rows:
                    lines.append("  {}".format(r))
                shown += max(1, len(lines) - before)
                continue
            first = rows[0]
            if tname and tname not in first:
                first = "{}（{}）".format(first, tname)
            if tname:
                seen_titles.add(tname)
            lines.append("· {} {}".format(_when(m), first))
            for r in rows[1:]:
                lines.append("  {}".format(r))
            shown += max(1, len(lines) - before)
    if results:
        lines.append("")
        lines.append("【结果】")
        for owner, title, status in results:
            who = owner or u"执行记录"
            if title and title != owner:
                who = u"{} · {}".format(who, title)
            lines.append(u"■ {}：{}".format(who, status))
    rest = len(msgs) - shown
    if rest > 0:
        lines.append("……另有 {} 条，详见通知页发送记录".format(rest))
    return "\n".join(lines)
class _Rate(object):
    """单渠道限流器：滑窗计数 + 最小间隔。"""

    __slots__ = ("times", "last")

    def __init__(self):
        self.times = []
        self.last = 0.0

    def wait_needed(self, rate_per_min, min_interval, now=None):
        now = now if now is not None else time.time()
        wait = 0.0
        if min_interval and self.last:
            wait = max(wait, self.last + float(min_interval) - now)
        if rate_per_min:
            self.times = [t for t in self.times if now - t < 60.0]
            if len(self.times) >= int(rate_per_min):
                wait = max(wait, self.times[0] + 60.0 - now)
        return max(0.0, wait)

    def mark(self, now=None):
        now = now if now is not None else time.time()
        self.times.append(now)
        self.last = now

class Dispatcher(object):
    """通知分发器。进程内单例（见 get_dispatcher）。"""

    def __init__(self):
        self._q = queue.Queue(maxsize=MAX_QUEUE)
        self._lock = threading.RLock()
        self._thread = None
        self._stop = False
        self._dedup = {}          # dedup_key -> ts
        self._rate = {}           # (channel_kind, 身份hash) -> _Rate
        self._listeners = []      # 日志观察者 fn(entry dict)
        self.sent_count = 0
        self.fail_count = 0
        self._pend = {}           # profile_id -> [NotifyMessage]，攒着等合并
        self._pend_first = {}     # profile_id -> 第一条进缓冲的时间
        self._pend_timer = {}     # profile_id -> threading.Timer
        self._warned = {}         # 自身故障事件 -> 上次告警时间
        self._fail_streak = {}    # 渠道名 -> 连续失败次数（各渠道各算，不串号）
        self._in_warn = False     # 正在发自身告警（防递归）

    # -------------------------------------------------- 启停
    def ensure_thread(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            t = threading.Thread(target=self._run, name="NotifyDispatcher", daemon=True)
            self._thread = t
            t.start()

    def stop(self):
        with self._lock:
            self._stop = True
        try:
            self._q.put_nowait(None)
        except Exception:
            pass

    # -------------------------------------------------- 观察者
    def add_listener(self, fn):
        """注册发送日志回调（页面刷新用）。"""
        if callable(fn) and fn not in self._listeners:
            self._listeners.append(fn)

    def remove_listener(self, fn):
        try:
            self._listeners.remove(fn)
        except ValueError:
            pass

    def _notify_listeners(self, entry):
        for fn in list(self._listeners):
            try:
                fn(entry)
            except Exception:
                pass

    # -------------------------------------------------- 入队
    def post(self, msg):
        """把消息放进队列。队列满（说明渠道全挂或网络长时间不通）时丢最老的。"""
        self.ensure_thread()
        try:
            self._q.put_nowait(msg)
            return True
        except queue.Full:
            try:
                self._q.get_nowait()
            except Exception:
                pass
            try:
                self._q.put_nowait(msg)
            except Exception:
                self._self_warn("notify.dropped", "队列已满且放不进新消息")
                return False
            self._self_warn(
                "notify.dropped",
                "队列已满（{} 条），已丢弃最旧消息".format(MAX_QUEUE))
            return True

    # -------------------------------------------------- 主循环
    def _run(self):
        while not self._stop:
            try:
                msg = self._q.get(timeout=1.0)
            except queue.Empty:
                continue
            if msg is None:
                continue
            try:
                self._handle(msg)
            except Exception:
                pass

    def _handle(self, msg):
        cfg = _store.load()
        if not cfg.get("enabled", True):
            return
        # 静音时段：加急照发
        if not msg.urgent and _store.in_quiet_span(cfg):
            self._log(cfg, msg, False, "静音时段，未发送")
            return
        # 收件人：绑定的那套 + 自己开了广播的配置（广播是每条配置自己的开关）
        targets = self._targets(msg, cfg)
        if not targets:
            return
        # 去重：加急照发；广播时整条消息只计一次，不按目标重复计时
        if len(targets) == 1:
            # 一对一的老口径：去重键里带上命中的 profile 片段
            msg.profile_id = targets[0][0]
        window = float(cfg.get("dedup_window") or 0)
        if window > 0 and not msg.urgent:
            now = time.time()
            key = msg.dedup_key()
            last = self._dedup.get(key, 0.0)
            if now - last < window:
                return
            self._dedup[key] = now
            if len(self._dedup) > 500:
                for k, ts in list(self._dedup.items()):
                    if now - ts > window * 4:
                        self._dedup.pop(k, None)
        live = 0
        for pid, profile in targets:
            if not profile.get("enabled", True):
                if len(targets) == 1:
                    self._log(cfg, msg, False, "该配置已停用，未发送")
                continue
            events = profile.get("events") or {}
            if not events.get(msg.event):
                continue  # 未订阅：静默跳过，不写日志免得刷屏
            # 广播时每个目标各拿一份副本，合并发送按 pid 分桶、日志也不串号
            one = msg if len(targets) == 1 else copy.copy(msg)
            one.profile_id = pid
            live += 1
            if self._should_digest(one, cfg):
                self._digest_add(pid, one, cfg)
                continue
            self._deliver(cfg, pid, profile, one)
        if not live and len(targets) > 1:
            self._log(cfg, msg, False, "命中的配置都停用了或没订阅该事件，未发送")

    def _targets(self, msg, cfg):
        """这条消息该发给哪些配置：[(pid, profile), ...]。

        广播是每个配置自己的开关，不是全局开关：
        - 绑定目标（账号绑定 > 任务绑定）那一条永远按一对一发；
        - 谁开了广播，谁额外收下所有消息（自己不重复收）；
        - 既没绑定、也没人开广播 → 不发，写一条日志。
        """
        profiles = cfg.get("profiles") or {}
        out = []
        seen = set()
        pid, profile = _store.profile_for_message(msg, cfg)
        if pid and isinstance(profile, dict) and profile:
            out.append((str(pid), profile))
            seen.add(str(pid))
        for cpid, p in profiles.items():
            if not isinstance(p, dict) or not p:
                continue
            if not p.get("broadcast"):
                continue
            cpid = str(cpid)
            if cpid in seen:
                continue
            out.append((cpid, p))
            seen.add(cpid)
        if not out:
            self._log(cfg, msg, False, "账号未绑定通知配置，未发送")
        return out

    def _deliver_with_fallback(self, cfg, pid, profile, msg):
        """只投给这条消息自己所属的那套配置，绝不改投别人的配置。

        一对一发送：账号没绑就不发，目标配置没有可用渠道也不发——宁可漏报，
        也不把某个账号的消息塞进别人的配置里。方法名保留，合并发送与原有
        调用点仍走这里。
        """
        return self._deliver(cfg, pid, profile, msg)

    def _send_with_retry(self, ch, cfg, msg, rate_key):
        res = None
        for attempt in range(len(RETRY_DELAYS) + 1):
            r = self._rate.get(rate_key)
            if r is None:
                r = _Rate()
                self._rate[rate_key] = r
            wait = r.wait_needed(ch.rate_per_min, ch.min_interval)
            if wait > 0:
                # 限流等待最多 65 秒（跨过一分钟窗口即可），避免线程睡死
                time.sleep(min(wait, 65.0))
            r.mark()
            try:
                res = ch.send(msg.text, cfg)
            except Exception as e:
                res = _base.SendResult(False, 0, "{}: {}".format(type(e).__name__, e))
            if res is not None and res.ok:
                return res
            if res is not None and not res.retryable:
                return res
            if attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
        return res or _base.SendResult(False, 0, "发送失败")

    # -------------------------------------------------- 日志
    def _log(self, cfg, msg, ok, detail, channel=""):
        try:
            _store.append_log(cfg, msg.text, ok=ok,
                              extra={"detail": detail, "channel": channel})
            # 手里的 cfg 可能是发送前的快照，合上磁盘新增的配置再写，别把界面刚存的冲掉
            _store.save_log_only(cfg)
        except Exception:
            pass
        entry = {"ts": time.time(), "text": msg.text, "ok": bool(ok),
                 "detail": detail, "channel": channel, "event": msg.event}
        self._notify_listeners(entry)
        # 渠道连续投不出去 = 通知系统自身坏了，这时候沉默才是最危险的
        # 计数按渠道分开：A 渠道失败不该让 B 渠道的成功把计数清零，也不该互相累加误报
        if channel and not self._in_warn:
            if ok:
                self._fail_streak.pop(channel, None)
            else:
                n = self._fail_streak.get(channel, 0) + 1
                if n >= 3:
                    self._fail_streak.pop(channel, None)
                    self._self_warn(
                        "notify.channel_fail",
                        "{} 连续 3 次发送失败，最近一次：{}".format(
                            channel, detail))
                else:
                    self._fail_streak[channel] = n

    # -------------------------------------------------- 投递
    def _usable_channels(self, profile):
        """该 Profile 下校验通过的渠道（启用 + 必填项齐全）。"""
        out = []
        for c in (profile.get("channels") or []):
            if not c.get("enabled", True):
                continue
            ch = _base.get_channel(str(c.get("kind") or ""))
            if ch is None:
                continue
            ok, _why = ch.validate_ready(c.get("cfg") or {})
            if ok:
                out.append((ch, c))
        return out

    def _rate_key(self, ch, ccfg):
        """限流键：按「渠道 + 平台侧身份」算，不按配置算。

        两个配置填同一个 webhook / 同一个机器人时，平台限的是同一个额度，
        本地各给一份额度会让实际速率翻倍，更容易被平台限频或封。
        """
        ids = tuple(getattr(ch, "ID_FIELDS", ()) or ())
        try:
            ccfg = ch.normalize(ccfg or {}) or (ccfg or {})
        except Exception:
            ccfg = ccfg or {}
        if ids:
            raw = "|".join(str((ccfg or {}).get(k) or "") for k in ids)
        else:
            raw = "|".join("{}={}".format(k, (ccfg or {}).get(k))
                           for k in sorted((ccfg or {}).keys()))
        if not raw.strip("|"):
            return (ch.kind, "")
        return (ch.kind, hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16])

    def _deliver(self, cfg, pid, profile, msg):
        """真发：逐渠道投递 + 写发送日志 + 计数。返回是否有渠道成功。"""
        usable = self._usable_channels(profile)
        if not usable:
            self._log(cfg, msg, False, "该配置没有可用渠道")
            return False
        any_ok = False
        for idx, (ch, c) in enumerate(usable):
            ccfg = c.get("cfg") or {}
            res = self._send_with_retry(ch, ccfg, msg, self._rate_key(ch, ccfg))
            if res.ok:
                any_ok = True
                self._log(cfg, msg, True, "{} 已发送".format(ch.name),
                          channel=ch.name)
            else:
                self._log(cfg, msg, False,
                          "{} 失败：{}".format(ch.name, _actionable(res.detail)),
                          channel=ch.name)
        if any_ok:
            self.sent_count += 1
        else:
            self.fail_count += 1
        return any_ok

    # -------------------------------------------------- 合并发送（攒单）
    def _should_digest(self, msg, cfg):
        """这条要不要先攒着，等一轮动作结束合并成一条。

        省额度口径：普通消息（开始/成功/批次结束）一律先攒，一轮只发一条；
        异常（失败、掉登录、任务出错、程序异常）和加急（人机验证、渠道故障）
        不等窗口，立刻单独发；测试消息也不攒。
        """
        if msg.urgent:
            return False
        if str(msg.event) in DIGEST_SKIP_EVENTS:
            return False
        if str(msg.event) in DIGEST_NOW_EVENTS:
            return False
        if _is_bad(msg):
            # 异常要马上看见，混进汇总会被压到窗口结束
            return False
        if str(msg.event) in DIGEST_STEP_EVENTS:
            # 执行过程明细只进汇总：全部攒起来，任务收尾后合并成一条
            return True
        return bool(cfg.get("digest_enabled", True))
    def _digest_window(self, cfg):
        """合并窗口（秒）：最后一条进来后静默多久合并发出，默认 90。"""
        try:
            w = float(cfg.get("digest_window") or DIGEST_WINDOW)
        except Exception:
            w = DIGEST_WINDOW
        return min(max(w, 5.0), 86400.0)

    def _digest_add(self, pid, msg, cfg):
        """入缓冲，定时器改成「最后一条之后静默窗口秒」；批次收尾后再缩短等待。"""
        now = time.time()
        with self._lock:
            self._pend.setdefault(pid, []).append(msg)
            self._pend_first.setdefault(pid, now)
            n = len(self._pend[pid])
            first = self._pend_first[pid]
            old = self._pend_timer.pop(pid, None)
        if old is not None:
            try:
                old.cancel()
            except Exception:
                pass
        win = self._digest_window(cfg)
        max_wait = win if win > DIGEST_MAX_WAIT else DIGEST_MAX_WAIT
        delay = min(win, max(1.0, max_wait - (now - first)))
        # 批次里混着任务执行过程：不能按静默窗口先发出去一半，
        # 整批压到任务收尾（task.end/task.error）再合并成一条
        has_step = str(msg.event) in DIGEST_STEP_EVENTS
        if not has_step:
            with self._lock:
                has_step = any(str(getattr(x, "event", "") or "") in DIGEST_STEP_EVENTS
                               for x in (self._pend.get(pid) or []))
        if has_step and str(msg.event) not in DIGEST_TAIL_EVENTS:
            step_wait = max(max_wait, DIGEST_STEP_MAX_WAIT)
            delay = max(1.0, step_wait - (now - first))
        if n >= DIGEST_MAX_ITEMS:
            delay = 0.5
        elif str(msg.event) in DIGEST_TAIL_EVENTS:
            # 这一轮已经跑完，不让用户干等整个静默窗口
            delay = min(delay, DIGEST_TAIL_DELAY)
        t = threading.Timer(delay, self.flush_digest, args=(pid,))
        t.daemon = True
        with self._lock:
            self._pend_timer[pid] = t
        t.start()
        if str(msg.event) in DIGEST_TAIL_EVENTS:
            # 批次已经收尾：其它账号的汇总也别再各等一个静默窗口，一起提前发
            self._digest_hasten(pid, DIGEST_TAIL_DELAY)

    def _digest_hasten(self, skip_pid, delay):
        """把除 skip_pid 之外还在等的账号汇总提前到 delay 秒后发。"""
        with self._lock:
            pids = [x for x in self._pend if x != skip_pid and self._pend.get(x)]
            olds = [(x, self._pend_timer.pop(x, None)) for x in pids]
        for _x, tm in olds:
            if tm is not None:
                try:
                    tm.cancel()
                except Exception:
                    pass
        for x, _tm in olds:
            t2 = threading.Timer(delay, self.flush_digest, args=(x,))
            t2.daemon = True
            with self._lock:
                self._pend_timer[x] = t2
            t2.start()
    def flush_digest(self, pid=None):
        """把攒着的消息立刻合并发出；pid 为空则所有 Profile 都发。"""
        with self._lock:
            pids = [pid] if pid else list(self._pend.keys())
        for p in pids:
            self._flush_digest_one(p)

    def _flush_digest_one(self, pid):
        with self._lock:
            t = self._pend_timer.pop(pid, None)
            msgs = self._pend.pop(pid, []) or []
            self._pend_first.pop(pid, None)
        if t is not None:
            try:
                t.cancel()
            except Exception:
                pass
        if not msgs:
            return
        cfg = _store.load()
        if not cfg.get("enabled", True):
            return
        text = build_digest_text(msgs)
        if not text:
            return
        profile = (cfg.get("profiles") or {}).get(pid)
        if not isinstance(profile, dict) or not profile:
            # 一对一：找不到绑定的配置就不发，也不落进默认配置
            self._self_warn(
                "notify.dropped",
                "合并消息找不到绑定的配置，{} 条未发送".format(len(msgs)))
            return
        if not profile.get("enabled", True):
            self._log(cfg, msgs[-1], False, "该配置已停用，合并消息未发送")
            return
        msg = NotifyMessage(event="digest", text=text, account="",
                            profile_id=pid, urgent=False)
        try:
            self._deliver(cfg, pid, profile, msg)
        except Exception as e:
            self._self_warn("notify.dropped",
                            "合并消息发送异常：{}".format(str(e)[:120]))
    def _self_warn(self, event, detail):
        """通知系统自己出问题时，绕开正常队列直接告警（同一事件限频）。"""
        now = time.time()
        with self._lock:
            last = self._warned.get(event, 0.0)
            if now - last < SELF_WARN_GAP:
                return
            self._warned[event] = now
        try:
            text = _events.format_message(event, account="", detail=detail)
        except Exception:
            text = str(detail or "")
        try:
            cfg = _store.load()
            _store.append_log(cfg, text, ok=False,
                              extra={"detail": detail, "channel": "__self__"})
            _store.save_log_only(cfg)
        except Exception:
            pass
        self._notify_listeners(
            {"ts": now, "text": text, "ok": False, "detail": detail,
             "channel": "__self__", "event": event})
        t = threading.Thread(target=self._self_warn_send, args=(text,),
                             name="NotifySelfWarn", daemon=True)
        t.start()

    def _self_warn_send(self, text):
        """旁路线程：按默认 Profile 直投一条告警，不经队列、不重试。"""
        if self._in_warn:
            return
        self._in_warn = True
        try:
            cfg = _store.load()
            if not cfg.get("enabled", True):
                return
            pid = str(cfg.get("default_profile") or "default")
            profile = (cfg.get("profiles") or {}).get(pid) or {}
            usable = self._usable_channels(profile)
            if not usable:
                return
            ch, c = usable[0]
            try:
                ch.send(text, c.get("cfg") or {})
            except Exception:
                pass
        except Exception:
            pass
        finally:
            self._in_warn = False

    # -------------------------------------------------- 同步测试
    def send_now(self, channel_kind, cfg, text):
        """页面「测试」按钮：跳过队列直接发，返回 SendResult（不留后台线程）。"""
        ch = _base.get_channel(channel_kind)
        if ch is None:
            return _base.SendResult(False, 0, "未知渠道：{}".format(channel_kind))
        ok, why = ch.validate_ready(cfg or {})
        if not ok:
            return _base.SendResult(False, 0, why)
        try:
            return ch.send(text, cfg or {})
        except Exception as e:
            return _base.SendResult(False, 0, "{}: {}".format(type(e).__name__, e))

_DISPATCHER = None
_DLOCK = threading.Lock()

def get_dispatcher():
    global _DISPATCHER
    with _DLOCK:
        if _DISPATCHER is None:
            _base.load_channels()
            _DISPATCHER = Dispatcher()
            _DISPATCHER.ensure_thread()
        return _DISPATCHER
