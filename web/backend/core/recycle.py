#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 回收站操作（复用桌面版并新增批量接口）。

实测坑（2026-12-16）：`SHFileOperationW` 内部会自己做 CoInitializeEx，在后台 worker
线程里偶尔会卡死在 combase 的临界区/条件变量上（py-spy 原生栈：
ZwWaitForAlertByThreadId → RtlSleepConditionVariableCS → CoInitializeEx →
SHFileOperationWithAdditionalFlags）。表现是「压缩器进度 100% 不动、面板还活着、
整条交接队列堵死」，只能重启后端。

所以这里不再把 `SHFileOperationW` 直接跑在调用线程上：
- 每次回收丢进一个独立 daemon 线程，并显式 `CoInitializeEx(COINIT_APARTMENTTHREADED)`；
- 调用方带超时 `join`，超时就判失败返回 False —— 源文件保留，worker 继续往下走。
"""
from __future__ import annotations

import ctypes
import sys
import threading
from typing import List

# FO_DELETE=3; FOF_ALLOWUNDO=0x40, FOF_NOCONFIRMATION=0x10, FOF_NOERRORUI=0x400
_FLAGS = 0x40 | 0x10 | 0x400
_COINIT_APARTMENTTHREADED = 0x2
DEFAULT_TIMEOUT = 20.0   # 单次回收最长等待（秒）；正常同卷移入回收站是毫秒级


class _SHFILEOPSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        # Win32 中 fAnyOperationsAborted 是 BOOL(4 字节)
        ("fAnyOperationsAborted", ctypes.c_uint),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def _run_op(p_from: str) -> bool:
    op = _SHFILEOPSTRUCT()
    op.hwnd = 0
    op.wFunc = 3  # FO_DELETE
    op.pFrom = p_from
    op.pTo = None
    op.fFlags = _FLAGS
    op.fAnyOperationsAborted = 0
    op.hNameMappings = None
    op.lpszProgressTitle = None
    try:
        ole32 = ctypes.windll.ole32
        hr = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
        try:
            result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            return result == 0
        finally:
            # 只有自己初始化成功（S_OK=0 / S_FALSE=1）才配对 CoUninitialize
            if hr in (0, 1):
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass
    except Exception:
        return False


def _run_op_bounded(p_from: str, timeout: float = DEFAULT_TIMEOUT) -> bool:
    """在独立线程里跑 SHFileOperationW，超时即放弃（不阻塞调用方）。"""
    box = {"ok": False}

    def _job():
        box["ok"] = _run_op(p_from)

    t = threading.Thread(target=_job, daemon=True, name="recycle-bin-op")
    t.start()
    t.join(timeout)
    if t.is_alive():
        # 卡住了：这次回收放弃，源文件留着（worker 不会跟着卡死）
        return False
    return bool(box["ok"])


def send_to_recycle_bin(path: str, timeout: float = DEFAULT_TIMEOUT) -> bool:
    """单个文件移入回收站（可恢复）。超时返回 False，绝不无限阻塞。"""
    if sys.platform != "win32":
        return False
    # pFrom 需双 null 结尾：str 末尾补一个 \0，c_wchar_p 再自动补一个
    return _run_op_bounded(path + "\0", timeout)


def send_many_to_recycle_bin(paths: List[str], timeout: float = DEFAULT_TIMEOUT) -> bool:
    """批量移入回收站：一次 SHFileOperationW 调用，明显快于逐个。"""
    if sys.platform != "win32" or not paths:
        return False
    joined = "\0".join(paths) + "\0"  # 各路径以 \0 分隔，整体再补一个 \0
    return _run_op_bounded(joined, timeout)
