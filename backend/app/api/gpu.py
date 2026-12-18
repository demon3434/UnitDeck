import asyncio
import glob
import os
import shutil
from typing import Dict, List, Optional
from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api/gpu", tags=["GPU"])

NVIDIA_SMI_BIN = os.getenv("NVIDIA_SMI_PATH", shutil.which("nvidia-smi") or "/usr/bin/nvidia-smi")

class GpuProcess(BaseModel):
    pid: int
    process_name: str
    used_memory_mb: int

class GpuInfo(BaseModel):
    available: bool
    name: str = "GPU"
    driver_version: str = "Kernel Driver"
    cuda_version: str = "N/A"
    total_memory_mb: int = 0
    used_memory_mb: int = 0
    free_memory_mb: int = 0
    memory_percent: float = 0.0
    gpu_utilization_percent: int = 0
    temperature_celsius: int = 0
    power_watts: Optional[float] = None
    processes: List[GpuProcess] = []
    error: Optional[str] = None

def read_all_amdgpu_sysfs() -> List[GpuInfo]:
    """Native Linux sysfs probe for all AMD Radeon GPUs"""
    drm_cards = sorted(glob.glob("/sys/class/drm/card*/device/mem_info_vram_total"))
    if not drm_cards:
        return []

    gpus: List[GpuInfo] = []
    for idx, card_total_path in enumerate(drm_cards):
        dev_dir = os.path.dirname(card_total_path)
        card_name = os.path.basename(os.path.dirname(dev_dir))
        try:
            with open(card_total_path, "r") as f:
                total_bytes = int(f.read().strip())
            with open(os.path.join(dev_dir, "mem_info_vram_used"), "r") as f:
                used_bytes = int(f.read().strip())

            busy_pct = 0
            busy_path = os.path.join(dev_dir, "gpu_busy_percent")
            if os.path.exists(busy_path):
                with open(busy_path, "r") as f:
                    busy_pct = int(f.read().strip())

            temp_c = 0
            temp_paths = glob.glob(os.path.join(dev_dir, "hwmon", "hwmon*", "temp1_input"))
            if temp_paths:
                with open(temp_paths[0], "r") as f:
                    temp_c = int(int(f.read().strip()) / 1000)

            total_mb = int(total_bytes / (1024 * 1024))
            used_mb = int(used_bytes / (1024 * 1024))
            free_mb = max(0, total_mb - used_mb)
            pct = round((used_mb / total_mb * 100), 1) if total_mb > 0 else 0.0

            label = f"AMD Radeon GPU ({card_name})" if len(drm_cards) > 1 else "AMD Radeon GPU"
            gpus.append(GpuInfo(
                available=True,
                name=label,
                driver_version="amdgpu (Kernel)",
                cuda_version="ROCm/Sysfs",
                total_memory_mb=total_mb,
                used_memory_mb=used_mb,
                free_memory_mb=free_mb,
                memory_percent=pct,
                gpu_utilization_percent=busy_pct,
                temperature_celsius=temp_c,
                power_watts=None,
                processes=[]
            ))
        except Exception as e:
            gpus.append(GpuInfo(
                available=False,
                name=f"AMD Radeon GPU ({card_name})",
                driver_version="amdgpu (Kernel)",
                cuda_version="ROCm/Sysfs",
                error=f"读取 AMD GPU ({card_name}) 信息失败: {e}"
            ))
    return gpus

async def get_all_gpus_status() -> List[GpuInfo]:
    """Retrieve telemetry for all detected GPUs (AMD sysfs & NVIDIA smi)"""
    gpus: List[GpuInfo] = []

    # 1. Probe AMD sysfs GPUs
    gpus.extend(read_all_amdgpu_sysfs())

    # 2. Probe NVIDIA GPUs
    if NVIDIA_SMI_BIN and os.path.exists(NVIDIA_SMI_BIN):
        try:
            query_fields = "name,driver_version,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu,power.draw"
            cmd = [NVIDIA_SMI_BIN, f"--query-gpu={query_fields}", "--format=csv,noheader,nounits"]
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                err_msg = stderr.decode("utf-8", errors="ignore").strip() or f"exit code {proc.returncode}"
                gpus.append(GpuInfo(available=False, name="NVIDIA GPU", error=f"nvidia-smi 执行失败: {err_msg}"))
            else:
                lines = [ln.strip() for ln in stdout.decode("utf-8", errors="ignore").splitlines() if ln.strip()]
                for idx, line in enumerate(lines):
                    parts = [p.strip() for p in line.split(",")]
                    total = int(float(parts[2]))
                    used = int(float(parts[3]))
                    free = int(float(parts[4]))
                    util = int(float(parts[5])) if parts[5].replace('.', '', 1).isdigit() else 0
                    temp = int(float(parts[6])) if parts[6].replace('.', '', 1).isdigit() else 0
                    power = float(parts[7]) if len(parts) > 7 and parts[7].replace('.', '', 1).isdigit() else None
                    pct = round((used / total * 100), 1) if total > 0 else 0.0
                    name = f"{parts[0]} (#{idx})" if len(lines) > 1 else parts[0]
                    gpus.append(GpuInfo(
                        available=True,
                        name=name,
                        driver_version=parts[1],
                        cuda_version="Detected",
                        total_memory_mb=total,
                        used_memory_mb=used,
                        free_memory_mb=free,
                        memory_percent=pct,
                        gpu_utilization_percent=util,
                        temperature_celsius=temp,
                        power_watts=power
                    ))
        except Exception as e:
            gpus.append(GpuInfo(available=False, name="NVIDIA GPU", error=f"读取 NVIDIA GPU 信息失败: {e}"))

    if not gpus:
        gpus.append(GpuInfo(
            available=False,
            name="No GPU Detected",
            driver_version="N/A",
            cuda_version="N/A",
        ))
    return gpus

@router.get("/list", response_model=List[GpuInfo])
async def get_gpu_list():
    """Retrieve telemetry for all detected GPUs"""
    return await get_all_gpus_status()

@router.get("/status", response_model=GpuInfo)
async def get_gpu_status():
    """Retrieve primary GPU VRAM and statistics (Supports AMD sysfs & NVIDIA smi)"""
    gpus = await get_all_gpus_status()
    return gpus[0]
