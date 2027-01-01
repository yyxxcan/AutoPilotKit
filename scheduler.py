#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GenshinMultiAccountScheduler - 原神一条龙定时启动器
===========================================
一个简单的 GUI 程序，用来定时启动 AutoPilotKit。
"""

import os, sys, json, time, glob, subprocess, threading
from datetime import datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

# ============================================================
# 常量
# ============================================================
SCRIPT_DIR = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "scheduler_config.json"

_scheduler_lock = threading.Lock()

# ============================================================
# 配置管理
# ============================================================
_CFG_LOG_LOCK = threading.Lock()


def _cfg_log(msg):
    """配置异常记录：写 scheduler_config.json.errors.log，同时打印一行。"""
    try:
        with _CFG_LOG_LOCK:
            with open(str(CONFIG_PATH) + ".errors.log", "a", encoding="utf-8") as f:
                f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass
    try:
        print("[定时启动器] %s" % msg)
    except Exception:
        pass


def _atomic_write_json(path, obj):
    """写临时文件 -> flush+fsync -> 原子替换，避免断电/强杀留下半截 JSON。"""
    path = str(path)
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(tmp) or ".", exist_ok=True)
    except Exception:
        pass
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        try:
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, path)


def _config_backup(path, keep=5):
    """保存前备份为 <名字>.autobak_<时间戳>，只保留最近 keep 份。"""
    path = str(path)
    if not os.path.isfile(path):
        return
    try:
        _dir = os.path.dirname(path) or "."
        _base = os.path.basename(path)
        dst = os.path.join(_dir, "%s.autobak_%s" % (_base, time.strftime("%Y%m%d_%H%M%S")))
        with open(path, "rb") as _src, open(dst, "wb") as _out:
            _out.write(_src.read())
        _baks = sorted(glob.glob(os.path.join(_dir, _base + ".autobak_*")))
        for _old in _baks[:-max(1, int(keep))]:
            try:
                os.unlink(_old)
            except OSError:
                pass
    except Exception as _e:
        _cfg_log("备份定时启动器配置失败：%s" % _e)


def _load_json_recover(path, default, label=""):
    """读取 JSON；损坏时改名留证并回退最近备份。返回 (data, note)。"""
    path = str(path)
    if not os.path.isfile(path):
        return default, "missing"
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f), "ok"
    except Exception as _e:
        _base = os.path.basename(path)
        _dir = os.path.dirname(path) or "."
        # 固定文件名（不用时间戳）：反复损坏时覆盖同一份留证，不会把目录堆满
        bad = "%s.bad" % path
        try:
            os.replace(path, bad)
            _cfg_log("%s 解析失败（%s），坏文件已改名留证：%s"
                     % (label or _base, _e, os.path.basename(bad)))
        except Exception:
            _cfg_log("%s 解析失败（%s），留证改名也失败" % (label or _base, _e))
        for _bak in reversed(sorted(glob.glob(os.path.join(_dir, _base + ".autobak_*")))):
            try:
                with open(_bak, "r", encoding="utf-8") as f:
                    _data = json.load(f)
            except Exception:
                continue
            _cfg_log("%s 已从备份恢复：%s" % (label or _base, os.path.basename(_bak)))
            try:
                _atomic_write_json(path, _data)
            except Exception:
                pass
            return _data, "recovered:%s" % os.path.basename(_bak)
        _cfg_log("%s 没有可用备份，本次按空配置继续" % (label or _base))
        return default, "broken"


def load_config():
    defaults = {
        "exe_path": "AutoPilotKit_NoAccounts.exe",
        "schedules": []
    }
    user_cfg, note = _load_json_recover(CONFIG_PATH, {}, "定时启动器 scheduler_config.json")
    if not isinstance(user_cfg, dict):
        _cfg_log("定时启动器 scheduler_config.json 内容不是对象，按默认配置继续")
        user_cfg = {}
    if note not in ("ok", "missing"):
        _cfg_log("定时启动器配置读取状态：%s" % note)
    for key, default_val in defaults.items():
        if key not in user_cfg:
            user_cfg[key] = default_val
    return user_cfg


def save_config(cfg):
    """备份 + 原子写；失败返回 False，旧文件保持不动。"""
    with _scheduler_lock:
        try:
            _config_backup(str(CONFIG_PATH))
            _atomic_write_json(CONFIG_PATH, cfg)
            return True
        except Exception as e:
            _cfg_log("定时启动器 scheduler_config.json 保存失败：%s" % e)
            return False

# ============================================================
# 主窗口
# ============================================================
class GenshinMultiAccountScheduler:
    def __init__(self, root):
        self.root = root
        self.root.title("原神一条龙定时启动器")
        self.root.geometry("500x520")
        self.root.minsize(400, 400)
        self.root.configure(bg="#F5F8FC")

        self.cfg = load_config()
        self.schedule_thread = None
        self.running = False

        self._build_ui()
        self._load_schedules()

    def _build_ui(self):
        # ---- 顶部标题 ----
        title_bar = tk.Frame(self.root, bg="#F5F8FC")
        title_bar.pack(side="top", fill="x", padx=20, pady=(15, 5))
        tk.Label(title_bar, text="原神一条龙定时启动器", font=("Microsoft YaHei", 16, "bold"),
                 bg="#F5F8FC", fg="#2C3E50").pack()
        tk.Label(title_bar, text="设置定时任务，自动启动 AutoPilotKit", font=("Microsoft YaHei", 10),
                 bg="#F5F8FC", fg="#7F8C8D").pack()

        # ---- 控制栏（固定） ----
        ctrl_bar = tk.Frame(self.root, bg="#E8F0FE", height=38)
        ctrl_bar.pack(side="top", fill="x")
        ctrl_bar.pack_propagate(False)

        self.status_var = tk.StringVar(value="就绪")
        tk.Label(ctrl_bar, textvariable=self.status_var, font=("Microsoft YaHei", 9),
                 bg="#E8F0FE", fg="#2C3E50").pack(side="left", padx=12, pady=9)

        self.start_stop_btn = tk.Button(ctrl_bar, text="启动定时器", command=self._toggle_scheduler,
                                        bg="#52C41A", fg="#FFFFFF", activebackground="#389E0D",
                                        relief="flat", font=("Microsoft YaHei", 10), padx=20, pady=2)
        self.start_stop_btn.pack(side="right", padx=12, pady=5)

        # ---- 可滚动内容区 ----
        scroll_container = tk.Frame(self.root, bg="#F5F8FC")
        scroll_container.pack(side="top", fill="both", expand=True, padx=20, pady=(10, 15))

        self.content_canvas = tk.Canvas(scroll_container, bg="#FFFFFF",
                                         highlightthickness=0, relief="flat")
        content_scroll = tk.Scrollbar(scroll_container, orient="vertical",
                                       command=self.content_canvas.yview)
        self.content_canvas.configure(yscrollcommand=content_scroll.set)

        self.content_canvas.pack(side="left", fill="both", expand=True)
        content_scroll.pack(side="right", fill="y")

        self.content_frame = tk.Frame(self.content_canvas, bg="#FFFFFF")
        self.content_canvas.create_window((0, 0), window=self.content_frame, anchor="nw",
                                           tags="content_inner")

        self.content_frame.bind("<Configure>",
            lambda e: self.content_canvas.configure(
                scrollregion=self.content_canvas.bbox("all")))

        def _on_canvas_width(event):
            self.content_canvas.itemconfig("content_inner",
                width=event.width)
        self.content_canvas.bind("<Configure>", _on_canvas_width)

        def _on_mousewheel(event):
            if not self.content_canvas.winfo_exists():
                return
            bbox = self.content_canvas.bbox("all")
            if bbox and bbox[3] > self.content_canvas.winfo_height():
                self.content_canvas.yview_scroll(
                    int(-1 * (event.delta / 120)), "units")
        self.content_canvas.bind("<MouseWheel>", _on_mousewheel)

        # ---- 内容：添加任务表单 ----
        add_section = tk.LabelFrame(self.content_frame, text="添加新定时任务",
                                     font=("Microsoft YaHei", 11, "bold"),
                                     bg="#FFFFFF", fg="#2C3E50",
                                     padx=12, pady=8)
        add_section.pack(fill="x", padx=10, pady=(10, 5))

        # 程序路径
        tk.Label(add_section, text="AutoPilotKit 程序路径:",
                 bg="#FFFFFF", fg="#2C3E50").pack(anchor="w")
        path_frame = tk.Frame(add_section, bg="#FFFFFF")
        path_frame.pack(fill="x", pady=(2, 8))
        self.exe_var = tk.StringVar(value=self.cfg["exe_path"])
        tk.Entry(path_frame, textvariable=self.exe_var, width=40).pack(
            side="left", fill="x", expand=True)
        tk.Button(path_frame, text="浏览...", command=self._browse_exe,
                  bg="#E0E0E0", fg="#2C3E50", relief="flat", padx=10).pack(
            side="left", padx=(5, 0))

        # 时间选择 + 重复 + 添加按钮 同行
        action_row = tk.Frame(add_section, bg="#FFFFFF")
        action_row.pack(fill="x")

        # 输入校验函数
        vcmd_hour = (self.register(self._validate_hour), '%P')
        vcmd_minute = (self.register(self._validate_minute), '%P')

        tk.Label(action_row, text="时:", bg="#FFFFFF", fg="#2C3E50").pack(side="left")
        self.hour_var = tk.StringVar(value="08")
        tk.Spinbox(action_row, from_=0, to=23, width=3, textvariable=self.hour_var,
                   format="%02.0f", validate="key",
                   validatecommand=vcmd_hour).pack(side="left", padx=(2, 8))

        tk.Label(action_row, text="分:", bg="#FFFFFF", fg="#2C3E50").pack(side="left")
        self.minute_var = tk.StringVar(value="00")
        tk.Spinbox(action_row, from_=0, to=59, width=3, textvariable=self.minute_var,
                   format="%02.0f", validate="key",
                   validatecommand=vcmd_minute).pack(side="left", padx=(2, 12))

        self.repeat_var = tk.BooleanVar(value=True)
        tk.Checkbutton(action_row, text="每天重复", variable=self.repeat_var,
                       bg="#FFFFFF", fg="#2C3E50",
                       selectcolor="#FFFFFF").pack(side="left", padx=(0, 12))

        tk.Button(action_row, text="添加", command=self._add_schedule,
                  bg="#4A90D9", fg="#FFFFFF", activebackground="#3A7BC8",
                  relief="flat", font=("Microsoft YaHei", 10),
                  padx=16, pady=2).pack(side="left")

        # ---- 内容：任务列表 ----
        list_section = tk.LabelFrame(self.content_frame, text="已设置的定时任务",
                                      font=("Microsoft YaHei", 11, "bold"),
                                      bg="#FFFFFF", fg="#2C3E50",
                                      padx=12, pady=8)
        list_section.pack(fill="both", expand=True, padx=10, pady=(5, 10))

        self.listbox = tk.Listbox(list_section,
                                  bg="#FFFFFF", fg="#2C3E50",
                                  selectbackground="#D6E8FA",
                                  selectforeground="#2C3E50",
                                  relief="flat", bd=0,
                                  font=("Microsoft YaHei", 10))
        self.listbox.pack(fill="both", expand=True)

        btn_row = tk.Frame(list_section, bg="#FFFFFF")
        btn_row.pack(fill="x", pady=(8, 0))
        tk.Button(btn_row, text="跳过下一次执行", command=self._skip_selected,
                  bg="#FA8C16", fg="#FFFFFF", activebackground="#D46B08",
                  relief="flat", font=("Microsoft YaHei", 9),
                  padx=10, pady=2).pack(side="left")
        tk.Button(btn_row, text="删除选中", command=self._delete_selected,
                  bg="#E74C3C", fg="#FFFFFF", activebackground="#C0392B",
                  relief="flat", font=("Microsoft YaHei", 9),
                  padx=12, pady=2).pack(side="left", padx=(8, 0))

    def _browse_exe(self):
        path = filedialog.askopenfilename(filetypes=[("EXE 文件", "*.exe")])
        if path:
            self.exe_var.set(path)

    @staticmethod
    def _validate_hour(P):
        if P == "":
            return True
        if not P.isdigit():
            return False
        if len(P) > 2:
            return False
        val = int(P)
        return 0 <= val <= 23

    @staticmethod
    def _validate_minute(P):
        if P == "":
            return True
        if not P.isdigit():
            return False
        if len(P) > 2:
            return False
        val = int(P)
        return 0 <= val <= 59

    def _add_schedule(self):
        exe = self.exe_var.get().strip()
        if not exe:
            messagebox.showerror("错误", "请选择程序路径")
            return

        hour = self.hour_var.get().zfill(2)
        minute = self.minute_var.get().zfill(2)
        repeat = self.repeat_var.get()

        # 检查时间格式
        try:
            int(hour), int(minute)
        except ValueError:
            messagebox.showerror("错误", "时间格式不正确")
            return

        schedule = {
            "time": f"{hour}:{minute}",
            "repeat": repeat,
            "exe": exe
        }

        self.cfg["exe_path"] = exe
        self.cfg["schedules"].append(schedule)
        save_config(self.cfg)

        # 更新列表
        desc = f"{hour}:{minute} - {'每天' if repeat else '仅一次'} - {os.path.basename(exe)}"
        self.listbox.insert(tk.END, desc)
        self.status_var.set(f"已添加任务: {hour}:{minute}")

    def _load_schedules(self):
        self.listbox.delete(0, tk.END)
        for s in self.cfg["schedules"]:
            desc = f"{s['time']} - {'每天' if s.get('repeat', True) else '仅一次'} - {os.path.basename(s['exe'])}"
            if s.get("skip_next", False):
                desc += "  [已跳过下一次执行]"
            self.listbox.insert(tk.END, desc)

    def _skip_selected(self):
        """设置选中任务「跳过下一次执行」"""
        sel = self.listbox.curselection()
        if not sel:
            self.status_var.set("请先选中要跳过的任务")
            return
        idx = sel[0]
        if idx >= len(self.cfg["schedules"]):
            return
        s = self.cfg["schedules"][idx]
        if s.get("skip_next", False):
            messagebox.showinfo("提示", "该任务已跳过下一次执行，无需重复跳过")
            return
        s["skip_next"] = True
        save_config(self.cfg)
        desc = f"{s['time']} - {os.path.basename(s['exe'])}"
        self.status_var.set(f"已跳过下一次执行：{desc} 任务")
        self._load_schedules()

    def _delete_selected(self):
        sel = self.listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        self.listbox.delete(idx)
        self.cfg["schedules"].pop(idx)
        save_config(self.cfg)
        self.status_var.set("已删除选中任务")

    def _toggle_scheduler(self):
        if not self.running:
            if not self.cfg["schedules"]:
                messagebox.showwarning("警告", "没有设置任何定时任务")
                return
            self.running = True
            self.start_stop_btn.config(text="停止定时器", bg="#E74C3C", activebackground="#C0392B")
            self.status_var.set("定时器运行中...")
            self.schedule_thread = threading.Thread(target=self._scheduler_loop, daemon=True)
            self.schedule_thread.start()
        else:
            self.running = False
            self.start_stop_btn.config(text="启动定时器", bg="#52C41A", activebackground="#389E0D")
            self.status_var.set("定时器已停止")

    def _ui_status(self, msg):
        """线程里改状态栏的统一入口：界面已销毁也不许抛异常把线程带走。"""
        try:
            self.root.after(0, lambda m=msg: self.status_var.set(m))
        except Exception:
            pass

    def _mark_stopped_abnormal(self, why=""):
        """线程异常退出时复位界面，避免"显示运行中、实际早停了"。"""
        self.running = False
        try:
            self.start_stop_btn.config(text="启动定时器", bg="#52C41A", activebackground="#389E0D")
        except Exception:
            pass
        try:
            self.status_var.set("定时器已停止" + ("（%s）" % why if why else ""))
        except Exception:
            pass

    def _scheduler_loop(self):
        """定时器后台线程：30秒轮询 + 去重 + 休眠补偿。

        整轮包 try：脏配置、缺字段、启动失败都不许把线程打死。
        原实现里一个 KeyError 就会让线程静默退出，界面却仍显示"定时器运行中"。
        """
        last_triggered = {}  # key=schedule id/index, value=最后触发日期字符串
        last_check = datetime.now()
        err = ""
        try:
            while self.running:
                try:
                    cfg = load_config()  # 每轮重载，支持外部修改
                    schedules = [s for s in (cfg.get("schedules") or []) if isinstance(s, dict)]
                    now = datetime.now()
                    current_time = now.strftime("%H:%M")
                    current_date = now.strftime("%Y-%m-%d")

                    # ---- 检测时间跳跃（系统休眠恢复），补偿错过触发 ----
                    if (now - last_check).total_seconds() > 90:
                        for i, schedule in enumerate(schedules):
                            try:
                                h, m = map(int, str(schedule.get("time") or "").split(":"))
                            except (ValueError, AttributeError):
                                continue
                            trigger_today = now.replace(hour=h, minute=m, second=0, microsecond=0)
                            # 触发时间落入休眠窗口
                            if not (last_check <= trigger_today <= now):
                                continue
                            sid = schedule.get("id", str(i))
                            if schedule.get("repeat", True):
                                if last_triggered.get(sid) == current_date:
                                    continue
                            else:
                                if schedule.get("last_run") == current_date:
                                    continue
                            last_triggered[sid] = current_date
                            # ---- 跳过下一次执行：到点不执行并清除标记 ----
                            if schedule.get("skip_next", False):
                                schedule["skip_next"] = False
                                save_config(cfg)
                                self._ui_status("已跳过下一次执行：%s - %s 任务"
                                                % (schedule.get("time"),
                                                   os.path.basename(str(schedule.get("exe") or ""))))
                                continue
                            if not schedule.get("repeat", True):
                                schedule["last_run"] = current_date
                            self._launch_exe(schedule, cfg)

                    # ---- 常规到点检查 ----
                    for i, schedule in enumerate(schedules):
                        if str(schedule.get("time") or "") != current_time:
                            continue
                        sid = schedule.get("id", str(i))

                        # ---- 去重：同一分钟只触发一次 ----
                        if schedule.get("repeat", True):
                            if last_triggered.get(sid) == current_date:
                                continue
                        else:
                            if schedule.get("last_run") == current_date:
                                continue
                            schedule["last_run"] = current_date

                        last_triggered[sid] = current_date

                        # ---- 跳过下一次执行：到点不执行并清除标记 ----
                        if schedule.get("skip_next", False):
                            schedule["skip_next"] = False
                            save_config(cfg)
                            self._ui_status("已跳过下一次执行：%s - %s 任务"
                                            % (schedule.get("time"),
                                               os.path.basename(str(schedule.get("exe") or ""))))
                            continue

                        self._launch_exe(schedule, cfg)

                    last_check = now
                except Exception as e:
                    err = "%s" % e
                    _cfg_log("定时器单轮检查异常：%r" % e)
                    self._ui_status("定时器本轮检查出错：%s" % err)
                time.sleep(30)  # 每30秒检查一次
        except Exception as e:
            err = "%s" % e
            _cfg_log("定时器线程异常退出：%r" % e)
        finally:
            if self.running:
                _e = err
                self.root.after(0, lambda: self._mark_stopped_abnormal(("异常：%s" % _e) if _e else ""))

    def _launch_exe(self, schedule, cfg=None):
        """启动指定调度的可执行文件。

        落盘写本轮刚读到的 cfg（而不是界面里那份旧对象），否则会把循环里刚改的
        last_run / skip_next 用旧数据覆盖回去。
        """
        exe_path = str((schedule or {}).get("exe") or "")
        if exe_path and os.path.isfile(exe_path):
            try:
                subprocess.Popen([exe_path], shell=True,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self._ui_status("已启动: %s" % os.path.basename(exe_path))
            except Exception as e:
                self._ui_status("启动失败: %s" % e)
        else:
            self._ui_status("文件不存在: %s" % exe_path)

        # 每次触发后保存 config（持久化 last_run / skip_next 等）
        save_config(cfg if cfg is not None else self.cfg)

# ============================================================
# 入口
# ============================================================
def main():
    root = tk.Tk()
    app = GenshinMultiAccountScheduler(root)
    root.mainloop()

if __name__ == "__main__":
    main()
