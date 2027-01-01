import ctypes
import os
import re
import subprocess
import sys
from pathlib import Path

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
JOB_OBJECT_TERMINATE = 0x0008
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_SAFE_JOB_PART = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
_K32 = None
_CURRENT_JOB_HANDLE = None
_CURRENT_JOB_NAME = None


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_ulong),
        ("dwHighDateTime", ctypes.c_ulong),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_ulong),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_ulong),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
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


def _kernel32():
    global _K32
    if _K32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.GetProcessTimes.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ]
        k32.GetProcessTimes.restype = ctypes.c_int
        k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k32.TerminateProcess.restype = ctypes.c_int
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        k32.OpenJobObjectW.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_wchar_p]
        k32.OpenJobObjectW.restype = ctypes.c_void_p
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = ctypes.c_int
        k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k32.TerminateJobObject.restype = ctypes.c_int
        k32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
        ]
        k32.SetInformationJobObject.restype = ctypes.c_int
        _K32 = k32
    return _K32


def _normalize_pid(pid):
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _win_token_from_handle(handle, k32=None):
    k32 = k32 or _kernel32()
    creation = _FILETIME()
    exit_time = _FILETIME()
    kernel_time = _FILETIME()
    user_time = _FILETIME()
    ok = k32.GetProcessTimes(
        handle, ctypes.byref(creation), ctypes.byref(exit_time),
        ctypes.byref(kernel_time), ctypes.byref(user_time),
    )
    if not ok:
        return None
    value = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    return str(value)


def _win_alive_from_handle(handle, k32=None):
    k32 = k32 or _kernel32()
    code = ctypes.c_ulong()
    ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
    return bool(ok) and code.value == STILL_ACTIVE


def pid_alive(pid):
    pid = _normalize_pid(pid)
    if not pid:
        return False
    try:
        if os.name == "nt":
            k32 = _kernel32()
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                return _win_alive_from_handle(handle, k32)
            finally:
                k32.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def process_start_token(pid):
    pid = _normalize_pid(pid)
    if not pid:
        return None
    if os.name == "nt":
        try:
            k32 = _kernel32()
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                return _win_token_from_handle(handle, k32)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            close = raw.rfind(")")
            if close < 0:
                return None
            fields = raw[close + 1:].strip().split()
            if len(fields) < 20:
                return None
            return fields[19]
        except Exception:
            return None
    return None


def process_alive_token(pid, token):
    if not pid_alive(pid):
        return False
    if not token:
        return True
    current = process_start_token(pid)
    return current is not None and str(current) == str(token)


def process_alive_verified(pid, token):
    if not token:
        return False
    return process_alive_token(pid, token)


def worker_job_name(task_id, turn_id):
    if not task_id or not turn_id:
        return None
    task_part = str(task_id)
    turn_part = str(turn_id)
    if not (_SAFE_JOB_PART.fullmatch(task_part) and _SAFE_JOB_PART.fullmatch(turn_part)):
        return None
    return f"Local\\orch_w_{task_part}_{turn_part}"


def _set_kill_on_close(handle):
    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32 = _kernel32()
    return bool(k32.SetInformationJobObject(
        handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info), ctypes.sizeof(info),
    ))


def create_job_for_current_process(name):
    global _CURRENT_JOB_HANDLE, _CURRENT_JOB_NAME
    if os.name != "nt" or not name:
        return False
    try:
        k32 = _kernel32()
        handle = k32.CreateJobObjectW(None, str(name))
        if not handle:
            return False
        if not _set_kill_on_close(handle):
            k32.CloseHandle(handle)
            return False
        if not k32.AssignProcessToJobObject(handle, k32.GetCurrentProcess()):
            k32.CloseHandle(handle)
            return False
        if _CURRENT_JOB_HANDLE:
            k32.CloseHandle(_CURRENT_JOB_HANDLE)
        _CURRENT_JOB_HANDLE = handle
        _CURRENT_JOB_NAME = str(name)
        return True
    except Exception:
        return False


def open_job(name):
    if os.name != "nt" or not name:
        return None
    try:
        handle = _kernel32().OpenJobObjectW(JOB_OBJECT_TERMINATE, False, str(name))
        return handle or None
    except Exception:
        return None


def job_exists(name):
    if os.name != "nt" or not name:
        return False
    handle = open_job(name)
    if not handle:
        return False
    try:
        return True
    finally:
        try:
            _kernel32().CloseHandle(handle)
        except Exception:
            pass


def terminate_job(name, exit_code=1):
    handle = open_job(name)
    if not handle:
        return False
    try:
        return bool(_kernel32().TerminateJobObject(handle, int(exit_code)))
    except Exception:
        return False
    finally:
        try:
            _kernel32().CloseHandle(handle)
        except Exception:
            pass


def close_job():
    global _CURRENT_JOB_HANDLE
    if os.name != "nt" or not _CURRENT_JOB_HANDLE:
        return False
    try:
        ok = bool(_kernel32().CloseHandle(_CURRENT_JOB_HANDLE))
    except Exception:
        ok = False
    _CURRENT_JOB_HANDLE = None
    return ok


def terminate_process_token(pid, token):
    pid = _normalize_pid(pid)
    if not pid or not token:
        return False
    if os.name == "nt":
        try:
            k32 = _kernel32()
            handle = k32.OpenProcess(
                PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid,
            )
            if not handle:
                return False
            try:
                current = _win_token_from_handle(handle, k32)
                if current is None or current != str(token):
                    return False
                return bool(k32.TerminateProcess(handle, 1))
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    current = process_start_token(pid)
    if current is None or current != str(token):
        return False
    try:
        os.kill(pid, 9)
        return True
    except Exception:
        return False


def terminate_process_tree_token(pid, token):
    """Terminate a verified process and descendants, with a token-safe fallback."""
    pid = _normalize_pid(pid)
    if not pid or not token or not process_alive_token(pid, token):
        return False
    if os.name != "nt":
        return terminate_process_token(pid, token)
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    taskkill = os.path.join(system_root, "System32", "taskkill.exe")
    if not os.path.isfile(taskkill):
        fallback_root = os.environ.get("SystemRoot")
        if fallback_root:
            taskkill = os.path.join(fallback_root, "System32", "taskkill.exe")
    try:
        if os.path.isfile(taskkill):
            proc = subprocess.run(
                [taskkill, "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0:
                return True
    except Exception:
        pass
    return terminate_process_token(pid, token)


def kill_tree(pid, token=None, job_name=None):
    pid = _normalize_pid(pid)
    if not pid or pid == os.getpid():
        return False
    if os.name == "nt" and job_name and terminate_job(job_name):
        return True
    if token:
        if terminate_process_tree_token(pid, token):
            return True
        return terminate_process_token(pid, token)
    return False


def terminate_worker(task_id, turn_id, worker_pid, worker_token):
    if not worker_pid:
        return False
    job_name = worker_job_name(task_id, turn_id)
    if job_name and terminate_job(job_name):
        return True
    if worker_token:
        if terminate_process_tree_token(worker_pid, worker_token):
            return True
        return terminate_process_token(worker_pid, worker_token)
    return False


def terminate_owned(proc, token, job_handle=None):
    if proc is None:
        return False
    if job_handle and terminate_job_handle(job_handle):
        return True
    if token and terminate_process_tree_token(proc.pid, token):
        return True
    if proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
    return False


def create_anonymous_job():
    if os.name != "nt":
        return None
    try:
        k32 = _kernel32()
        handle = k32.CreateJobObjectW(None, None)
        if not handle:
            return None
        if not _set_kill_on_close(handle):
            k32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        return None


def assign_pid_to_job(job_handle, pid):
    if os.name != "nt" or not job_handle:
        return False
    pid = _normalize_pid(pid)
    if not pid:
        return False
    try:
        k32 = _kernel32()
        handle = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
        if not handle:
            return False
        try:
            return bool(k32.AssignProcessToJobObject(job_handle, handle))
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return False


def terminate_job_handle(job_handle, exit_code=1):
    if os.name != "nt" or not job_handle:
        return False
    try:
        return bool(_kernel32().TerminateJobObject(job_handle, int(exit_code)))
    except Exception:
        return False


def close_job_handle(job_handle):
    if os.name != "nt" or not job_handle:
        return False
    try:
        return bool(_kernel32().CloseHandle(job_handle))
    except Exception:
        return False


def close_process_handles(proc):
    if proc is None:
        return
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, name, None)
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
    handle = getattr(proc, "_handle", None)
    if handle is not None and proc.returncode is not None:
        try:
            handle.Close()
        except Exception:
            pass
        try:
            proc._handle = None
        except Exception:
            pass
