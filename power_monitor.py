
import json
import logging
import sqlite3
import subprocess
import time
import urllib.request
import urllib.parse
import urllib.error

from datetime import datetime, timedelta
from pathlib import Path


# ============================================================
# PATHS
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.json"

DATABASE_DIR = BASE_DIR / "database"
DATABASE_FILE = DATABASE_DIR / "monitoring.db"

LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "power_monitor.log"


# ============================================================
# TIME
# ============================================================

def now():
    return datetime.now().astimezone()


def time_text(value):
    if not value:
        return "Ще не було"

    try:
        return datetime.fromisoformat(value).strftime(
            "%d.%m.%Y %H:%M:%S"
        )
    except ValueError:
        return value


def duration_text(seconds):
    seconds = max(0, int(seconds))

    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)

    parts = []

    if days:
        parts.append(f"{days} д.")
    if hours:
        parts.append(f"{hours} год.")
    if minutes:
        parts.append(f"{minutes} хв.")

    if not parts:
        parts.append(f"{seconds} сек.")

    return " ".join(parts)


def elapsed_since(value):
    if not value:
        return "Ще не було"

    dt = datetime.fromisoformat(value)

    return duration_text(
        (now() - dt).total_seconds()
    )


# ============================================================
# INITIALIZATION
# ============================================================

def setup():
    DATABASE_DIR.mkdir(exist_ok=True)
    LOG_DIR.mkdir(exist_ok=True)

    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s: %(message)s",
    )

    with open(CONFIG_FILE, "r", encoding="utf-8") as file:
        config = json.load(file)

    for key in (
        "telegram_bot_token",
        "telegram_chat_id",
        "telegram_command_chat_id",
    ):
        if not config.get(key):
            raise ValueError(
                f"Не заповнено параметр config.json: {key}"
            )

    try:
        command_chat_id = int(config["telegram_command_chat_id"])
    except (TypeError, ValueError) as error:
        raise ValueError(
            "telegram_command_chat_id має бути числовим ID приватного чату"
        ) from error

    if command_chat_id <= 0:
        raise ValueError(
            "telegram_command_chat_id має бути додатним ID приватного чату"
        )

    return config


# ============================================================
# DATABASE
# ============================================================

def connect_database():
    connection = sqlite3.connect(
        DATABASE_FILE,
        timeout=30,
    )

    connection.row_factory = sqlite3.Row

    connection.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            event_time TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS current_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            power TEXT,
            internet TEXT,
            last_update TEXT
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_text TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)

    connection.execute("""
        CREATE TABLE IF NOT EXISTS command_outbox (
            update_id INTEGER PRIMARY KEY,
            message_text TEXT NOT NULL,
            send_to_channel INTEGER NOT NULL,
            show_keyboard INTEGER NOT NULL,
            private_sent INTEGER NOT NULL DEFAULT 0,
            channel_sent INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)

    connection.commit()

    return connection


def get_setting(connection, key):
    row = connection.execute(
        "SELECT value FROM settings WHERE key = ?",
        (key,),
    ).fetchone()

    return row["value"] if row else None


def set_setting(connection, key, value):
    connection.execute("""
        INSERT INTO settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET
            value = excluded.value
    """, (key, str(value)))

    connection.commit()


def get_previous_state(connection):
    row = connection.execute(
        "SELECT power, internet FROM current_state WHERE id = 1"
    ).fetchone()

    if row is None:
        return None, None

    return row["power"], row["internet"]


def get_events(connection, event_type):
    return connection.execute("""
        SELECT event_time
        FROM events
        WHERE event_type = ?
        ORDER BY id DESC
    """, (event_type,)).fetchall()


# ============================================================
# BATTERY
# ============================================================

def get_battery_status():
    result = subprocess.run(
        ["termux-battery-status"],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )

    return json.loads(result.stdout)


def get_power_state(battery):
    plugged = battery.get("plugged")

    if plugged in (
        "PLUGGED_AC",
        "PLUGGED_USB",
        "PLUGGED_WIRELESS",
    ):
        return "CONNECTED"

    if plugged == "UNPLUGGED":
        return "DISCONNECTED"

    logging.warning(
        "Unknown battery plugged value: %r",
        plugged,
    )

    return None


# ============================================================
# INTERNET
# ============================================================

def check_internet(timeout):
    test_servers = [
        ("https://connectivitycheck.gstatic.com/generate_204", 204),
        ("https://www.cloudflare.com/cdn-cgi/trace", 200),
    ]

    for url, expected_status in test_servers:
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "PowerMonitor/1.0"},
            )

            with urllib.request.urlopen(request, timeout=min(timeout, 5)) as response:
                status = response.getcode()
                final_url = response.geturl()

        except urllib.error.HTTPError as error:
            status = error.code
            final_url = error.geturl()
            error.close()

        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
        ) as error:
            logging.info(
                "Internet test failed for %s: %s",
                url,
                error,
            )
            continue

        except Exception:
            logging.exception(
                "Unexpected internet check error: %s",
                url,
            )
            return None

        if status != expected_status or final_url != url:
            logging.warning(
                "Internet test failed for %s: expected HTTP %s at %s, "
                "got HTTP %s at %s",
                url,
                expected_status,
                url,
                status,
                final_url,
            )
            continue

        return True

    return False


# ============================================================
# TELEGRAM
# ============================================================

class TelegramAPIError(RuntimeError):
    pass


class TelegramClient:
    REPLY_KEYBOARD = {
        "keyboard": [
            ["📊 Статус", "📅 Сьогодні"],
            ["📆 Тиждень", "🗓 Місяць"],
            ["📈 Рік", "📚 Історія"],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }

    def __init__(self, token, chat_id, timeout):
        self.chat_id = chat_id
        self.timeout = timeout

        self.base_url = (
            f"https://api.telegram.org/bot{token}/"
        )

    def request(self, method, data, timeout=None):
        url = self.base_url + method

        encoded_data = urllib.parse.urlencode(
            data
        ).encode("utf-8")

        request = urllib.request.Request(
            url,
            data=encoded_data,
            method="POST",
        )

        try:
            with urllib.request.urlopen(
                request,
                timeout=timeout or self.timeout,
            ) as response:
                result = json.loads(
                    response.read().decode("utf-8")
                )
        except urllib.error.HTTPError as error:
            try:
                result = json.loads(error.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise TelegramAPIError(
                    f"Telegram HTTP {error.code}: {error.reason}"
                ) from error

            if isinstance(result, dict):
                raise TelegramAPIError(
                    result.get(
                        "description",
                        f"Telegram HTTP {error.code}",
                    )
                ) from error

            raise TelegramAPIError(
                f"Telegram HTTP {error.code}: invalid error response"
            ) from error

        if not isinstance(result, dict):
            raise TelegramAPIError("Invalid Telegram API response")

        if not result.get("ok"):
            raise TelegramAPIError(
                result.get("description", "Telegram API error")
            )

        return result["result"]

    def send_message(self, text, timeout=None):
        return self.send_message_to(
            self.chat_id,
            text,
            timeout=timeout,
        )

    def send_message_to(
        self,
        chat_id,
        text,
        timeout=None,
        reply_markup=None,
    ):
        data = {
            "chat_id": chat_id,
            "text": text,
        }
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(
                reply_markup,
                ensure_ascii=False,
            )

        result = self.request(
            "sendMessage",
            data,
            timeout=timeout,
        )

        return result["message_id"]

    def get_updates(self, offset):
        data = {
            "timeout": 0,
            "limit": 1,
            "allowed_updates": json.dumps(["message"]),
        }
        if offset is not None:
            data["offset"] = offset
        updates = self.request(
            "getUpdates",
            data,
            timeout=min(self.timeout, 5),
        )
        if not isinstance(updates, list):
            raise TelegramAPIError("Telegram getUpdates returned an invalid result")
        return updates

# ============================================================
# EVENT DURATIONS
# ============================================================

def get_interval_info(
    connection,
    lost_type,
    restored_type,
    connected,
):
    lost_events = get_events(connection, lost_type)
    restored_events = get_events(connection, restored_type)

    last_lost = (
        lost_events[0]["event_time"]
        if lost_events else None
    )

    last_restored = (
        restored_events[0]["event_time"]
        if restored_events else None
    )

    if connected is None:
        lost_duration = "Стан невідомий"
        restored_duration = "Стан невідомий"

    elif last_lost:
        if connected:
            next_restore = connection.execute("""
                SELECT event_time
                FROM events
                WHERE event_type = ?
                AND event_time > ?
                ORDER BY id ASC
                LIMIT 1
            """, (restored_type, last_lost)).fetchone()

            if next_restore:
                seconds = (
                    datetime.fromisoformat(
                        next_restore["event_time"]
                    )
                    - datetime.fromisoformat(last_lost)
                ).total_seconds()

                lost_duration = duration_text(seconds)

            else:
                lost_duration = (
                    "Триває: " + elapsed_since(last_lost)
                )

        else:
            lost_duration = (
                "Триває: " + elapsed_since(last_lost)
            )

    else:
        lost_duration = "Ще не було"

    if connected is None:
        pass

    elif last_restored:
        if not connected:
            next_loss = connection.execute("""
                SELECT event_time
                FROM events
                WHERE event_type = ?
                AND event_time > ?
                ORDER BY id ASC
                LIMIT 1
            """, (lost_type, last_restored)).fetchone()

            if next_loss:
                seconds = (
                    datetime.fromisoformat(
                        next_loss["event_time"]
                    )
                    - datetime.fromisoformat(last_restored)
                ).total_seconds()

                restored_duration = duration_text(seconds)

            else:
                restored_duration = "Невідомо"

        else:
            restored_duration = (
                "Триває: " + elapsed_since(last_restored)
            )

    else:
        restored_duration = "Ще не було"

    return {
        "last_lost": time_text(last_lost),
        "lost_duration": lost_duration,
        "last_restored": time_text(last_restored),
        "restored_duration": restored_duration,
    }


# ============================================================
# MESSAGE FORMATTING
# ============================================================

def format_status(connection, battery, power, internet):
    power_info = get_interval_info(
        connection,
        "POWER_LOST",
        "POWER_RESTORED",
        power == "CONNECTED" if power else None,
    )

    internet_info = get_interval_info(
        connection,
        "INTERNET_LOST",
        "INTERNET_RESTORED",
        (
            internet == "CONNECTED"
            if internet in ("CONNECTED", "DISCONNECTED")
            else None
        ),
    )

    power_icon = (
        "🟢" if power == "CONNECTED"
        else "🔴" if power == "DISCONNECTED"
        else "⚪"
    )

    internet_icon = (
        "🟢" if internet == "CONNECTED"
        else "🔴" if internet == "DISCONNECTED"
        else "⚪"
    )

    battery = battery or {}

    percentage = battery.get("percentage", "Невідомо")

    temperature = battery.get("temperature")
    voltage = battery.get("voltage")
    current = battery.get("current")

    temperature_text = (
        f"{temperature} °C"
        if temperature is not None
        else "Невідомо"
    )

    voltage_text = (
        f"{voltage / 1000:.2f} В"
        if isinstance(voltage, (int, float))
        else "Невідомо"
    )

    current_text = (
        f"{current / 1000:.1f} мА"
        if isinstance(current, (int, float))
        else "Невідомо"
    )

    lines = [
        "📊 СТАН СИСТЕМИ",
        "",
        f"{power_icon} Електроживлення: {power or 'UNKNOWN'}",
        f"Останнє відключення: {power_info['last_lost']}",
        f"Тривалість відключення: {power_info['lost_duration']}",
        f"Останнє увімкнення: {power_info['last_restored']}",
        f"Тривалість роботи від мережі: {power_info['restored_duration']}",
        "",
        f"{internet_icon} Інтернет: {internet or 'UNKNOWN'}",
        f"Останнє зникнення зв'язку: {internet_info['last_lost']}",
        f"Тривалість відсутності інтернету: {internet_info['lost_duration']}",
        f"Останнє відновлення зв'язку: {internet_info['last_restored']}",
        f"Тривалість роботи інтернету: {internet_info['restored_duration']}",
        "",
        "🔋 БАТАРЕЯ",
        f"Заряд: {percentage}%",
        f"Температура: {temperature_text}",
        f"Напруга: {voltage_text}",
        f"Струм: {current_text}",
        f"Стан батареї: {battery.get('status', 'Невідомо')}",
        f"Здоров'я батареї: {battery.get('health', 'Невідомо')}",
        f"Підключення: {battery.get('plugged', 'Невідомо')}",
        "",
        f"🕒 Оновлено: {now().strftime('%d.%m.%Y %H:%M:%S')}",
    ]

    return "\n".join(lines)


def event_title(event_type):
    titles = {
        "POWER_LOST": "🔴 ЗНИКЛО ЕЛЕКТРОЖИВЛЕННЯ",
        "POWER_RESTORED": "🟢 ЕЛЕКТРОЖИВЛЕННЯ З'ЯВИЛОСЯ",
        "INTERNET_LOST": "🔴 ЗНИК ІНТЕРНЕТ",
        "INTERNET_RESTORED": "🟢 ІНТЕРНЕТ ВІДНОВЛЕНО",
    }

    return titles[event_type]


def parse_event_time(value):
    event_time = datetime.fromisoformat(value)
    if event_time.tzinfo is None:
        return event_time.astimezone()
    return event_time.astimezone()


def report_period(command, reference=None):
    current_time = reference or now()
    current_date = current_time.date()

    if command == "/today":
        first_day = current_date
        next_day = first_day + timedelta(days=1)
        title = "сьогодні"
    elif command == "/week":
        first_day = current_date - timedelta(days=current_date.weekday())
        next_day = first_day + timedelta(days=7)
        title = "цього тижня (з понеділка)"
    elif command == "/month":
        first_day = current_date.replace(day=1)
        if first_day.month == 12:
            next_day = first_day.replace(year=first_day.year + 1, month=1)
        else:
            next_day = first_day.replace(month=first_day.month + 1)
        title = "цього місяця"
    elif command == "/year":
        first_day = current_date.replace(month=1, day=1)
        next_day = first_day.replace(year=first_day.year + 1)
        title = "цього року"
    else:
        raise ValueError(f"Unknown report period: {command}")

    start = datetime.combine(first_day, datetime.min.time()).astimezone()
    next_start = datetime.combine(next_day, datetime.min.time()).astimezone()
    return start, min(next_start, current_time), title


def period_statistics(
    connection,
    lost_type,
    restored_type,
    current_state,
    period_start,
    period_end,
):
    rows = connection.execute(
        """
        SELECT event_type, event_time
        FROM events
        WHERE event_type IN (?, ?)
        ORDER BY id ASC
        """,
        (lost_type, restored_type),
    ).fetchall()

    intervals = []
    active_start = None
    loss_count = 0
    restoration_count = 0

    for row in rows:
        event_time = parse_event_time(row["event_time"])
        if not period_start <= event_time < period_end:
            in_period = False
        else:
            in_period = True

        if row["event_type"] == lost_type:
            if in_period:
                loss_count += 1
            if active_start is None:
                active_start = event_time
        else:
            if in_period:
                restoration_count += 1
            if active_start is not None:
                intervals.append((active_start, event_time))
                active_start = None

    incomplete = False
    if active_start is not None:
        if current_state == "DISCONNECTED":
            intervals.append((active_start, period_end))
        elif active_start < period_end:
            incomplete = True
    elif current_state == "DISCONNECTED":
        incomplete = True

    total_seconds = 0
    for interval_start, interval_end in intervals:
        overlap_start = max(interval_start, period_start)
        overlap_end = min(interval_end, period_end)
        if overlap_end > overlap_start:
            total_seconds += (overlap_end - overlap_start).total_seconds()

    return {
        "loss_count": loss_count,
        "restoration_count": restoration_count,
        "duration_seconds": total_seconds,
        "incomplete": incomplete,
    }


def format_period_report(connection, command):
    period_start, period_end, title = report_period(command)
    current_power, current_internet = get_previous_state(connection)
    monitoring_started_at = get_setting(
        connection,
        "monitoring_started_at",
    )

    power = period_statistics(
        connection,
        "POWER_LOST",
        "POWER_RESTORED",
        current_power,
        period_start,
        period_end,
    )
    internet = period_statistics(
        connection,
        "INTERNET_LOST",
        "INTERNET_RESTORED",
        current_internet,
        period_start,
        period_end,
    )

    coverage_start = (
        parse_event_time(monitoring_started_at)
        if monitoring_started_at
        else None
    )
    if coverage_start is None or coverage_start > period_start:
        power["incomplete"] = True
        internet["incomplete"] = True
        coverage_note = (
            "ℹ️ Повна історія за весь період відсутня; "
            f"моніторинг ведеться з {time_text(monitoring_started_at)}."
            if coverage_start is not None
            else "ℹ️ Початок збереженої історії моніторингу невідомий."
        )
    else:
        coverage_note = None

    power_duration = duration_text(power["duration_seconds"])
    internet_duration = duration_text(internet["duration_seconds"])
    if power["incomplete"]:
        power_duration = "неповна історія; відома тривалість: " + power_duration
    if internet["incomplete"]:
        internet_duration = "неповна історія; відома тривалість: " + internet_duration

    lines = [
        f"📊 ЗВІТ ЗА {title.upper()}",
        "",
        f"🔌 Відключень електроживлення: {power['loss_count']}",
        f"Тривалість відключень: {power_duration}",
        f"Відновлень електроживлення: {power['restoration_count']}",
        "",
        f"📶 Зникнень інтернету: {internet['loss_count']}",
        f"Тривалість без інтернету: {internet_duration}",
        f"Відновлень інтернету: {internet['restoration_count']}",
    ]
    if coverage_note:
        lines.extend(["", coverage_note])
    return "\n".join(lines)


def history_event_duration(connection, event):
    event_type = event["event_type"]
    event_time = parse_event_time(event["event_time"])

    if event_type in ("POWER_LOST", "INTERNET_LOST"):
        restored_type = (
            "POWER_RESTORED"
            if event_type == "POWER_LOST"
            else "INTERNET_RESTORED"
        )
        paired = connection.execute(
            """
            SELECT event_time FROM events
            WHERE event_type = ? AND id > ?
            ORDER BY id ASC LIMIT 1
            """,
            (restored_type, event["id"]),
        ).fetchone()
        if paired:
            end_time = parse_event_time(paired["event_time"])
        else:
            current_power, current_internet = get_previous_state(connection)
            current_value = (
                current_power
                if event_type.startswith("POWER_")
                else current_internet
            )
            if current_value != "DISCONNECTED":
                return None
            end_time = now()
        return duration_text((end_time - event_time).total_seconds())

    lost_type = (
        "POWER_LOST"
        if event_type == "POWER_RESTORED"
        else "INTERNET_LOST"
    )
    paired = connection.execute(
        """
        SELECT event_time FROM events
        WHERE event_type = ? AND id < ?
        ORDER BY id DESC LIMIT 1
        """,
        (lost_type, event["id"]),
    ).fetchone()
    if not paired:
        return None
    start_time = parse_event_time(paired["event_time"])
    return duration_text((event_time - start_time).total_seconds())


def format_history(connection):
    events = connection.execute(
        """
        SELECT id, event_type, event_time
        FROM events
        ORDER BY id DESC
        LIMIT 20
        """
    ).fetchall()

    if not events:
        return "Історія подій порожня."

    titles = {
        "POWER_LOST": "Зникло електроживлення",
        "POWER_RESTORED": "Відновилось електроживлення",
        "INTERNET_LOST": "Зник інтернет",
        "INTERNET_RESTORED": "Відновився інтернет",
    }
    lines = ["🗂 ОСТАННІ 20 ПОДІЙ", ""]
    for event in events:
        event_time = time_text(event["event_time"])
        title = titles.get(event["event_type"], event["event_type"])
        duration = history_event_duration(connection, event)
        suffix = f" — тривалість: {duration}" if duration else ""
        lines.append(f"{event_time} — {title}{suffix}")
    return "\n".join(lines)


COMMANDS = {
    "/status",
    "/today",
    "/week",
    "/month",
    "/year",
    "/history",
}

COMMAND_BUTTONS = {
    "📊 Статус": "/status",
    "📅 Сьогодні": "/today",
    "📆 Тиждень": "/week",
    "🗓 Місяць": "/month",
    "📈 Рік": "/year",
    "📚 Історія": "/history",
}


def command_response(connection, command, battery, power, internet):
    if command == "/status":
        return format_status(connection, battery, power, internet)
    if command == "/history":
        return format_history(connection)
    return format_period_report(connection, command)


def process_telegram_updates(
    connection,
    telegram,
    command_chat_id,
    battery,
    power,
    internet,
):
    saved_offset = get_setting(connection, "telegram_update_offset")
    offset = int(saved_offset) if saved_offset is not None else None
    updates = telegram.get_updates(offset)

    for update in updates:
        update_id = update.get("update_id")
        if not isinstance(update_id, int):
            logging.warning("Ignoring Telegram update without a valid update_id")
            continue
        if offset is not None and update_id < offset:
            continue

        response = None
        send_to_channel = False
        show_keyboard = False
        message = update.get("message")
        if isinstance(message, dict):
            chat = message.get("chat")
            sender = message.get("from")
            text = message.get("text")
            if (
                isinstance(chat, dict)
                and isinstance(sender, dict)
                and chat.get("type") == "private"
                and chat.get("id") == command_chat_id
                and sender.get("id") == command_chat_id
                and isinstance(text, str)
            ):
                command_text = COMMAND_BUTTONS.get(text, text)
                command = (
                    command_text.split(maxsplit=1)[0]
                    .split("@", maxsplit=1)[0]
                    .lower()
                    if command_text.startswith("/")
                    else None
                )
                if command == "/start":
                    response = (
                        "Power Monitor готовий. Оберіть команду "
                        "за допомогою кнопок нижче."
                    )
                    show_keyboard = True
                elif command in COMMANDS:
                    response = command_response(
                        connection,
                        command,
                        battery,
                        power,
                        internet,
                    )
                    send_to_channel = True
                    show_keyboard = True

        if response is not None:
            connection.execute(
                """
                INSERT OR IGNORE INTO command_outbox (
                    update_id,
                    message_text,
                    send_to_channel,
                    show_keyboard,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    update_id,
                    response,
                    int(send_to_channel),
                    int(show_keyboard),
                    now().isoformat(timespec="seconds"),
                ),
            )
            connection.commit()

        set_setting(
            connection,
            "telegram_update_offset",
            update_id + 1,
        )
        offset = update_id + 1


def send_pending_command_responses(connection, telegram, command_chat_id):
    rows = connection.execute(
        """
        SELECT update_id, message_text, send_to_channel, show_keyboard,
               private_sent, channel_sent
        FROM command_outbox
        ORDER BY update_id ASC
        """
    ).fetchall()

    for row in rows:
        private_sent = bool(row["private_sent"])
        channel_sent = bool(row["channel_sent"])

        if not private_sent:
            try:
                telegram.send_message_to(
                    command_chat_id,
                    row["message_text"],
                    timeout=min(telegram.timeout, 5),
                    reply_markup=(
                        telegram.REPLY_KEYBOARD
                        if row["show_keyboard"]
                        else None
                    ),
                )
                connection.execute(
                    """
                    UPDATE command_outbox
                    SET private_sent = 1
                    WHERE update_id = ?
                    """,
                    (row["update_id"],),
                )
                connection.commit()
                private_sent = True
            except Exception:
                logging.exception(
                    "Could not send command response to private chat"
                )

        if row["send_to_channel"] and not channel_sent:
            try:
                telegram.send_message(
                    row["message_text"],
                    timeout=min(telegram.timeout, 5),
                )
                connection.execute(
                    """
                    UPDATE command_outbox
                    SET channel_sent = 1
                    WHERE update_id = ?
                    """,
                    (row["update_id"],),
                )
                connection.commit()
                channel_sent = True
            except Exception:
                logging.exception(
                    "Could not send command response to monitoring channel"
                )

        pending = connection.execute(
            """
            SELECT send_to_channel, private_sent, channel_sent
            FROM command_outbox
            WHERE update_id = ?
            """,
            (row["update_id"],),
        ).fetchone()
        if (
            pending is not None
            and pending["private_sent"]
            and (
                not pending["send_to_channel"]
                or pending["channel_sent"]
            )
        ):
            connection.execute(
                "DELETE FROM command_outbox WHERE update_id = ?",
                (row["update_id"],),
            )
            connection.commit()


# ============================================================
# ATOMIC EVENT + OUTBOX TRANSACTION
# ============================================================

def process_changes(
    connection,
    battery,
    new_power,
    new_internet,
):
    old_power, old_internet = get_previous_state(connection)

    power = new_power if new_power is not None else old_power

    internet = (
        "CONNECTED" if new_internet is True
        else "DISCONNECTED" if new_internet is False
        else old_internet
    )

    events = []

    if (
        new_power is not None
        and old_power is not None
        and old_power != new_power
    ):
        events.append(
            "POWER_RESTORED"
            if new_power == "CONNECTED"
            else "POWER_LOST"
        )

    if (
        new_internet is not None
        and old_internet is not None
        and old_internet != internet
    ):
        events.append(
            "INTERNET_RESTORED"
            if internet == "CONNECTED"
            else "INTERNET_LOST"
        )

    try:
        connection.execute("BEGIN IMMEDIATE")

        event_time = now().isoformat(timespec="seconds")

        for event in events:
            connection.execute("""
                INSERT INTO events (event_type, event_time)
                VALUES (?, ?)
            """, (event, event_time))

        connection.execute("""
            INSERT INTO current_state (
                id, power, internet, last_update
            )
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                power = excluded.power,
                internet = excluded.internet,
                last_update = excluded.last_update
        """, (
            power,
            internet,
            event_time,
        ))

        for event in events:
            text = (
                event_title(event)
                + "\n\n"
                + format_status(
                    connection,
                    battery,
                    power,
                    internet,
                )
            )

            connection.execute("""
                INSERT INTO outbox (message_text, created_at)
                VALUES (?, ?)
            """, (
                text,
                event_time,
            ))

        connection.commit()

    except Exception:
        connection.rollback()
        raise

    for event in events:
        logging.info("State changed: %s", event)

    return power, internet


# ============================================================
# OUTBOX
# ============================================================

def send_pending_messages(connection, telegram):
    rows = connection.execute("""
        SELECT id, message_text
        FROM outbox
        ORDER BY id ASC
    """).fetchall()

    for row in rows:
        try:
            telegram.send_message(row["message_text"])

            connection.execute(
                "DELETE FROM outbox WHERE id = ?",
                (row["id"],),
            )

            connection.commit()

            logging.info(
                "Queued message sent: %s",
                row["id"],
            )

        except Exception:
            logging.exception(
                "Could not send queued message"
            )
            break


# ============================================================
# MAIN
# ============================================================

def main():
    config = setup()
    connection = connect_database()
    if get_setting(connection, "monitoring_started_at") is None:
        set_setting(
            connection,
            "monitoring_started_at",
            now().isoformat(timespec="seconds"),
        )

    poll_interval = config.get(
        "poll_interval_seconds", 30
    )

    retry_delay = config.get(
        "retry_delay_seconds", 15
    )

    timeout = config.get(
        "request_timeout_seconds", 30
    )

    telegram = TelegramClient(
        config["telegram_bot_token"],
        config["telegram_chat_id"],
        timeout,
    )
    command_chat_id = int(config["telegram_command_chat_id"])

    logging.info("Power Monitor started")

    print("Power Monitor запущено.")
    print("Для зупинки натисни Ctrl+C.")

    try:
        while True:

            # Перевіряємо інтернет незалежно від батареї.
            internet_result = check_internet(timeout)

            battery = None
            power_result = None

            # Помилка батареї не повинна зупиняти інші перевірки.
            try:
                battery = get_battery_status()
                power_result = get_power_state(battery)

            except Exception:
                logging.exception(
                    "Could not read battery status"
                )

            try:
                power, internet = process_changes(
                    connection,
                    battery,
                    power_result,
                    internet_result,
                )

                command_internet = (
                    "CONNECTED" if internet_result is True
                    else "DISCONNECTED" if internet_result is False
                    else None
                )
                try:
                    process_telegram_updates(
                        connection,
                        telegram,
                        command_chat_id,
                        battery,
                        power_result,
                        command_internet,
                    )
                except Exception:
                    logging.exception("Could not process Telegram commands")

                try:
                    send_pending_command_responses(
                        connection,
                        telegram,
                        command_chat_id,
                    )
                except Exception:
                    logging.exception(
                        "Could not deliver pending Telegram command responses"
                    )

                print(
                    f"{now().isoformat(timespec='seconds')} | "
                    f"Power: {power or 'UNKNOWN'} | "
                    f"Internet: {internet or 'UNKNOWN'} | "
                    f"Battery: "
                    f"{battery.get('percentage') if battery else 'UNKNOWN'}%"
                )

                if internet_result is True:
                    send_pending_messages(
                        connection,
                        telegram,
                    )

            except Exception:
                logging.exception(
                    "Monitoring cycle error"
                )

            time.sleep(
                poll_interval
                if internet_result is True
                else retry_delay
            )

    except KeyboardInterrupt:
        print("\nМонітор зупинено.")
        logging.info("Power Monitor stopped")

    finally:
        connection.close()


if __name__ == "__main__":
    main()
