"""Shared read-only constants and zero-delete verification utilities for agy-smart-compact release gates."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import datetime as _dt
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Any, Optional
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

TEST_RUNS_ROOT = REPO_ROOT / ".test-runs"
PLUGIN_ROOT = REPO_ROOT / "templates" / "plugins" / "agy-smart-compact"

def make_test_run_dir(test_name: str) -> Path:
    """Create an isolated, immutable run-stamped test directory without ever deleting files."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", test_name).strip("_") or "run"
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    unique = f"{safe}_{stamp}_{uuid.uuid4().hex[:8]}"
    run_dir = TEST_RUNS_ROOT / unique
    run_dir.mkdir(parents=True, exist_ok=False)
    return run_dir


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file in read-only mode."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def snapshot_tree(root: Path) -> dict[str, tuple[int, str]]:
    """Capture deterministic snapshot of relative paths -> (byte_len, sha256_or_DIR)."""
    if not root.exists():
        return {}
    snap: dict[str, tuple[int, str]] = {}
    for current_root, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        cur_path = Path(current_root)
        for d in dirnames:
            rel_d = (cur_path / d).relative_to(root).as_posix()
            snap[rel_d + "/"] = (-1, "DIR")
        for fn in filenames:
            fp = cur_path / fn
            rel_f = fp.relative_to(root).as_posix()
            st = fp.stat()
            snap[rel_f] = (st.st_size, sha256_file(fp))
    return snap


# --- Windows Win32 Memory & Directory Event Helpers ---

class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


if os.name == "nt":
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.ReadDirectoryChangesW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL
    _kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _kernel32.CancelIoEx.restype = wintypes.BOOL


def get_process_memory_bytes(pid: int) -> tuple[int, int]:
    """Return (working_set_bytes, peak_working_set_bytes) for a Windows PID."""
    if os.name != "nt":
        raise OSError("Process working set requires Windows")
    process_query_limited_info = 0x1000
    handle = _kernel32.OpenProcess(process_query_limited_info, False, pid)
    if not handle:
        raise OSError(f"OpenProcess failed for pid={pid}: err={ctypes.get_last_error()}")
    try:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        ok = _psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb)
        if not ok:
            raise OSError(
                f"GetProcessMemoryInfo failed for pid={pid}: err={ctypes.get_last_error()}"
            )
        return int(pmc.WorkingSetSize), int(pmc.PeakWorkingSetSize)
    finally:
        _kernel32.CloseHandle(handle)


class DirectoryChangeMonitor:
    """Real-time Windows ReadDirectoryChangesW monitor proving zero transient temp-file spills."""

    ACTION_NAMES = {
        1: "ADDED",
        2: "REMOVED",
        3: "MODIFIED",
        4: "RENAMED_OLD_NAME",
        5: "RENAMED_NEW_NAME",
    }

    def __init__(self, watch_dir: Path) -> None:
        self.watch_dir = watch_dir
        self.events: list[tuple[str, str]] = []
        self.error: Optional[str] = None
        self.overflowed: bool = False
        self.started: bool = False
        self._handle: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop = False

    @property
    def is_healthy(self) -> bool:
        return self.started and self.error is None and not self.overflowed

    def __enter__(self) -> "DirectoryChangeMonitor":
        file_list_directory = 0x0001
        share_all = 0x0001 | 0x0002 | 0x0004
        open_existing = 3
        file_flag_backup_semantics = 0x02000000
        handle = _kernel32.CreateFileW(
            str(self.watch_dir),
            file_list_directory,
            share_all,
            None,
            open_existing,
            file_flag_backup_semantics,
            None,
        )
        invalid = ctypes.c_void_p(-1).value
        if not handle or handle == invalid:
            raise OSError(
                f"CreateFileW failed on {self.watch_dir}: err={ctypes.get_last_error()}"
            )
        self._handle = handle
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        time.sleep(0.03)
        return self

    def _loop(self) -> None:
        notify_mask = 0x0001 | 0x0002 | 0x0004 | 0x0008 | 0x0010
        buf = ctypes.create_string_buffer(65536)
        returned = wintypes.DWORD(0)
        self.started = True
        self._ready.set()
        while not self._stop and self._handle is not None:
            ok = _kernel32.ReadDirectoryChangesW(
                self._handle,
                buf,
                len(buf),
                True,
                notify_mask,
                ctypes.byref(returned),
                None,
                None,
            )
            if not ok:
                err = ctypes.get_last_error()
                # Only treat 995 (ERROR_OPERATION_ABORTED) as benign AFTER __exit__ sets _stop=True
                if not self._stop:
                    self.error = f"ReadDirectoryChangesW terminated unexpectedly with WinError {err}"
                break
            nbytes = int(returned.value)
            if nbytes <= 0:
                if not self._stop:
                    self.overflowed = True
                continue
            raw = buf.raw[:nbytes]
            offset = 0
            while offset + 12 <= len(raw):
                next_entry = int.from_bytes(raw[offset : offset + 4], "little")
                action = int.from_bytes(raw[offset + 4 : offset + 8], "little")
                name_bytes = int.from_bytes(raw[offset + 8 : offset + 12], "little")
                name = raw[offset + 12 : offset + 12 + name_bytes].decode(
                    "utf-16-le", errors="replace"
                )
                self.events.append((self.ACTION_NAMES.get(action, str(action)), name))
                if next_entry == 0:
                    break
                offset += next_entry

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._stop = True
        if self._handle is not None:
            time.sleep(0.03)
            _kernel32.CancelIoEx(self._handle, None)
            if self._thread is not None:
                self._thread.join(timeout=2.0)
            _kernel32.CloseHandle(self._handle)
            self._handle = None


class McpStdioClient:
    """Line-delimited JSON-RPC 2.0 stdio client for testing the MCP recall server."""

    def __init__(
        self,
        command: list[str],
        cwd: Optional[Path] = None,
        env: Optional[dict[str, str]] = None,
        *,
        include_repo_pythonpath: bool = True,
    ) -> None:
        self.command = command
        self.cwd = cwd
        merged_env = os.environ.copy()
        merged_env["PYTHONUTF8"] = "1"
        merged_env["PYTHONIOENCODING"] = "utf-8"
        if include_repo_pythonpath:
            existing_pp = merged_env.get("PYTHONPATH", "")
            merged_env["PYTHONPATH"] = (
                f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)
            )
        else:
            merged_env.pop("PYTHONPATH", None)
        if env:
            merged_env.update(env)
        self.env = merged_env
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self._stdout_q: queue.Queue[Optional[bytes]] = queue.Queue()
        self._stderr_chunks: list[bytes] = []
        self._stdout_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._req_id = 0
        self.peak_rss_bytes = 0

    def start(self) -> "McpStdioClient":
        self.proc = subprocess.Popen(
            self.command,
            cwd=str(self.cwd) if self.cwd else None,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()
        return self

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for line in iter(self.proc.stdout.readline, b""):
            self._stdout_q.put(line)
        self._stdout_q.put(None)

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for chunk in iter(lambda: self.proc.stderr.read(4096), b""):
            self._stderr_chunks.append(chunk)

    def sample_memory(self) -> tuple[int, int]:
        assert self.proc is not None
        rss, peak = get_process_memory_bytes(self.proc.pid)
        if peak > self.peak_rss_bytes:
            self.peak_rss_bytes = peak
        return rss, peak

    def send_raw(self, payload: dict[str, Any]) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(encoded)
        self.proc.stdin.flush()

    def notify(self, method: str, params: Optional[dict[str, Any]] = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(msg)

    def request(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        self._req_id += 1
        req_id = self._req_id
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(msg)
        deadline = time.perf_counter() + timeout
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting for JSON-RPC response id={req_id} ({method}). "
                    f"stderr={self.stderr_text()}"
                )
            line = self._stdout_q.get(timeout=remaining)
            if line is None:
                raise EOFError(
                    f"MCP server closed stdout before replying to id={req_id} ({method}). "
                    f"stderr={self.stderr_text()}"
                )
            stripped = line.strip()
            if not stripped:
                continue
            resp = json.loads(stripped.decode("utf-8"))
            if resp.get("id") == req_id:
                try:
                    self.sample_memory()
                except OSError:
                    pass
                return resp

    def call_tool(
        self, name: str, arguments: dict[str, Any], timeout: float = 15.0
    ) -> dict[str, Any]:
        resp = self.request(
            "tools/call", {"name": name, "arguments": arguments}, timeout=timeout
        )
        if "error" in resp:
            return {
                "isError": True,
                "rpcError": resp["error"],
                "content": [
                    {"type": "text", "text": json.dumps(resp["error"], ensure_ascii=False)}
                ],
            }
        return resp["result"]

    def stderr_text(self) -> str:
        return b"".join(self._stderr_chunks).decode("utf-8", errors="replace")

    def close(self, timeout: float = 5.0) -> int:
        if self.proc is None:
            return 0
        try:
            self.sample_memory()
        except OSError:
            pass
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            rc = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            rc = self.proc.wait(timeout=2.0)
        if self._stdout_thread is not None:
            self._stdout_thread.join(timeout=1.0)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
        if self.proc.stdout and not self.proc.stdout.closed:
            self.proc.stdout.close()
        if self.proc.stderr and not self.proc.stderr.closed:
            self.proc.stderr.close()
        self.proc = None
        return rc

    def __enter__(self) -> "McpStdioClient":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
