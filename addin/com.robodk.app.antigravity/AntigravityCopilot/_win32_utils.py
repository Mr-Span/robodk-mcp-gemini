"""Windows process, Job Object, HWND ownership, and edge-snapping utilities."""

from __future__ import annotations

import ctypes
import os
import socket
import sys
from typing import Optional

IS_WINDOWS = sys.platform == "win32"

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 0x00000102

GWLP_HWNDPARENT = -8
GW_OWNER = 4
AF_INET = 2
TCP_TABLE_OWNER_PID_LISTENER = 3
ERROR_INSUFFICIENT_BUFFER = 122
TH32CS_SNAPPROCESS = 0x00000002

if IS_WINDOWS:
    from ctypes import wintypes

    _IS_64BIT = ctypes.sizeof(ctypes.c_void_p) == 8
    _LONG_PTR = ctypes.c_ssize_t

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _MIB_TCPROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)

    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND

    if _IS_64BIT and hasattr(_user32, "SetWindowLongPtrW"):
        _user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, _LONG_PTR]
        _user32.SetWindowLongPtrW.restype = _LONG_PTR
    else:
        _user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        _user32.SetWindowLongW.restype = ctypes.c_long

    if hasattr(_user32, "GetDpiForWindow"):
        _user32.GetDpiForWindow.argtypes = [wintypes.HWND]
        _user32.GetDpiForWindow.restype = wintypes.UINT

    _iphlpapi.GetExtendedTcpTable.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
        wintypes.ULONG,
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    _iphlpapi.GetExtendedTcpTable.restype = wintypes.DWORD


class JobObject:
    """Windows Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""

    def __init__(self, name: Optional[str] = None) -> None:
        self._handle: Optional[int] = None
        if not IS_WINDOWS:
            return
        ctypes.set_last_error(0)
        handle = _kernel32.CreateJobObjectW(None, name)
        if not handle:
            err = ctypes.get_last_error()
            raise ctypes.WinError(err)

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ctypes.set_last_error(0)
        ok = _kernel32.SetInformationJobObject(
            handle,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(handle)
            raise ctypes.WinError(err)

        self._handle = int(handle)

    @property
    def handle(self) -> Optional[int]:
        return self._handle

    def assign_handle(self, process_handle: int) -> bool:
        """Assign an existing OS process handle to this job object."""
        if not IS_WINDOWS or not self._handle or not process_handle:
            return False
        ctypes.set_last_error(0)
        ok = _kernel32.AssignProcessToJobObject(
            wintypes.HANDLE(self._handle),
            wintypes.HANDLE(int(process_handle)),
        )
        return bool(ok)

    def assign_pid(self, pid: int) -> bool:
        """Open a process by PID and assign it to this job object."""
        if not IS_WINDOWS or not self._handle or not pid or pid <= 0:
            return False
        access = PROCESS_SET_QUOTA | PROCESS_TERMINATE
        ctypes.set_last_error(0)
        proc_handle = _kernel32.OpenProcess(access, False, int(pid))
        if not proc_handle:
            return False
        try:
            return self.assign_handle(int(proc_handle))
        finally:
            _kernel32.CloseHandle(proc_handle)

    def close(self) -> None:
        """Close the job handle, terminating assigned child processes."""
        if IS_WINDOWS and self._handle:
            _kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            self._handle = None

    def __enter__(self) -> "JobObject":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def _find_parent_robodk_pid() -> Optional[int]:
    if not IS_WINDOWS:
        return None
    my_pid = os.getpid()
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    if not snap or snap == INVALID_HANDLE:
        return None
    try:
        entries: dict[int, tuple[int, str]] = {}
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if _kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                entries[int(entry.th32ProcessID)] = (
                    int(entry.th32ParentProcessID),
                    entry.szExeFile.lower(),
                )
                if not _kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
        cur = my_pid
        for _ in range(4):
            parent_pid, _exe = entries.get(cur, (0, ""))
            if not parent_pid or parent_pid not in entries:
                break
            _, parent_exe = entries[parent_pid]
            if "robodk" in parent_exe:
                return parent_pid
            cur = parent_pid
        return None
    finally:
        _kernel32.CloseHandle(snap)


def find_robodk_pid(port: int = 20500) -> Optional[int]:
    """Return the PID of the RoboDK process listening on ``port``, if found."""
    if not IS_WINDOWS:
        return None
    target_port = int(port)
    size = wintypes.DWORD(0)
    for _ in range(3):
        _iphlpapi.GetExtendedTcpTable(
            None, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0
        )
        if size.value <= 4:
            break
        buf = ctypes.create_string_buffer(size.value)
        ret = _iphlpapi.GetExtendedTcpTable(
            buf, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_LISTENER, 0
        )
        if ret == ERROR_INSUFFICIENT_BUFFER:
            continue
        if ret != 0:
            break
        count = wintypes.DWORD.from_buffer(buf).value
        max_rows = (len(buf) - 4) // ctypes.sizeof(_MIB_TCPROW_OWNER_PID)
        rows = (_MIB_TCPROW_OWNER_PID * min(count, max_rows)).from_buffer(buf, 4)
        for row in rows:
            local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
            if local_port == target_port and row.dwOwningPid > 0:
                return int(row.dwOwningPid)
        break
    return _find_parent_robodk_pid()


def is_pid_alive(pid: Optional[int]) -> bool:
    """Return True if ``pid`` is currently running on Windows."""
    if not pid or pid <= 0 or not IS_WINDOWS:
        return False
    handle = _kernel32.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        return _kernel32.WaitForSingleObject(handle, 0) == WAIT_TIMEOUT
    finally:
        _kernel32.CloseHandle(handle)


def get_foreground_pid() -> int:
    """Return the PID owning the current foreground window (0 if unavailable)."""
    if not IS_WINDOWS:
        return 0
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _get_window_title(hwnd: int) -> str:
    length = _user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def find_robodk_hwnd(pid: Optional[int] = None) -> Optional[int]:
    """Find the primary visible RoboDK window HWND (matching ``pid`` when given)."""
    if not IS_WINDOWS:
        return None

    candidates: list[tuple[int, int, int]] = []

    def _callback(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd):
            return True
        if _user32.GetWindow(hwnd, GW_OWNER):
            return True
        title = _get_window_title(hwnd)
        if not title:
            return True
        win_pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if pid is not None and int(win_pid.value) != int(pid):
            return True
        if pid is None and "robodk" not in title.lower():
            return True
        rect = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
        if area <= 0:
            return True
        title_score = 1 if "robodk" in title.lower() else 0
        candidates.append((title_score, area, int(hwnd)))
        return True

    proc = _WNDENUMPROC(_callback)
    _user32.EnumWindows(proc, 0)
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def attach_owner(qt_hwnd: int, owner_hwnd: int) -> bool:
    """Pair ``qt_hwnd`` to ``owner_hwnd`` via SetWindowLongPtrW(GWLP_HWNDPARENT)."""
    if not IS_WINDOWS or not qt_hwnd or not owner_hwnd or qt_hwnd == owner_hwnd:
        return False
    ctypes.set_last_error(0)
    if _IS_64BIT and hasattr(_user32, "SetWindowLongPtrW"):
        _user32.SetWindowLongPtrW(wintypes.HWND(qt_hwnd), GWLP_HWNDPARENT, _LONG_PTR(owner_hwnd))
    else:
        _user32.SetWindowLongW(wintypes.HWND(qt_hwnd), GWLP_HWNDPARENT, ctypes.c_long(owner_hwnd))
    return ctypes.get_last_error() == 0


def snap_to_right_edge(window, owner_hwnd: int, margin: int = 8) -> bool:
    """Snap a Qt window to the right edge of ``owner_hwnd`` clamped to screen bounds."""
    if not IS_WINDOWS or not owner_hwnd or window is None:
        return False
    if _user32.IsIconic(wintypes.HWND(owner_hwnd)):
        return False
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(wintypes.HWND(owner_hwnd), ctypes.byref(rect)):
        return False

    from PySide6 import QtCore, QtGui

    dpr = float(window.devicePixelRatio() or 1.0)
    if hasattr(_user32, "GetDpiForWindow"):
        owner_dpi = _user32.GetDpiForWindow(wintypes.HWND(owner_hwnd))
        if owner_dpi > 0:
            dpr = owner_dpi / 96.0

    owner_left = int(round(rect.left / dpr))
    owner_top = int(round(rect.top / dpr))
    owner_right = int(round(rect.right / dpr))
    owner_bottom = int(round(rect.bottom / dpr))
    owner_h = max(300, owner_bottom - owner_top)

    center = QtCore.QPoint((owner_left + owner_right) // 2, (owner_top + owner_bottom) // 2)
    screen = QtGui.QGuiApplication.screenAt(center) or QtGui.QGuiApplication.primaryScreen()
    if screen is None:
        return False
    avail = screen.availableGeometry()

    target_w = min(max(360, window.width() or 420), avail.width())
    target_h = min(max(420, owner_h - 48), avail.height())

    if avail.right() - owner_right >= target_w + margin:
        target_x = owner_right + 4
    else:
        target_x = owner_right - target_w - margin

    target_y = owner_top + 40
    target_x = max(avail.left(), min(target_x, max(avail.left(), avail.right() - target_w + 1)))
    target_y = max(avail.top(), min(target_y, max(avail.top(), avail.bottom() - target_h + 1)))

    window.setGeometry(target_x, target_y, target_w, target_h)
    return True
