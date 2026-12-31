# -*- coding: utf-8 -*-
"""按进程静音 / 恢复本机音频（Windows Core Audio）。

为什么需要这个：
    桌面分身的声音是 RDP 控件把子会话音频重定向到本机播放。RDP 的
    AudioRedirectionMode 是「建连参数」，控件只在 Connect 那一刻读一次，
    连上之后再改属性对当前连接无效 —— 旧做法只能提示用户重开画面。
    这里绕开 RDP 参数，直接对本机正在出声的音频会话做静音/恢复，
    点一下立刻生效，不需要重连、也不影响子会话里的程序。

用法：
    from audio_mute import list_sessions, set_mute_for_pids, set_mute_for_process
    list_sessions()                     # [(pid, muted, is_system_sounds)]
    set_mute_for_process(os.getpid(), True)
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import subprocess

HRESULT = ctypes.c_long

_CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
_IID_IAudioSessionManager2 = "{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}"
_IID_IAudioSessionControl2 = "{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}"
_IID_ISimpleAudioVolume = "{87CE5498-68D6-44E5-9215-6DA47EF883D8}"

_CLSCTX_ALL = 0x17
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = -2147417850


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


_ole32 = ctypes.OleDLL("ole32")
_ole32.CLSIDFromString.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(GUID)]
_ole32.CLSIDFromString.restype = HRESULT
_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wt.DWORD]
_ole32.CoInitializeEx.restype = HRESULT
_ole32.CoCreateInstance.argtypes = [ctypes.POINTER(GUID), ctypes.c_void_p, wt.DWORD,
                                    ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
_ole32.CoCreateInstance.restype = HRESULT


def _guid(text: str) -> GUID:
    g = GUID()
    _ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
    return g


def _vtbl(ptr, idx):
    """取 COM 接口指针的第 idx 个虚表项。"""
    table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return table[idx]


def _fn(ptr, idx, argtypes, restype=HRESULT):
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(_vtbl(ptr, idx))


def _release(ptr):
    if not ptr:
        return
    try:
        _fn(ptr, 2, [])(ptr)
    except Exception:
        pass


def _com_ready() -> bool:
    try:
        hr = _ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
        # S_OK / S_FALSE / RPC_E_CHANGED_MODE（已在别的套间初始化过）都能继续用
        return hr in (0, 1, _RPC_E_CHANGED_MODE)
    except Exception:
        return False


def _session_manager():
    """取默认播放设备的 IAudioSessionManager2 指针；失败返回 None。"""
    if not _com_ready():
        return None
    clsid = _guid(_CLSID_MMDeviceEnumerator)
    iid = _guid(_IID_IMMDeviceEnumerator)
    enum_dev = ctypes.c_void_p()
    if _ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid),
                               ctypes.byref(enum_dev)) < 0 or not enum_dev:
        return None
    dev = ctypes.c_void_p()
    try:
        _fn(enum_dev, 4, [ctypes.c_int, ctypes.c_int,
                          ctypes.POINTER(ctypes.c_void_p)])(enum_dev, 0, 0, ctypes.byref(dev))
    finally:
        _release(enum_dev)
    if not dev:
        return None
    iid_mgr = _guid(_IID_IAudioSessionManager2)
    mgr = ctypes.c_void_p()
    try:
        _fn(dev, 3, [ctypes.POINTER(GUID), wt.DWORD, ctypes.c_void_p,
                     ctypes.POINTER(ctypes.c_void_p)])(
            dev, ctypes.byref(iid_mgr), _CLSCTX_ALL, None, ctypes.byref(mgr))
    finally:
        _release(dev)
    return mgr if mgr else None


def _iter_sessions():
    """产出 (pid, muted, is_system, volume_ptr)，调用方负责 release volume_ptr。"""
    mgr = _session_manager()
    if not mgr:
        return
    sess_enum = ctypes.c_void_p()
    try:
        _fn(mgr, 5, [ctypes.POINTER(ctypes.c_void_p)])(mgr, ctypes.byref(sess_enum))
        if not sess_enum:
            return
        count = ctypes.c_int(0)
        _fn(sess_enum, 3, [ctypes.POINTER(ctypes.c_int)])(sess_enum, ctypes.byref(count))
        for i in range(max(0, count.value)):
            ctrl = ctypes.c_void_p()
            if _fn(sess_enum, 4, [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)])(
                    sess_enum, i, ctypes.byref(ctrl)) < 0 or not ctrl:
                continue
            pid, is_sys = 0, False
            c2 = ctypes.c_void_p()
            iid_c2 = _guid(_IID_IAudioSessionControl2)
            try:
                _fn(ctrl, 0, [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)])(
                    ctrl, ctypes.byref(iid_c2), ctypes.byref(c2))
                if c2:
                    p = wt.DWORD(0)
                    _fn(c2, 14, [ctypes.POINTER(wt.DWORD)])(c2, ctypes.byref(p))
                    pid = int(p.value)
                    s = ctypes.c_int(0)
                    _fn(c2, 15, [ctypes.POINTER(ctypes.c_int)])(c2, ctypes.byref(s))
                    is_sys = bool(s.value)
            except Exception:
                pass
            finally:
                _release(c2)
            vol = ctypes.c_void_p()
            iid_v = _guid(_IID_ISimpleAudioVolume)
            muted = False
            try:
                _fn(ctrl, 0, [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)])(
                    ctrl, ctypes.byref(iid_v), ctypes.byref(vol))
                if vol:
                    m = ctypes.c_int(0)
                    _fn(vol, 6, [ctypes.POINTER(ctypes.c_int)])(vol, ctypes.byref(m))
                    muted = bool(m.value)
            except Exception:
                pass
            finally:
                _release(ctrl)
            yield (pid, muted, is_sys, vol)
    finally:
        _release(sess_enum)
        _release(mgr)


def list_sessions() -> list:
    """当前默认播放设备上的音频会话：[(pid, muted, is_system_sounds)]。"""
    out = []
    for pid, muted, is_sys, vol in _iter_sessions():
        out.append((pid, muted, is_sys))
        _release(vol)
    return out


def set_mute_for_pids(pids, mute: bool) -> int:
    """把属于给定 pid 集合的音频会话设为静音/恢复，返回实际处理的会话数。"""
    wanted = {int(p) for p in (pids or []) if int(p or 0) > 0}
    if not wanted:
        return 0
    done = 0
    for pid, _muted, _is_sys, vol in _iter_sessions():
        try:
            if pid in wanted and vol:
                if _fn(vol, 5, [wt.BOOL, ctypes.c_void_p])(
                        vol, wt.BOOL(bool(mute)), None) >= 0:
                    done += 1
        except Exception:
            pass
        finally:
            _release(vol)
    return done


def pids_of_process(names) -> set:
    """按进程名（不含 .exe）取本机所有 pid。"""
    out = set()
    for name in names:
        try:
            r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq %s.exe" % name, "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=15,
                               creationflags=0x08000000)
            for line in (r.stdout or "").splitlines():
                parts = [x.strip('"') for x in line.strip().split('","')]
                if len(parts) >= 2 and parts[1].isdigit():
                    out.add(int(parts[1]))
        except Exception:
            pass
    return out


def set_mute_for_process(pid: int, mute: bool) -> int:
    return set_mute_for_pids({pid}, mute)


def set_mute_for_app(names, extra_pids=None, mute=True) -> int:
    """按进程名集合（含当前进程）静音/恢复，返回处理的会话数。"""
    pids = set(pids_of_process(names or []))
    for p in (extra_pids or []):
        if int(p or 0) > 0:
            pids.add(int(p))
    pids.add(os.getpid())
    return set_mute_for_pids(pids, bool(mute))
