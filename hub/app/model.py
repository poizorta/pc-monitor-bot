"""
Структуры снимка состояния ПК и функции форматирования/анализа порогов —
используются на стороне hub, чтобы показывать данные, присланные агентом,
и проверять их на превышение порогов.

Это намеренно урезанная копия структур из agent/sensors.py (без самого
чтения датчиков — hub ничего не измеряет сам, только принимает готовые
снимки по сети), чтобы hub не тянул зависимость от psutil и мог работать
на машине, где сам мониторинг физически не нужен.
"""

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class CpuInfo:
    percent: float
    per_core: List[float]
    freq_mhz: Optional[float]
    temp_c: Optional[float]
    core_count_physical: Optional[int]
    core_count_logical: Optional[int]


@dataclass
class GpuInfo:
    name: str
    load_percent: Optional[float]
    mem_used_mb: Optional[float]
    mem_total_mb: Optional[float]
    temp_c: Optional[float]
    fan_percent: Optional[float]


@dataclass
class RamInfo:
    percent: float
    used_gb: float
    total_gb: float


@dataclass
class DiskInfo:
    mountpoint: str
    percent: float
    used_gb: float
    total_gb: float
    free_gb: float
    temp_c: Optional[float] = None


@dataclass
class NetInfo:
    sent_mb_s: float
    recv_mb_s: float
    total_sent_gb: float
    total_recv_gb: float


@dataclass
class Snapshot:
    hostname: str
    os_name: str
    uptime_seconds: float
    cpu: CpuInfo
    ram: RamInfo
    gpus: List[GpuInfo] = field(default_factory=list)
    disks: List[DiskInfo] = field(default_factory=list)
    net: Optional[NetInfo] = None
    taken_at: float = 0.0


def snapshot_from_dict(data: dict) -> Snapshot:
    cpu = CpuInfo(**data["cpu"])
    ram = RamInfo(**data["ram"])
    gpus = [GpuInfo(**g) for g in data.get("gpus", [])]
    disks = [DiskInfo(**d) for d in data.get("disks", [])]
    net = NetInfo(**data["net"]) if data.get("net") else None
    return Snapshot(
        hostname=data["hostname"],
        os_name=data["os_name"],
        uptime_seconds=data["uptime_seconds"],
        cpu=cpu,
        ram=ram,
        gpus=gpus,
        disks=disks,
        net=net,
        taken_at=data.get("taken_at", 0.0),
    )


def alert_metrics(snap: Snapshot) -> dict:
    gpu_temps = [g.temp_c for g in snap.gpus if g.temp_c is not None]
    gpu_loads = [g.load_percent for g in snap.gpus if g.load_percent is not None]
    disk_free_percents = [100 - d.percent for d in snap.disks]
    return {
        "cpu_temp": snap.cpu.temp_c,
        "cpu_percent": snap.cpu.percent,
        "gpu_temp": max(gpu_temps) if gpu_temps else None,
        "gpu_percent": max(gpu_loads) if gpu_loads else None,
        "ram_percent": snap.ram.percent,
        "disk_free_percent_min": min(disk_free_percents) if disk_free_percents else None,
    }


def format_uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, _ = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days} д")
    if hours or days:
        parts.append(f"{hours} ч")
    parts.append(f"{minutes} мин")
    return " ".join(parts)


def format_snapshot_text(snap: Snapshot) -> str:
    lines = [
        f"🖥 {snap.hostname} — {snap.os_name}",
        f"⏱ Аптайм: {format_uptime(snap.uptime_seconds)}",
        "",
    ]

    cpu = snap.cpu
    temp_str = f", {cpu.temp_c:.0f}°C" if cpu.temp_c is not None else ", температура н/д"
    cores_str = ""
    if cpu.core_count_physical and cpu.core_count_logical:
        cores_str = f" ({cpu.core_count_physical} ядер / {cpu.core_count_logical} потоков)"
    lines.append(f"⚙️ CPU: {cpu.percent:.0f}%{temp_str}{cores_str}")

    if snap.gpus:
        for gpu in snap.gpus:
            temp_str = f", {gpu.temp_c:.0f}°C" if gpu.temp_c is not None else ""
            mem_str = (
                f", {gpu.mem_used_mb:.0f}/{gpu.mem_total_mb:.0f} МБ"
                if gpu.mem_used_mb is not None and gpu.mem_total_mb is not None
                else ""
            )
            load_str = f"{gpu.load_percent:.0f}%" if gpu.load_percent is not None else "н/д"
            lines.append(f"🎮 GPU ({gpu.name}): {load_str}{temp_str}{mem_str}")
    else:
        lines.append("🎮 GPU: не обнаружен (нужны видеокарта NVIDIA и nvidia-smi)")

    ram = snap.ram
    lines.append(f"🧠 RAM: {ram.percent:.0f}% ({ram.used_gb:.1f}/{ram.total_gb:.1f} ГБ)")

    for disk in snap.disks:
        temp_str = f", {disk.temp_c:.0f}°C" if disk.temp_c is not None else ""
        lines.append(
            f"💾 Диск {disk.mountpoint}: {disk.percent:.0f}% занято "
            f"({disk.free_gb:.1f} ГБ свободно из {disk.total_gb:.1f} ГБ){temp_str}"
        )

    if snap.net:
        net = snap.net
        lines.append(
            f"🌐 Сеть: ↓{net.recv_mb_s:.2f} МБ/с ↑{net.sent_mb_s:.2f} МБ/с "
            f"(всего: ↓{net.total_recv_gb:.1f} ГБ ↑{net.total_sent_gb:.1f} ГБ)"
        )

    return "\n".join(lines)
