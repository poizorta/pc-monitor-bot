"""Конфигурация hub: чтение .env, пороги оповещений по умолчанию."""

import os

from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
DB_PATH = os.getenv("DB_PATH", "hub.db")
API_PORT = int(os.getenv("API_PORT", "8000"))

# Жёстко закрепить владельца бота (необязательно) — если не задано,
# владельцем становится первый, кто напишет /start.
_owner_env = os.getenv("OWNER_USER_ID", "").strip()
OWNER_USER_ID = int(_owner_env) if _owner_env else None

# Как часто (в секундах) проверять показатели всех ПК на превышение порогов
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "60"))

# Если ПК не присылал показатели дольше этого времени — считаем его
# отключившимся/недоступным и шлём отдельное оповещение (а не просто
# показываем последние устаревшие цифры как актуальные).
OFFLINE_AFTER_SECONDS = int(os.getenv("OFFLINE_AFTER_SECONDS", "300"))

# Пороги оповещений по умолчанию — общие для всех ПК (None — метрика не
# отслеживается). Ключи соответствуют agent.sensors.alert_metrics().
DEFAULT_THRESHOLDS = {
    "cpu_temp": float(os.getenv("THRESHOLD_CPU_TEMP_C", "85")),
    "gpu_temp": float(os.getenv("THRESHOLD_GPU_TEMP_C", "85")),
    "ram_percent": float(os.getenv("THRESHOLD_RAM_PERCENT", "90")),
    "disk_free_percent_min": float(os.getenv("THRESHOLD_DISK_FREE_PERCENT_MIN", "10")),
    # Загрузка CPU/GPU по умолчанию НЕ отслеживается (частые ложные
    # срабатывания при обычной нагрузке) — включается через /setthreshold.
    "cpu_percent": None,
    "gpu_percent": None,
}

THRESHOLD_DIRECTIONS = {
    "cpu_temp": "max",
    "gpu_temp": "max",
    "ram_percent": "max",
    "disk_free_percent_min": "min",
    "cpu_percent": "max",
    "gpu_percent": "max",
}

METRIC_LABELS = {
    "cpu_temp": "Температура CPU (°C)",
    "gpu_temp": "Температура GPU (°C)",
    "ram_percent": "Загрузка RAM (%)",
    "disk_free_percent_min": "Свободное место на диске (%, минимум по всем дискам)",
    "cpu_percent": "Загрузка CPU (%)",
    "gpu_percent": "Загрузка GPU (%)",
}
