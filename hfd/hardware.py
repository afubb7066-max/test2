# -*- coding: utf-8 -*-
"""Hardware detection with manual overrides and a small detection cache."""

from __future__ import annotations

import os
import platform
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

GB = 1024 ** 3


@dataclass
class Gpu:
    name: str = "GPU"
    vram_gb: float = 0.0
    unified: bool = False


@dataclass
class Hardware:
    ram_total_gb: float = 0.0
    ram_free_gb: float = 0.0
    gpus: list = field(default_factory=list)

    @property
    def vram_gb(self) -> float:
        return round(sum(g.vram_gb for g in self.gpus if not g.unified), 2)

    @property
    def has_gpu(self) -> bool:
        return any(g.vram_gb > 0 for g in self.gpus)

    @property
    def unified_gb(self) -> float:
        return round(sum(g.vram_gb for g in self.gpus if g.unified), 2)

    @property
    def gpu_names(self) -> str:
        return ", ".join(f"{g.name} ({g.vram_gb:.1f}GB)" for g in self.gpus) or "-"


def _run_no_window(cmd, timeout: int = 10):
    """Run a helper without flashing a console window in a windowed EXE."""
    kwargs = dict(capture_output=True, text=True, timeout=timeout)
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(cmd, **kwargs)


def detect_ram_gb() -> float:
    try:
        import psutil
        return psutil.virtual_memory().total / GB
    except Exception:
        pass
    try:
        if sys.platform.startswith("win"):
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong),
                            ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            return st.ullTotalPhys / GB
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal"):
                        return int(line.split()[1]) * 1024 / GB
        if sys.platform == "darwin":
            out = _run_no_window(["sysctl", "-n", "hw.memsize"], timeout=5)
            return int(out.stdout.strip()) / GB
    except Exception:
        pass
    return 0.0


def detect_free_ram_gb() -> float:
    try:
        import psutil
        return psutil.virtual_memory().available / GB
    except Exception:
        total = detect_ram_gb()
        return total * 0.6 if total else 0.0


def _gpus_nvidia() -> list:
    out = []
    try:
        import pynvml
        pynvml.nvmlInit()
        try:
            for i in range(pynvml.nvmlDeviceGetCount()):
                h = pynvml.nvmlDeviceGetHandleByIndex(i)
                name = pynvml.nvmlDeviceGetName(h)
                if isinstance(name, bytes):
                    name = name.decode(errors="replace")
                mem = pynvml.nvmlDeviceGetMemoryInfo(h).total / GB
                if mem > 0:
                    out.append(Gpu(name=name, vram_gb=mem))
        finally:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
        if out:
            return out
    except Exception:
        pass
    try:
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           "System32", "nvidia-smi.exe")
        if not os.path.exists(exe):
            exe = "nvidia-smi"
        r = _run_no_window(
            [exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
        for line in r.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                mem = float(re.sub(r"[^0-9.]", "", parts[1]) or 0) / 1024.0
                if mem > 0:
                    out.append(Gpu(name=parts[0], vram_gb=mem))
        if out:
            return out
    except Exception:
        pass
    return []


def _gpus_amd() -> list:
    out = []
    try:
        r = _run_no_window(["rocm-smi", "--showmeminfo", "vram", "--csv"])
        per_gpu: dict = {}
        for line in r.stdout.splitlines():
            if "vram" not in line.lower():
                continue
            gpu = re.search(r"GPU\[?(\d+)\]?", line, re.IGNORECASE)
            mem = re.search(
                r"VRAM\s+Total\s+Memory\s*\(B\)\s*[:,]\s*([\d,]+)",
                line, re.IGNORECASE)
            if not mem:
                # Some rocm-smi versions use a different CSV column order.
                mem = re.search(r"VRAM[^\d]*([\d][\d,]*)", line, re.IGNORECASE)
            if gpu and mem:
                idx = int(gpu.group(1))
                value = int(mem.group(1).replace(",", ""))
                per_gpu[idx] = per_gpu.get(idx, 0) + value
        for idx, mem in per_gpu.items():
            gb = mem / GB
            if gb > 0:
                out.append(Gpu(name=f"AMD GPU {idx}", vram_gb=gb))
        if out:
            return out
    except Exception:
        pass
    return []


def _gpus_windows_registry() -> list:
    if not sys.platform.startswith("win"):
        return []
    out = []
    try:
        import winreg
        key_path = (r"SYSTEM\CurrentControlSet\Control\Class"
                    r"\{4d36e968-e325-11ce-bfc1-08002be10319}")
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as root:
            for i in range(500):
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                if not re.match(r"^0\d{3}$", sub):
                    continue
                try:
                    with winreg.OpenKey(root, sub) as k:
                        try:
                            name = winreg.QueryValueEx(k, "DriverDesc")[0]
                        except Exception:
                            continue
                        mem = 0
                        for value_name in ("HardwareInformation.qwMemorySize",
                                           "HardwareInformation.MemorySize"):
                            try:
                                mem = winreg.QueryValueEx(k, value_name)[0]
                                break
                            except Exception:
                                continue
                        # REG_BINARY values arrive as bytes, not an integer.
                        if isinstance(mem, (bytes, bytearray)):
                            mem = int.from_bytes(mem, "little")
                        try:
                            mem = float(mem or 0)
                        except (TypeError, ValueError):
                            continue
                        if 0 < mem / GB < 512:
                            out.append(Gpu(name=name, vram_gb=mem / GB))
                except Exception:
                    continue
    except Exception:
        pass
    return out


def _gpus_apple() -> list:
    if sys.platform != "darwin":
        return []
    try:
        total = detect_ram_gb()
        if total and platform.machine().lower() in ("arm64", "aarch64"):
            return [Gpu(name="Apple Silicon (unified memory)",
                        vram_gb=total, unified=True)]
    except Exception:
        pass
    return []


_DETECT_CACHE: Hardware | None = None
_DETECT_CACHE_AT = 0.0
_DETECT_LOCK = threading.Lock()
DETECT_CACHE_SECONDS = 20.0


def _clone_hw(hw: Hardware) -> Hardware:
    return Hardware(hw.ram_total_gb, hw.ram_free_gb, list(hw.gpus))


def clear_detect_cache() -> None:
    global _DETECT_CACHE, _DETECT_CACHE_AT
    with _DETECT_LOCK:
        _DETECT_CACHE = None
        _DETECT_CACHE_AT = 0.0


def detect() -> Hardware:
    global _DETECT_CACHE, _DETECT_CACHE_AT
    now = time.monotonic()
    with _DETECT_LOCK:
        if _DETECT_CACHE is not None and now - _DETECT_CACHE_AT < DETECT_CACHE_SECONDS:
            return _clone_hw(_DETECT_CACHE)
    hw = Hardware(ram_total_gb=round(detect_ram_gb(), 1),
                  ram_free_gb=round(detect_free_ram_gb(), 1))
    hw.gpus = _gpus_nvidia() or _gpus_amd() or _gpus_apple() or _gpus_windows_registry()
    with _DETECT_LOCK:
        _DETECT_CACHE = _clone_hw(hw)
        _DETECT_CACHE_AT = time.monotonic()
    return _clone_hw(hw)


def detect_with_overrides(cfg: dict) -> tuple:
    """Return a hardware snapshot with manual RAM/VRAM overrides applied."""
    detected = detect()
    # Also clone here so a caller-supplied/mock detect() cannot have its object
    # mutated by manual overrides.
    hw = Hardware(detected.ram_total_gb, detected.ram_free_gb, list(detected.gpus))
    note = ""
    if cfg.get("manual_ram_gb"):
        value = float(cfg["manual_ram_gb"])
        hw.ram_total_gb = value
        # fit.py calculates from free RAM, so changing only total is a no-op.
        hw.ram_free_gb = value
        note = "manual"
    if cfg.get("manual_vram_gb"):
        unified = any(g.unified for g in hw.gpus)
        hw.gpus = [Gpu(name="manual", vram_gb=float(cfg["manual_vram_gb"]),
                       unified=unified)]
        note = "manual"
    return hw, note
