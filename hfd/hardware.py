# -*- coding: utf-8 -*-
"""
Hardware detection (fix #16): every vendor, not only NVIDIA.

  NVIDIA:      pynvml -> nvidia-smi fallback
  AMD:         rocm-smi
  any GPU:     Windows registry (HardwareInformation.qwMemorySize, incl. Intel iGPU)
  Apple M*     unified memory (total RAM counts as VRAM)
  RAM:         psutil (total + available/free)

Manual overrides from settings always win.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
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
            out = subprocess.run(["sysctl", "-n", "hw.memsize"],
                                 capture_output=True, text=True, timeout=5)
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
        for i in range(pynvml.nvmlDeviceGetCount()):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            name = pynvml.nvmlDeviceGetName(h)
            if isinstance(name, bytes):
                name = name.decode(errors="replace")
            mem = pynvml.nvmlDeviceGetMemoryInfo(h).total / GB
            if mem > 0:
                out.append(Gpu(name=name, vram_gb=mem))
        pynvml.nvmlShutdown()
        if out:
            return out
    except Exception:
        pass
    try:
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           "System32", "nvidia-smi.exe")
        if not os.path.exists(exe):
            exe = "nvidia-smi"
        r = subprocess.run(
            [exe, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10)
        for line in r.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                mem = float(re.sub(r"[^0-9.]", "", parts[1])) / 1024.0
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
        r = subprocess.run(["rocm-smi", "--showmeminfo", "vram", "--csv"],
                           capture_output=True, text=True, timeout=10)
        per_gpu: dict = {}
        for line in r.stdout.splitlines():
            m = re.search(r"GPU\[(\d+)\].*?VRAM Total Memory \(B\)\s*[:,]\s*(\d+)",
                          line, re.IGNORECASE)
            if m:
                idx = int(m.group(1))
                per_gpu[idx] = per_gpu.get(idx, 0) + int(m.group(2))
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
    """Any display adapter incl. AMD/Intel/unknown vendors (fixes pynvml gap)."""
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
                        name = ""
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
                        if mem and 0 < mem / GB < 512:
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
        if total and os.uname().machine == "arm64":
            return [Gpu(name="Apple Silicon (unified memory)",
                        vram_gb=total, unified=True)]
    except Exception:
        pass
    return []


def detect() -> Hardware:
    hw = Hardware(ram_total_gb=round(detect_ram_gb(), 1),
                  ram_free_gb=round(detect_free_ram_gb(), 1))
    hw.gpus = _gpus_nvidia() or _gpus_amd() or _gpus_apple() or _gpus_windows_registry()
    return hw


def detect_with_overrides(cfg: dict) -> tuple:
    """Returns (Hardware, note_str). Manual settings override detection."""
    hw = detect()
    note = ""
    if cfg.get("manual_ram_gb"):
        hw.ram_total_gb = float(cfg["manual_ram_gb"])
        note = "manual"
    if cfg.get("manual_vram_gb"):
        hw.gpus = [Gpu(name="manual", vram_gb=float(cfg["manual_vram_gb"]))]
        note = "manual"
    return hw, note
