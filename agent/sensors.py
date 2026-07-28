"""
Кроссплатформенный движок чтения состояния комплектующих ПК.

Работает и как самостоятельное консольное приложение:
    python sensors.py
(печатает текущий снимок состояния железа в консоль),
и как движок данных для агента (agent.py), который периодически снимает
показатели и отправляет их на центральный узел (hub/), откуда их читает
Telegram-бот — в том числе для /status и для фоновой проверки порогов.

Источники данных и их ограничения:
  * CPU — загрузка и частота через psutil (везде). Температура: на Linux —
    psutil.sensors_temperatures() (нужен lm-sensors); на Windows psutil
    температуры не отдаёт вообще — используется WMI-неймспейс
    LibreHardwareMonitor/OpenHardwareMonitor, если один из них запущен.
  * GPU — поддерживаются NVIDIA, AMD и Intel:
      - NVIDIA (Windows/Linux) — через `nvidia-smi` (ставится с драйвером).
      - AMD на Linux — напрямую из sysfs (драйвер amdgpu уже в ядре,
        дополнительных утилит не требуется): загрузка, память, температура.
      - Intel на Linux — обнаруживается через sysfs (название карты), но
        загрузка и температура сейчас не читаются (штатно нужен
        intel_gpu_top с правами root, а его вывод слишком нестабилен
        между версиями, чтобы разбирать надёжно).
      - AMD/Intel на Windows (и NVIDIA как запасной вариант, если
        nvidia-smi недоступен) — через тот же WMI-неймспейс
        LibreHardwareMonitor/OpenHardwareMonitor, что и для температуры CPU.
  * RAM — psutil.virtual_memory() (везде).
  * Диски — место через psutil.disk_usage() (везде). Температура — через
    `smartctl`, если он установлен и запущен с достаточными правами;
    иначе н/д.
  * Сеть — psutil.net_io_counters(), скорость считается по дельте за
    интервал снимка.
  * Аптайм — psutil.boot_time().

Любой недоступный датчик возвращает None, а не бросает исключение — чтобы
на разном железе/ОС приложение не падало, а просто показывало «н/д».
"""

import dataclasses
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import List, Optional

import psutil

# card0, card1, ... в /sys/class/drm — сами GPU-устройства (в отличие от
# card0-DP-1 и подобных, которые описывают видеовыходы, а не карту).
_CARD_DIR_RE = re.compile(r"^card\d+$")


# ---------------------------------------------------------------------------
# Структуры данных
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Вспомогательные функции чтения отдельных датчиков
# ---------------------------------------------------------------------------

def _to_float(value) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f


def _read_cpu_temp() -> Optional[float]:
    temps = {}
    try:
        temps = psutil.sensors_temperatures()  # не реализовано на Windows
    except (AttributeError, NotImplementedError, Exception):
        temps = {}

    if not temps:
        return _read_cpu_temp_windows()

    for chip_name in ("coretemp", "k10temp", "cpu_thermal", "acpitz", "zenpower"):
        entries = temps.get(chip_name)
        if entries:
            valid = [e.current for e in entries if e.current is not None]
            if valid:
                return round(sum(valid) / len(valid), 1)

    # ни один из известных чипов не нашёлся — берём первый датчик с данными
    for entries in temps.values():
        valid = [e.current for e in entries if e.current is not None]
        if valid:
            return round(sum(valid) / len(valid), 1)
    return None


def _read_cpu_temp_windows() -> Optional[float]:
    if platform.system() != "Windows":
        return None
    try:
        import wmi  # type: ignore
    except ImportError:
        return None

    for namespace in ("root\\LibreHardwareMonitor", "root\\OpenHardwareMonitor"):
        try:
            w = wmi.WMI(namespace=namespace)
            sensors = w.Sensor()
        except Exception:
            continue
        temps = [
            s.Value
            for s in sensors
            if getattr(s, "SensorType", "") == "Temperature" and "CPU" in (s.Name or "")
        ]
        if temps:
            return round(sum(temps) / len(temps), 1)
    return None


def _read_gpus_nvidia() -> List[GpuInfo]:
    if shutil.which("nvidia-smi") is None:
        return []

    query = "name,utilization.gpu,memory.used,memory.total,temperature.gpu,fan.speed"
    try:
        result = subprocess.run(
            ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []

    gpus = []
    for line in result.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 6:
            continue
        name, load, mem_used, mem_total, temp, fan = parts
        gpus.append(
            GpuInfo(
                name=name,
                load_percent=_to_float(load),
                mem_used_mb=_to_float(mem_used),
                mem_total_mb=_to_float(mem_total),
                temp_c=_to_float(temp),
                fan_percent=_to_float(fan),
            )
        )
    return gpus


def _read_text_file(path: str) -> Optional[str]:
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except (OSError, ValueError):
        return None


def _pci_slot_from_device_dir(device_dir: str) -> Optional[str]:
    """/sys/class/drm/cardN/device — симлинк на .../0000:03:00.0. Достаём
    PCI-адрес из него, чтобы потом по возможности спросить у lspci
    человекочитаемое название карты."""
    try:
        real = os.path.realpath(device_dir)
    except OSError:
        return None
    return os.path.basename(real) or None


def _lspci_name_for_slot(slot: Optional[str]) -> Optional[str]:
    if not slot or shutil.which("lspci") is None:
        return None
    try:
        result = subprocess.run(["lspci", "-s", slot], capture_output=True, text=True, timeout=3)
    except Exception:
        return None
    if result.returncode != 0:
        return None
    line = result.stdout.strip()
    if not line:
        return None
    # формат строки: "03:00.0 VGA compatible controller: AMD/ATI ... [1002:XXXX]"
    return line.split(":", 2)[-1].strip() if ":" in line else line


def _read_amd_hwmon_temp(device_dir: str) -> Optional[float]:
    hwmon_root = os.path.join(device_dir, "hwmon")
    if not os.path.isdir(hwmon_root):
        return None
    try:
        subdirs = sorted(os.listdir(hwmon_root))
    except OSError:
        return None
    for sub in subdirs:
        value = _to_float(_read_text_file(os.path.join(hwmon_root, sub, "temp1_input")))
        if value is not None:
            return round(value / 1000.0, 1)  # millidegrees -> °C
    return None


def _read_gpus_amd_linux(drm_path: str = "/sys/class/drm") -> List[GpuInfo]:
    """AMD GPU на Linux читаются напрямую из sysfs — драйвер amdgpu уже
    в ядре, дополнительных утилит не требуется. drm_path вынесен
    параметром для юнит-тестов (в реальной работе всегда /sys/class/drm)."""
    if not os.path.isdir(drm_path):
        return []

    gpus = []
    try:
        entries = sorted(os.listdir(drm_path))
    except OSError:
        return []

    for entry in entries:
        if not _CARD_DIR_RE.match(entry):
            continue
        device_dir = os.path.join(drm_path, entry, "device")
        vendor = _read_text_file(os.path.join(device_dir, "vendor"))
        if vendor != "0x1002":  # PCI vendor ID видеокарт AMD/ATI
            continue

        slot = _pci_slot_from_device_dir(device_dir)
        name = _lspci_name_for_slot(slot) or "AMD GPU"

        load = _to_float(_read_text_file(os.path.join(device_dir, "gpu_busy_percent")))
        mem_used_bytes = _to_float(_read_text_file(os.path.join(device_dir, "mem_info_vram_used")))
        mem_total_bytes = _to_float(_read_text_file(os.path.join(device_dir, "mem_info_vram_total")))

        gpus.append(
            GpuInfo(
                name=name,
                load_percent=load,
                mem_used_mb=round(mem_used_bytes / 1024 ** 2, 1) if mem_used_bytes is not None else None,
                mem_total_mb=round(mem_total_bytes / 1024 ** 2, 1) if mem_total_bytes is not None else None,
                temp_c=_read_amd_hwmon_temp(device_dir),
                fan_percent=None,
            )
        )
    return gpus


def _read_gpus_intel_linux(drm_path: str = "/sys/class/drm") -> List[GpuInfo]:
    """Intel GPU на Linux: обнаруживаем через sysfs (надёжно), но загрузку
    и температуру пока не читаем — для загрузки штатно нужен intel_gpu_top
    с правами root, а его вывод слишком сильно меняется между версиями,
    чтобы разбирать его надёжно без реального железа под рукой для
    проверки. Показываем карту с «н/д» вместо того, чтобы гадать.
    drm_path вынесен параметром для юнит-тестов."""
    if not os.path.isdir(drm_path):
        return []

    gpus = []
    try:
        entries = sorted(os.listdir(drm_path))
    except OSError:
        return []

    for entry in entries:
        if not _CARD_DIR_RE.match(entry):
            continue
        device_dir = os.path.join(drm_path, entry, "device")
        vendor = _read_text_file(os.path.join(device_dir, "vendor"))
        if vendor != "0x8086":  # PCI vendor ID видеокарт Intel
            continue

        slot = _pci_slot_from_device_dir(device_dir)
        name = _lspci_name_for_slot(slot) or "Intel GPU"
        gpus.append(
            GpuInfo(name=name, load_percent=None, mem_used_mb=None, mem_total_mb=None, temp_c=None, fan_percent=None)
        )
    return gpus


def _first_sensor_value(sensors, sensor_type: str, name_contains: Optional[str] = None) -> Optional[float]:
    for s in sensors:
        if getattr(s, "SensorType", "") != sensor_type:
            continue
        if name_contains and name_contains.lower() not in (getattr(s, "Name", "") or "").lower():
            continue
        value = getattr(s, "Value", None)
        if value is not None:
            try:
                return round(float(value), 1)
            except (TypeError, ValueError):
                continue
    return None


def _read_gpus_windows_lhm(include_nvidia: bool) -> List[GpuInfo]:
    """Windows: GPU любого производителя (AMD/Intel, и NVIDIA как запасной
    вариант, если nvidia-smi недоступен) — через WMI-неймспейс
    LibreHardwareMonitor/OpenHardwareMonitor, тот же, что уже используется
    для температуры CPU. Требует, чтобы одна из этих программ была
    запущена (желательно с правами администратора)."""
    if platform.system() != "Windows":
        return []
    try:
        import wmi  # type: ignore
    except ImportError:
        return []

    for namespace in ("root\\LibreHardwareMonitor", "root\\OpenHardwareMonitor"):
        try:
            w = wmi.WMI(namespace=namespace)
            hardware = w.Hardware()
            sensors = w.Sensor()
        except Exception:
            continue

        gpus = []
        for hw in hardware:
            hw_type = str(getattr(hw, "HardwareType", "")).lower()
            if not hw_type.startswith("gpu"):
                continue
            if "nvidia" in hw_type and not include_nvidia:
                continue  # NVIDIA уже покрыт через nvidia-smi — не дублируем

            name = getattr(hw, "Name", None) or "GPU"
            identifier = getattr(hw, "Identifier", None)
            hw_sensors = [s for s in sensors if getattr(s, "Parent", None) == identifier]

            load = _first_sensor_value(hw_sensors, "Load", name_contains="Core")
            if load is None:
                load = _first_sensor_value(hw_sensors, "Load")
            mem_used = _first_sensor_value(hw_sensors, "SmallData", name_contains="Memory Used")
            mem_total = _first_sensor_value(hw_sensors, "SmallData", name_contains="Memory Total")
            fan = _first_sensor_value(hw_sensors, "Fan")

            gpus.append(
                GpuInfo(
                    name=name,
                    load_percent=load,
                    mem_used_mb=mem_used,
                    mem_total_mb=mem_total,
                    temp_c=_first_sensor_value(hw_sensors, "Temperature"),
                    fan_percent=fan,
                )
            )
        if gpus:
            return gpus
    return []


def _read_gpus() -> List[GpuInfo]:
    """Собирает GPU со всех известных источников. Разные производители
    читаются разными путями (см. докстринг модуля) — каждый деградирует
    независимо и не мешает остальным, если недоступен."""
    gpus = _read_gpus_nvidia()

    system = platform.system()
    if system == "Linux":
        gpus += _read_gpus_amd_linux()
        gpus += _read_gpus_intel_linux()
    elif system == "Windows":
        gpus += _read_gpus_windows_lhm(include_nvidia=not gpus)

    return gpus


def _read_disk_temp(device: str) -> Optional[float]:
    if not device or shutil.which("smartctl") is None:
        return None
    try:
        result = subprocess.run(
            ["smartctl", "-A", device], capture_output=True, text=True, timeout=3
        )
    except Exception:
        return None
    for line in result.stdout.splitlines():
        if "Temperature_Celsius" in line or "Airflow_Temperature_Cel" in line:
            parts = line.split()
            if len(parts) >= 10:
                value = _to_float(parts[9])
                if value is not None:
                    return value
    return None


# Псевдо-/служебные ФС, которые не имеет смысла показывать как «диски»
# (виртуальные и read-only слои контейнеров, tmpfs и т.п.)
_IGNORED_FSTYPES = {
    "squashfs", "overlay", "tmpfs", "devtmpfs", "proc", "sysfs",
    "cgroup", "cgroup2", "iso9660", "autofs", "devfs", "aufs",
}


def _read_disks() -> List[DiskInfo]:
    disks = []
    seen_mountpoints = set()
    for part in psutil.disk_partitions(all=False):
        if platform.system() == "Windows" and "cdrom" in part.opts:
            continue
        if part.fstype.lower() in _IGNORED_FSTYPES:
            continue
        if part.mountpoint in seen_mountpoints:
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            continue
        if usage.total <= 0:
            # виртуальные/пустые точки монтирования (характерно для
            # контейнеров и некоторых системных разделов) — не показываем
            continue
        seen_mountpoints.add(part.mountpoint)
        disks.append(
            DiskInfo(
                mountpoint=part.mountpoint,
                percent=usage.percent,
                used_gb=round(usage.used / 1024 ** 3, 1),
                total_gb=round(usage.total / 1024 ** 3, 1),
                free_gb=round(usage.free / 1024 ** 3, 1),
                temp_c=_read_disk_temp(part.device),
            )
        )
    return disks


def _read_ram() -> RamInfo:
    vm = psutil.virtual_memory()
    return RamInfo(
        percent=vm.percent,
        used_gb=round(vm.used / 1024 ** 3, 1),
        total_gb=round(vm.total / 1024 ** 3, 1),
    )


def _read_uptime() -> float:
    return max(time.time() - psutil.boot_time(), 0.0)


# ---------------------------------------------------------------------------
# Основная точка входа движка
# ---------------------------------------------------------------------------

def take_snapshot(interval: float = 1.0) -> Snapshot:
    """Снять полный снимок состояния комплектующих.

    interval — окно (в секундах), по которому считается загрузка CPU и
    скорость сети. Вызов блокирующий на время interval (нужно, чтобы
    проценты были осмысленными, а не «с момента запуска процесса»).
    """
    interval = max(interval, 0.1)

    # "прогреваем" счётчики CPU% (первый вызов после импорта не осмысленен)
    psutil.cpu_percent(interval=None)
    psutil.cpu_percent(interval=None, percpu=True)
    net_before = psutil.net_io_counters()

    time.sleep(interval)

    cpu_percent = psutil.cpu_percent(interval=None)
    per_core = psutil.cpu_percent(interval=None, percpu=True)
    net_after = psutil.net_io_counters()

    freq = None
    try:
        freq_info = psutil.cpu_freq()
        freq = round(freq_info.current, 0) if freq_info else None
    except Exception:
        freq = None

    cpu = CpuInfo(
        percent=cpu_percent,
        per_core=per_core,
        freq_mhz=freq,
        temp_c=_read_cpu_temp(),
        core_count_physical=psutil.cpu_count(logical=False),
        core_count_logical=psutil.cpu_count(logical=True),
    )

    sent_rate = max((net_after.bytes_sent - net_before.bytes_sent) / interval / (1024 ** 2), 0)
    recv_rate = max((net_after.bytes_recv - net_before.bytes_recv) / interval / (1024 ** 2), 0)
    net = NetInfo(
        sent_mb_s=round(sent_rate, 2),
        recv_mb_s=round(recv_rate, 2),
        total_sent_gb=round(net_after.bytes_sent / 1024 ** 3, 2),
        total_recv_gb=round(net_after.bytes_recv / 1024 ** 3, 2),
    )

    return Snapshot(
        hostname=platform.node(),
        os_name=f"{platform.system()} {platform.release()}".strip(),
        uptime_seconds=_read_uptime(),
        cpu=cpu,
        ram=_read_ram(),
        gpus=_read_gpus(),
        disks=_read_disks(),
        net=net,
        taken_at=time.time(),
    )


def snapshot_to_dict(snap: Snapshot) -> dict:
    """Сериализация снимка в JSON-совместимый словарь — для отправки на hub."""
    return dataclasses.asdict(snap)


def snapshot_from_dict(data: dict) -> Snapshot:
    """Обратная операция к snapshot_to_dict() — используется на стороне hub,
    чтобы переиспользовать format_snapshot_text()/alert_metrics() над
    снимком, полученным от агента по сети."""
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
    """Плоский словарь метрик для сравнения с порогами оповещений."""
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


# ---------------------------------------------------------------------------
# Форматирование для вывода (используется и CLI, и ботом)
# ---------------------------------------------------------------------------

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
        lines.append("🎮 GPU: не обнаружен (поддерживаются NVIDIA/AMD/Intel — см. README)")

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


# ---------------------------------------------------------------------------
# CLI: `python sensors.py` — самостоятельное приложение для считывания
# состояния комплектующих, без агента и без сети.
# ---------------------------------------------------------------------------

def _main() -> None:
    print("Считываю состояние комплектующих (~1 сек)...\n")
    snap = take_snapshot(interval=1.0)
    print(format_snapshot_text(snap))


if __name__ == "__main__":
    _main()
