import glob
import os
import shutil
import time
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException
from app.api.auth import get_current_user
from app.api.gpu import get_all_gpus_status
from app.core.systemd_mgr import SystemdManager

router = APIRouter(prefix="/api/system", tags=["System Hardware"])

_last_cpu_times = None
_last_cpu_check_time = 0.0
_cached_cpu_percent = 0.0

_last_net_bytes = None
_last_net_check_time = 0.0
_cached_net_rates = {"rx_kb_s": 0.0, "tx_kb_s": 0.0}

def read_cpu_percent() -> float:
    global _last_cpu_times, _last_cpu_check_time, _cached_cpu_percent
    now = time.time()
    if now - _last_cpu_check_time < 0.5:
        return _cached_cpu_percent

    try:
        with open("/proc/stat", "r") as f:
            first_line = f.readline()
        if first_line.startswith("cpu "):
            parts = [float(x) for x in first_line.split()[1:8]]
            # user, nice, system, idle, iowait, irq, softirq
            idle = parts[3] + parts[4]
            total = sum(parts)
            if _last_cpu_times is not None:
                last_idle, last_total = _last_cpu_times
                d_idle = idle - last_idle
                d_total = total - last_total
                if d_total > 0:
                    pct = round((1.0 - d_idle / d_total) * 100.0, 1)
                    _cached_cpu_percent = max(0.0, min(100.0, pct))
            _last_cpu_times = (idle, total)
            _last_cpu_check_time = now
            return _cached_cpu_percent
        raise RuntimeError("Invalid /proc/stat format")
    except Exception as e:
        raise RuntimeError(f"Failed to read CPU usage: {e}") from e

def read_cpu_temp() -> Optional[int]:
    """Read CPU temperature via hwmon (coretemp/k10temp) or thermal_zone"""
    for name_path in glob.glob("/sys/class/hwmon/hwmon*/name"):
        try:
            with open(name_path, "r") as f:
                name = f.read().strip()
            if name in ("coretemp", "k10temp", "cpu_thermal", "zenpower"):
                dir_path = os.path.dirname(name_path)
                temp_file = os.path.join(dir_path, "temp1_input")
                if os.path.exists(temp_file):
                    with open(temp_file, "r") as tf:
                        val = int(tf.read().strip())
                        return int(val / 1000)
        except Exception:
            continue

    for tz in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(tz, "r") as f:
                val = int(f.read().strip())
                if val > 1000:
                    val = int(val / 1000)
                if 10 < val < 115:
                    return val
        except Exception:
            continue
    return None

def read_cpu_info() -> Dict[str, Any]:
    cores = os.cpu_count() or 4
    model = "Host Processor"
    try:
        with open("/proc/cpuinfo", "r") as f:
            for line in f:
                if "model name" in line:
                    model = line.split(":", 1)[1].strip()
                    break
    except Exception:
        pass
    
    load_avg = [0.0, 0.0, 0.0]
    try:
        load_avg = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        pass

    return {
        "percent": read_cpu_percent(),
        "cores": cores,
        "model": model,
        "load_avg": load_avg,
        "temperature_celsius": read_cpu_temp()
    }

def read_ram_info() -> Dict[str, Any]:
    try:
        with open("/proc/meminfo", "r") as f:
            mem = {}
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    mem[k.strip()] = int(v.split()[0])
            total_mb = int(mem.get("MemTotal", 0) / 1024)
            avail_mb = int(mem.get("MemAvailable", mem.get("MemFree", 0)) / 1024)
            used_mb = max(0, total_mb - avail_mb)
            pct = round((used_mb / total_mb * 100.0), 1) if total_mb > 0 else 0.0
            return {
                "total_mb": total_mb,
                "used_mb": used_mb,
                "free_mb": avail_mb,
                "percent": pct
            }
    except Exception as e:
        raise RuntimeError(f"Failed to read RAM info: {e}") from e

def read_disk_info() -> Dict[str, Any]:
    path = "/opt" if os.path.exists("/opt") else "/"
    try:
        du = shutil.disk_usage(path)
        total_gb = round(du.total / (1024**3), 1)
        used_gb = round(du.used / (1024**3), 1)
        free_gb = round(du.free / (1024**3), 1)
        pct = round((du.used / du.total * 100.0), 1) if du.total > 0 else 0.0
        return {
            "path": path,
            "total_gb": total_gb,
            "used_gb": used_gb,
            "free_gb": free_gb,
            "percent": pct
        }
    except Exception as e:
        raise RuntimeError(f"Failed to read disk usage for '{path}': {e}") from e

def read_net_info() -> Dict[str, Any]:
    global _last_net_bytes, _last_net_check_time, _cached_net_rates
    now = time.time()
    tot_rx = 0
    tot_tx = 0
    try:
        with open("/proc/net/dev", "r") as f:
            for line in f.readlines()[2:]:
                if ":" in line:
                    iface, stats = line.split(":", 1)
                    iface = iface.strip()
                    if iface.startswith("lo"):
                        continue
                    fields = stats.split()
                    tot_rx += int(fields[0])
                    tot_tx += int(fields[8])
        
        if _last_net_bytes is not None and (now - _last_net_check_time) > 0.4:
            dt = now - _last_net_check_time
            last_rx, last_tx = _last_net_bytes
            rx_rate = round(max(0, (tot_rx - last_rx)) / (1024 * dt), 1)
            tx_rate = round(max(0, (tot_tx - last_tx)) / (1024 * dt), 1)
            _cached_net_rates = {"rx_kb_s": rx_rate, "tx_kb_s": tx_rate}
        
        _last_net_bytes = (tot_rx, tot_tx)
        _last_net_check_time = now
    except Exception as e:
        raise RuntimeError(f"Failed to read network stats: {e}") from e

    return {
        "rx_kb_s": _cached_net_rates["rx_kb_s"],
        "tx_kb_s": _cached_net_rates["tx_kb_s"],
        "total_rx_gb": round(tot_rx / (1024**3), 2),
        "total_tx_gb": round(tot_tx / (1024**3), 2)
    }

@router.get("/metrics")
async def get_system_metrics():
    try:
        gpu_list = await get_all_gpus_status()
        gpus_dicts = [g.model_dump() if hasattr(g, "model_dump") else g.dict() for g in gpu_list]
        primary_gpu = gpus_dicts[0] if gpus_dicts else {}
        return {
            "cpu": read_cpu_info(),
            "ram": read_ram_info(),
            "disk": read_disk_info(),
            "net": read_net_info(),
            "gpu": primary_gpu,
            "gpus": gpus_dicts
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"系统监控数据采集失败: {e}")

@router.post("/host/reboot")
async def reboot_host(user: dict = Depends(get_current_user)):
    """Trigger safe host-level reboot via systemd (Administrator required)"""
    try:
        res = await SystemdManager.execute_host_power("reboot", operator=user["username"])
        return {"status": "success", "message": "Host reboot scheduled successfully", "details": res}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/host/poweroff")
async def poweroff_host(user: dict = Depends(get_current_user)):
    """Trigger safe host-level shutdown via systemd (Administrator required)"""
    try:
        res = await SystemdManager.execute_host_power("poweroff", operator=user["username"])
        return {"status": "success", "message": "Host poweroff scheduled successfully", "details": res}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
