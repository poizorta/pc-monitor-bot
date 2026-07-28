"""
Агент мониторинга — устанавливается на КАЖДЫЙ ПК, который нужно
отслеживать. Периодически снимает показатели через sensors.py и
отправляет их на центральный узел (hub/), где их читает Telegram-бот.

Не требует Telegram-токена и не открывает никаких портов сам — только
исходящие HTTP(S)-запросы к hub.

Настройка — через .env рядом со скриптом (см. .env.example):
    HUB_URL                — адрес hub, например http://192.168.1.10:8000
                             или https://monitor.example.com
    PC_NAME                — имя этого ПК, под которым он будет виден в боте
    AGENT_TOKEN             — токен, выданный команде /register в боте
    REPORT_INTERVAL_SECONDS — как часто отправлять показатели (по умолчанию 60)
    SNAPSHOT_INTERVAL_SECONDS — окно усреднения CPU/сети при каждом снимке

Запуск:
    python agent.py
"""

import logging
import os
import time

import requests
from dotenv import load_dotenv

from sensors import snapshot_to_dict, take_snapshot

load_dotenv()

HUB_URL = os.getenv("HUB_URL", "").rstrip("/")
PC_NAME = os.getenv("PC_NAME", "").strip()
AGENT_TOKEN = os.getenv("AGENT_TOKEN", "").strip()
REPORT_INTERVAL_SECONDS = int(os.getenv("REPORT_INTERVAL_SECONDS", "60"))
SNAPSHOT_INTERVAL_SECONDS = float(os.getenv("SNAPSHOT_INTERVAL_SECONDS", "1.0"))

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("agent")


def _check_config() -> None:
    missing = [
        name
        for name, value in (
            ("HUB_URL", HUB_URL),
            ("PC_NAME", PC_NAME),
            ("AGENT_TOKEN", AGENT_TOKEN),
        )
        if not value
    ]
    if missing:
        raise SystemExit(
            f"В .env не заданы: {', '.join(missing)}. "
            "Получите PC_NAME/AGENT_TOKEN командой /register <имя> в боте на hub."
        )


def _report_once() -> None:
    snap = take_snapshot(interval=SNAPSHOT_INTERVAL_SECONDS)
    payload = {
        "pc_name": PC_NAME,
        "token": AGENT_TOKEN,
        "snapshot": snapshot_to_dict(snap),
    }
    resp = requests.post(f"{HUB_URL}/api/report", json=payload, timeout=10)
    if resp.status_code == 401:
        raise SystemExit(
            "Hub отклонил токен (401) — проверьте PC_NAME и AGENT_TOKEN в .env "
            "и что этот ПК действительно зарегистрирован командой /register в боте."
        )
    resp.raise_for_status()
    logger.info("Отправлено на %s: %s", HUB_URL, PC_NAME)


def main() -> None:
    _check_config()
    logger.info(
        "Агент запущен: PC_NAME=%s, HUB_URL=%s, интервал=%sс",
        PC_NAME, HUB_URL, REPORT_INTERVAL_SECONDS,
    )
    while True:
        started = time.monotonic()
        try:
            _report_once()
        except SystemExit:
            raise
        except Exception as exc:
            logger.warning("Не удалось отправить показатели на hub: %s", exc)

        elapsed = time.monotonic() - started
        sleep_for = max(REPORT_INTERVAL_SECONDS - elapsed, 1.0)
        time.sleep(sleep_for)


if __name__ == "__main__":
    main()
