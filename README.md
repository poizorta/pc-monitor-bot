# PC Monitor Bot — мониторинг состояния нескольких ПК в Telegram

Система из двух частей для мониторинга **нескольких** компьютеров сразу
(Windows и/или Linux) через один Telegram-бот.

```
                    ПК №1 (Windows)                    ПК №2 (Linux)
                 ┌───────────────────┐               ┌───────────────────┐
                 │  agent/agent.py   │               │  agent/agent.py   │
                 │  (читает датчики  │               │  (читает датчики  │
                 │   через sensors)  │               │   через sensors)  │
                 └─────────┬─────────┘               └─────────┬─────────┘
                           │  HTTP POST /api/report (раз в минуту)          │
                           └──────────────────┬──────────────────┘
                                               ▼
                                    ┌─────────────────────┐
                                    │   hub/ (1 машина)    │
                                    │  FastAPI + Telegram  │
                                    │  бот, общая БД        │
                                    └──────────┬───────────┘
                                               │
                                          Telegram-чат
                                       (владелец получает
                                        оповещения, шлёт /status)
```

- **`agent/`** — лёгкое приложение, устанавливается на **каждый**
  отслеживаемый ПК. Само по себе — рабочий инструмент: `python
  sensors.py` печатает в консоль текущее состояние железа этого ПК прямо
  сейчас, без сети и без Telegram. `agent.py` — обёртка над ним, которая
  раз в минуту (настраивается) отправляет снимок на hub.
- **`hub/`** — устанавливается **один раз**, на любой машине, доступной
  по сети всем агентам (это может быть один из тех же ПК, отдельный
  сервер/VPS, мини-компьютер дома — не принципиально). Состоит из
  FastAPI-сервера (принимает данные от агентов) и Telegram-бота (отвечает
  на команды и сам присылает оповещения).

## Возможности

- `/status` — краткая сводка сразу по всем подключённым ПК (🟢/❌/⏳ и
  ключевые цифры);
- `/status <имя>` — подробный отчёт по одному ПК: CPU (загрузка,
  температура, ядра), GPU (загрузка, температура, память — для NVIDIA),
  RAM, диски (занято/свободно, температура если доступна), сеть, аптайм;
- `/register <имя>` — подключить новый ПК и получить токен для его
  агента; `/unregister <имя>` — отключить;
- фоновые оповещения с защитой от спама — на превышение порога и на
  разрыв связи с ПК (если агент давно не выходил на связь) — в обоих
  случаях: одно сообщение при возникновении проблемы, одно — когда всё
  разрешилось, без повторов, пока состояние не изменится;
- `/thresholds` / `/setthreshold <метрика> <значение|off>` — пороги общие
  для всех ПК, меняются на лету, без перезапуска.

Бот рассчитан на одного владельца-получателя оповещений — им становится
первый, кто напишет `/start`.

## Важные ограничения (честно, до установки)

- **Температура CPU на Windows** не читается напрямую — нужна фоновая
  утилита **LibreHardwareMonitor** (бесплатная), запущенная с правами
  администратора на том ПК, где стоит агент. Без неё агент всё равно
  работает, просто вместо температуры CPU будет «н/д».
- **Температура CPU на Linux** — через `lm-sensors` (см. ниже). Без него
  тоже «н/д», а не ошибка.
- **GPU-показатели** — только для **видеокарт NVIDIA** (через
  `nvidia-smi`, ставится вместе с драйвером). AMD/Intel GPU сейчас не
  поддерживаются.
- **Температура дисков** — через `smartctl`, обычно нужны права
  администратора/root. Место на диске (занято/свободно) при этом всегда
  читается штатно.

Ни один недоступный датчик не ломает агента — он просто показывает «н/д»
и не участвует в проверке порогов.

---

## Часть 1. Hub — устанавливается один раз

Нужен Python 3.9+.

```bash
cd pc_monitor_bot/hub
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

В `.env` впишите `TELEGRAM_BOT_TOKEN` (получить у **@BotFather**,
команда `/newbot`). Остальное можно оставить по умолчанию.

Запустите API и бота (два процесса, в двух терминалах):

```bash
uvicorn app.hub_api:api --host 0.0.0.0 --port 8000
```
```bash
python -m app.bot
```

В Telegram напишите вашему боту `/start`, затем зарегистрируйте первый ПК:

```
/register home-pc
```

Бот пришлёт в ответ токен вида:
```
PC_NAME=home-pc
AGENT_TOKEN=9f3a1c...
```
Это нужно будет вставить в `.env` агента на этом ПК (см. Часть 2).

### Где разместить hub — варианты

**Вариант А — всё в одной локальной сети (проще всего).** Если все
отслеживаемые ПК находятся в одной домашней/офисной сети, hub можно
поднять прямо на одном из них. Узнайте его локальный IP (`ipconfig` на
Windows / `ip a` на Linux) — например `192.168.1.10` — и укажите
агентам на других ПК `HUB_URL=http://192.168.1.10:8000`. Публичный домен
и HTTPS не нужны, но и доступа из-за пределов сети (например, из другого
города) не будет.

**Вариант Б — свой сервер/VPS (когда ПК в разных сетях).** Разверните
hub на сервере с публичным IP и доменом — тогда агенты смогут слать
данные из любой сети (дом, офис, другой город). Рекомендуется закрыть
`API_PORT` reverse-proxy с HTTPS (nginx или Caddy), как в примере ниже —
сейчас соединение агент → hub ничем не шифруется само по себе, только
токеном, а токен в открытом HTTP-трафике можно перехватить.

Пример с Caddy (автоматический HTTPS-сертификат):

```
monitor.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Тогда агентам указывается `HUB_URL=https://monitor.example.com`.

### Запуск hub в фоне постоянно (Linux, systemd)

`/etc/systemd/system/pc-monitor-hub-api.service`:
```ini
[Unit]
Description=PC Monitor Hub - API
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/pc_monitor_bot/hub
EnvironmentFile=/opt/pc_monitor_bot/hub/.env
ExecStart=/opt/pc_monitor_bot/hub/venv/bin/uvicorn app.hub_api:api --host 0.0.0.0 --port 8000
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

`/etc/systemd/system/pc-monitor-hub-bot.service`:
```ini
[Unit]
Description=PC Monitor Hub - Telegram bot
After=network.target pc-monitor-hub-api.service

[Service]
Type=simple
WorkingDirectory=/opt/pc_monitor_bot/hub
EnvironmentFile=/opt/pc_monitor_bot/hub/.env
ExecStart=/opt/pc_monitor_bot/hub/venv/bin/python -m app.bot
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pc-monitor-hub-api pc-monitor-hub-bot
```

---

## Часть 2. Agent — устанавливается на каждый отслеживаемый ПК

```bash
cd pc_monitor_bot/agent
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Впишите в `.env` значения, которые вернула команда `/register <имя>` в
боте (`PC_NAME`, `AGENT_TOKEN`), и адрес hub (`HUB_URL`).

Проверить, что чтение показателей вообще работает на этом ПК (без сети):
```bash
python sensors.py
```

Запустить агента:
```bash
python agent.py
```

После первого успешного отчёта `/status home-pc` в боте покажет реальные
показатели.

### Windows: включаем температуру CPU

1. Скачайте **LibreHardwareMonitor**
   (github.com/LibreHardwareMonitor/LibreHardwareMonitor, раздел
   Releases) — portable, распаковывать никуда не нужно.
2. Запустите `LibreHardwareMonitor.exe` **от имени администратора** и
   оставьте работать в фоне (можно свернуть в трей).
3. Перезапустите агента — при следующей отправке температура CPU должна
   появиться.

Без LibreHardwareMonitor агент не упадёт — просто покажет «н/д».

### Linux: включаем температуру CPU

```bash
sudo apt install lm-sensors        # Debian/Ubuntu
sudo sensors-detect                 # ответить Yes на вопросы по умолчанию
sensors                             # проверить, что показывает датчики
```

### Диск: температура через S.M.A.R.T. (опционально, любая ОС)

```bash
# Linux
sudo apt install smartmontools
# Windows — скачать smartmontools с smartmontools.org, добавить в PATH
```

Обычно нужны права администратора/root, чтобы реально отдавать данные.

### Запуск агента в фоне постоянно

**Linux (systemd)** — аналогично hub, но `ExecStart=.../venv/bin/python
agent.py` и `WorkingDirectory` — папка `agent/` на этом ПК.

**Windows** — Планировщик заданий: триггер «При входе в систему»,
действие — `venv\Scripts\pythonw.exe agent.py`, рабочая папка — папка
агента, «Выполнять с наивысшими правами» (нужно для датчиков
LibreHardwareMonitor). Добавьте туда же и сам LibreHardwareMonitor в
автозагрузку.

---

## Структура проекта

```
pc_monitor_bot/
├── hub/                  # устанавливается один раз
│   ├── app/
│   │   ├── config.py     # .env, пороги и подписи метрик по умолчанию
│   │   ├── db.py         # SQLite: владелец, ПК и токены, снимки, пороги, оповещения
│   │   ├── model.py      # структуры снимка + форматирование + анализ порогов
│   │   ├── hub_api.py    # FastAPI: приём снимков от агентов (POST /api/report)
│   │   └── bot.py        # Telegram-бот: команды + фоновая проверка порогов
│   ├── requirements.txt
│   └── .env.example
├── agent/                # устанавливается на каждый отслеживаемый ПК
│   ├── sensors.py        # движок чтения датчиков + CLI (python sensors.py)
│   ├── agent.py           # отправка снимков на hub по расписанию
│   ├── requirements.txt
│   └── .env.example
└── README.md
```

## Частые вопросы

- **«Этот бот уже закреплён за другим пользователем»** — бот
  однопользовательский; владельцем стал тот, кто первым написал
  `/start`. Чтобы сменить — остановите бота, удалите файл БД hub
  (`DB_PATH` в `hub/.env`) и настройте заново (придётся перерегистрировать
  все ПК командой `/register`).
- **`/status` показывает ❌ «не на связи»** — агент на этом ПК не
  присылал данные дольше `OFFLINE_AFTER_SECONDS` (по умолчанию 5 минут).
  Проверьте, что процесс `agent.py` там запущен и что `HUB_URL` в его
  `.env` указывает на реально доступный адрес hub.
- **Оповещения не приходят вообще** — проверьте в логах бота, что
  `JobQueue` не ругается на отсутствие расширения (`pip install
  "python-telegram-bot[job-queue]"`), и что вы хотя бы раз отправили
  `/start`.
- **GPU не показывается** — сейчас поддерживаются только видеокарты
  NVIDIA (нужен `nvidia-smi` из комплекта драйвера).
