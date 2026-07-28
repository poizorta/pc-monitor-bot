"""
FastAPI hub: принимает снимки состояния от агентов, установленных на
каждом отслеживаемом ПК, и сохраняет последний снимок по каждому в
общей БД (см. app/db.py) — Telegram-бот (app/bot.py) читает данные
оттуда же, из того же файла БД.

Не отдаёт никакого веб-интерфейса — только один служебный эндпойнт для
агентов и /api/ping для проверки, что hub жив.

Запуск (для разработки):
    uvicorn app.hub_api:api --host 0.0.0.0 --port 8000

В проде обычно ставится за reverse-proxy (nginx/Caddy) с HTTPS — см.
README.md в корне проекта.
"""

from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

import app.db as db

db.init_db()

api = FastAPI(title="PC Monitor Hub")


class ReportPayload(BaseModel):
    pc_name: str
    token: str
    snapshot: dict


def _now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


@api.get("/api/ping")
async def ping():
    return {"ok": True}


@api.post("/api/report")
async def report(payload: ReportPayload):
    if not db.pc_exists(payload.pc_name):
        raise HTTPException(
            status_code=401,
            detail=(
                f"ПК «{payload.pc_name}» не зарегистрирован. "
                "Зарегистрируйте его командой /register в боте."
            ),
        )
    if not db.verify_pc_token(payload.pc_name, payload.token):
        raise HTTPException(status_code=401, detail="Неверный токен")

    db.upsert_snapshot(payload.pc_name, payload.snapshot, _now_str())
    return {"ok": True}
