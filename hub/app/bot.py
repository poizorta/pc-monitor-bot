"""
Telegram-бот hub — читает показатели, присланные агентами с разных ПК
(см. app/hub_api.py, который их принимает и складывает в общую БД), и
даёт единый интерфейс для просмотра и оповещений.

Команды:
  /start                                  — приветствие, закрепление владельца
  /register <имя>                        — зарегистрировать новый ПК, получить токен для агента
  /unregister <имя>                      — снять ПК с мониторинга
  /status                                — краткая сводка по всем ПК
  /status <имя>                          — подробный отчёт по одному ПК
  /thresholds                            — текущие пороги оповещений (общие для всех ПК)
  /setthreshold <метрика> <значение|off> — изменить порог
  /help                                  — список команд и метрик

Фоновая проверка (JobQueue.run_repeating, интервал CHECK_INTERVAL_SECONDS):
для каждого зарегистрированного ПК — если давно не выходил на связь
(дольше OFFLINE_AFTER_SECONDS), шлёт оповещение "не на связи"/"снова на
связи"; иначе сравнивает последний снимок с порогами (та же логика
hysteresis на пару ПК+метрика, что не даёт спамить повторно).

Запуск:
    python -m app.bot
"""

import logging
from datetime import datetime, timezone
from typing import Optional

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import app.db as db
from app.config import (
    CHECK_INTERVAL_SECONDS,
    METRIC_LABELS,
    OFFLINE_AFTER_SECONDS,
    TELEGRAM_BOT_TOKEN,
    THRESHOLD_DIRECTIONS,
)
from app.model import alert_metrics, format_snapshot_text, snapshot_from_dict

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

DATETIME_FMT = "%Y-%m-%dT%H:%M:%S"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_str() -> str:
    return _now().strftime(DATETIME_FMT)


def _parse_dt(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(value, DATETIME_FMT).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _is_breached(direction: str, value: Optional[float], threshold: Optional[float]) -> bool:
    if value is None or threshold is None:
        return False
    return value > threshold if direction == "max" else value < threshold


async def _authorized(update: Update) -> bool:
    owner_id = db.get_owner_user_id()
    user = update.effective_user
    if owner_id is not None and user.id != owner_id:
        await update.message.reply_text("Этот бот закреплён за другим пользователем.")
        return False
    if owner_id is None:
        db.bind_owner_user_id(user.id)
    return True


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db.bind_owner_user_id(user.id)
    owner_id = db.get_owner_user_id()

    if owner_id != user.id:
        await update.message.reply_text(
            "Этот бот уже закреплён за другим пользователем — он рассчитан на одного владельца."
        )
        return

    await update.message.reply_text(
        "👋 Привет! Я слежу за состоянием ваших ПК.\n\n"
        "/register <имя> — подключить новый ПК\n"
        "/status — сводка по всем ПК\n"
        "/status <имя> — подробности по одному\n"
        "/thresholds — текущие пороги оповещений\n"
        "/help — подробнее о командах\n\n"
        "Начните с /register — так вы получите токен для агента, который "
        "нужно установить на отслеживаемый ПК."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    lines = [
        "Доступные команды:",
        "",
        "/register <имя> — зарегистрировать новый ПК и получить токен для агента",
        "/unregister <имя> — снять ПК с мониторинга",
        "/status — краткая сводка по всем ПК",
        "/status <имя> — подробный отчёт по одному ПК",
        "/thresholds — текущие пороги оповещений (общие для всех ПК)",
        "/setthreshold <метрика> <значение|off> — изменить порог",
        "",
        "Метрики для /setthreshold:",
    ]
    for metric, label in METRIC_LABELS.items():
        lines.append(f"  {metric} — {label}")
    lines.append("")
    lines.append("Пример: /setthreshold cpu_temp 80")
    lines.append("Пример (выключить отслеживание): /setthreshold gpu_percent off")
    await update.message.reply_text("\n".join(lines))


async def register_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _authorized(update):
        return
    args = context.args
    if len(args) != 1:
        await update.message.reply_text("Использование: /register <имя_пк>")
        return
    name = args[0]
    try:
        token = db.register_pc(name, _now_str())
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return
    await update.message.reply_text(
        f"✅ ПК «{name}» зарегистрирован.\n\n"
        f"Впишите в .env агента на этом ПК:\n\n"
        f"PC_NAME={name}\n"
        f"AGENT_TOKEN={token}\n\n"
        "и запустите там `python agent.py`. Как только агент пришлёт первый "
        f"снимок, «/status {name}» покажет показатели."
    )


async def unregister_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _authorized(update):
        return
    args = context.args
    if len(args) != 1:
        await update.message.reply_text("Использование: /unregister <имя_пк>")
        return
    name = args[0]
    if db.unregister_pc(name):
        await update.message.reply_text(
            f"ПК «{name}» снят с мониторинга. Работающий на нём агент начнёт "
            "получать ошибку 401 — его можно остановить."
        )
    else:
        await update.message.reply_text(f"ПК «{name}» не найден.")


def _pc_summary_line(pc: dict) -> str:
    name = pc["name"]
    last_seen = _parse_dt(pc["last_seen_at"]) if pc["last_seen_at"] else None

    if last_seen is None:
        return f"⏳ {name} — ещё не прислал показатели"

    age = (_now() - last_seen).total_seconds()
    if age > OFFLINE_AFTER_SECONDS:
        return f"❌ {name} — не на связи (последний раз {int(age // 60)} мин назад)"

    snap_info = db.get_snapshot(name)
    if not snap_info:
        return f"⏳ {name} — ещё не прислал показатели"
    snap = snapshot_from_dict(snap_info["snapshot"])
    cpu_temp = f", {snap.cpu.temp_c:.0f}°C" if snap.cpu.temp_c is not None else ""
    return f"🟢 {name} — CPU {snap.cpu.percent:.0f}%{cpu_temp}, RAM {snap.ram.percent:.0f}%"


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _authorized(update):
        return
    args = context.args

    if not args:
        pcs = db.list_pcs()
        if not pcs:
            await update.message.reply_text(
                "Пока нет зарегистрированных ПК. Добавьте первый: /register <имя>"
            )
            return
        lines = ["Статус ПК:", ""]
        lines.extend(_pc_summary_line(pc) for pc in pcs)
        lines.append("")
        lines.append("Подробности: /status <имя>")
        await update.message.reply_text("\n".join(lines))
        return

    name = args[0]
    if not db.pc_exists(name):
        await update.message.reply_text(
            f"ПК «{name}» не зарегистрирован. Список: /status (без имени)."
        )
        return

    snap_info = db.get_snapshot(name)
    if not snap_info:
        await update.message.reply_text(f"ПК «{name}» зарегистрирован, но ещё не прислал показатели.")
        return

    last_seen = _parse_dt(snap_info["last_seen_at"])
    age = (_now() - last_seen).total_seconds() if last_seen else None
    header = ""
    if age is not None and age > OFFLINE_AFTER_SECONDS:
        header = f"⚠️ Не на связи уже {int(age // 60)} мин — показатели могут быть устаревшими.\n\n"

    snap = snapshot_from_dict(snap_info["snapshot"])
    await update.message.reply_text(header + format_snapshot_text(snap))


async def thresholds_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _authorized(update):
        return
    thresholds = db.get_thresholds()
    lines = ["Текущие пороги оповещений (общие для всех ПК):", ""]
    for metric, label in METRIC_LABELS.items():
        value = thresholds.get(metric)
        status = f"{value:g}" if value is not None else "выключено"
        lines.append(f"• {label}: {status}")
    lines.append("")
    lines.append("Изменить: /setthreshold <метрика> <значение|off>")
    await update.message.reply_text("\n".join(lines))


async def setthreshold_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _authorized(update):
        return
    args = context.args
    if len(args) != 2:
        await update.message.reply_text(
            "Использование: /setthreshold <метрика> <значение|off>\n"
            "Метрики: " + ", ".join(METRIC_LABELS.keys())
        )
        return

    metric, raw_value = args[0], args[1]
    if metric not in METRIC_LABELS:
        await update.message.reply_text(
            "Неизвестная метрика. Доступные: " + ", ".join(METRIC_LABELS.keys())
        )
        return

    if raw_value.lower() in ("off", "выкл", "none"):
        db.set_threshold(metric, None)
        await update.message.reply_text(f"Отслеживание «{METRIC_LABELS[metric]}» выключено.")
        return

    try:
        value = float(raw_value)
    except ValueError:
        await update.message.reply_text("Значение должно быть числом (или off).")
        return

    db.set_threshold(metric, value)
    await update.message.reply_text(f"Порог «{METRIC_LABELS[metric]}» установлен: {value:g}")


async def check_thresholds_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    owner_id = db.get_owner_user_id()
    if owner_id is None:
        return

    pcs = db.list_pcs()
    if not pcs:
        return

    thresholds = db.get_thresholds()
    now = _now()
    now_str = _now_str()

    for pc in pcs:
        name = pc["name"]
        last_seen = _parse_dt(pc["last_seen_at"]) if pc["last_seen_at"] else None

        if last_seen is None:
            continue  # ещё ни разу не отчитывался — рано о чём-либо судить

        age = (now - last_seen).total_seconds()
        offline_now = age > OFFLINE_AFTER_SECONDS
        was_offline = db.is_alert_active(name, "offline")

        if offline_now and not was_offline:
            db.set_alert_active(name, "offline", True, age, now_str)
            try:
                await context.bot.send_message(
                    chat_id=owner_id,
                    text=f"❌ {name}: не на связи уже {int(age // 60)} мин.",
                )
            except Exception as exc:
                logger.warning("Не удалось отправить оповещение о разрыве связи: %s", exc)
            continue  # пока офлайн — метрики не проверяем, данные устарели
        elif not offline_now and was_offline:
            db.set_alert_active(name, "offline", False, age, now_str)
            try:
                await context.bot.send_message(chat_id=owner_id, text=f"✅ {name}: снова на связи.")
            except Exception as exc:
                logger.warning("Не удалось отправить оповещение о восстановлении связи: %s", exc)

        if offline_now:
            continue

        snap_info = db.get_snapshot(name)
        if not snap_info:
            continue
        snap = snapshot_from_dict(snap_info["snapshot"])
        metrics = alert_metrics(snap)

        for metric, value in metrics.items():
            threshold = thresholds.get(metric)
            direction = THRESHOLD_DIRECTIONS.get(metric, "max")
            breached = _is_breached(direction, value, threshold)
            was_active = db.is_alert_active(name, metric)

            if breached and not was_active:
                db.set_alert_active(name, metric, True, value, now_str)
                comparator = ">" if direction == "max" else "<"
                text = (
                    f"⚠️ {name}: {METRIC_LABELS[metric]} = {value:.1f} "
                    f"({comparator} порога {threshold:g})"
                )
                try:
                    await context.bot.send_message(chat_id=owner_id, text=text)
                except Exception as exc:
                    logger.warning("Не удалось отправить оповещение: %s", exc)
            elif not breached and was_active:
                db.set_alert_active(name, metric, False, value, now_str)
                text = f"✅ {name}: {METRIC_LABELS[metric]} в норме ({value:.1f})"
                try:
                    await context.bot.send_message(chat_id=owner_id, text=text)
                except Exception as exc:
                    logger.warning("Не удалось отправить оповещение о восстановлении: %s", exc)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("Не задан TELEGRAM_BOT_TOKEN в .env")

    db.init_db()

    application = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("register", register_command))
    application.add_handler(CommandHandler("unregister", unregister_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("thresholds", thresholds_command))
    application.add_handler(CommandHandler("setthreshold", setthreshold_command))

    if application.job_queue is None:
        logger.warning(
            "JobQueue недоступен — установите python-telegram-bot[job-queue]. "
            "Без него фоновые оповещения работать не будут (останется только /status по запросу)."
        )
    else:
        application.job_queue.run_repeating(
            check_thresholds_job, interval=CHECK_INTERVAL_SECONDS, first=10, name="threshold_check"
        )

    logger.info("Бот hub запущен, ожидаю сообщения...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
