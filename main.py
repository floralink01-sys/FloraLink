import asyncio
import base64
import io
import logging
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

try:
    from openai import AsyncOpenAI
except ImportError:  # the bot still works without photo recognition
    AsyncOpenAI = None

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("floralink")


# =====================================
# SETTINGS
# =====================================

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEVICE_API_KEY = os.getenv("DEVICE_API_KEY")

# On Render set DB_PATH to a path on a persistent disk (e.g. /data/flora.db)
DB_PATH = os.getenv("DB_PATH", "flora.db")

# RAW -> percent calibration (adjust after real tests)
DRY_RAW = int(os.getenv("DRY_RAW", "75"))     # 0 %
WET_RAW = int(os.getenv("WET_RAW", "600"))    # 100 %

# Hourly schedule. The device wakes every 20 min, so a measurement is
# considered "due" 10 min before the exact hour mark.
SCHEDULE_STEP = timedelta(minutes=60)
SCHEDULE_TOLERANCE = timedelta(minutes=10)

DEFAULT_PLANT = "Monstera"
DEFAULT_MIN = 35.0
DEFAULT_MAX = 55.0

LOCAL_TZ = ZoneInfo(os.getenv("BOT_TIMEZONE", "Europe/Riga"))

# Vision model: any OpenAI-compatible API
VISION_API_KEY = os.getenv("VISION_API_KEY") or os.getenv("OPENAI_API_KEY")
VISION_BASE_URL = os.getenv("VISION_BASE_URL") or None   # None = OpenAI
VISION_MODEL = os.getenv("VISION_MODEL", "gpt-4o-mini")

bot = Bot(token=TELEGRAM_BOT_TOKEN) if TELEGRAM_BOT_TOKEN else None
dp = Dispatcher()

vision_client = None
if AsyncOpenAI and VISION_API_KEY:
    vision_client = AsyncOpenAI(
        api_key=VISION_API_KEY,
        base_url=VISION_BASE_URL,
        timeout=60,
    )


# =====================================
# HELPERS
# =====================================

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    # Always the same format, so string comparison works
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def fmt_local(value: Optional[str]) -> str:
    if not value:
        return "—"
    return parse_iso(value).astimezone(LOCAL_TZ).strftime("%d.%m %H:%M")


def raw_to_percent(raw: int) -> float:
    if WET_RAW == DRY_RAW:
        return 0.0
    percent = (raw - DRY_RAW) / (WET_RAW - DRY_RAW) * 100
    return round(max(0.0, min(100.0, percent)), 1)


def moisture_state(moisture: float, min_m: float, max_m: float) -> str:
    if moisture < min_m:
        return "low"
    if moisture > max_m:
        return "high"
    return "ok"


STATE_TEXT = {
    "ok": "Normal",
    "low": "Below normal",
    "high": "Above normal",
}


def normalize_device_id(value: str) -> str:
    device_id = (value or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{1,32}", device_id):
        raise HTTPException(status_code=400, detail="Invalid device ID")
    return device_id


def advance_schedule(next_iso: Optional[str], measured_at: datetime) -> datetime:
    """Next hourly slot. The hourly grid is not shifted by extra measurements."""
    if not next_iso:
        return measured_at + SCHEDULE_STEP

    next_at = parse_iso(next_iso)

    # Device was offline for a long time: start a new grid
    if measured_at - next_at > SCHEDULE_STEP:
        return measured_at + SCHEDULE_STEP

    while next_at - SCHEDULE_TOLERANCE <= measured_at:
        next_at += SCHEDULE_STEP

    return next_at


# =====================================
# DATABASE
# =====================================

@contextmanager
def get_db():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row

    try:
        yield db
        db.commit()
    finally:
        db.close()


def init_db():
    with get_db() as db:

        db.execute("""
                   CREATE TABLE IF NOT EXISTS devices (
                                                          device_id TEXT PRIMARY KEY,
                                                          chat_id INTEGER,
                                                          plant_name TEXT DEFAULT 'Monstera',
                                                          min_moisture REAL DEFAULT 35,
                                                          max_moisture REAL DEFAULT 55,
                                                          last_raw INTEGER,
                                                          last_moisture REAL,
                                                          updated_at TEXT,
                                                          pending_measure INTEGER DEFAULT 0,
                                                          next_measure_at TEXT,
                                                          alert_state TEXT DEFAULT 'ok'
                   )
                   """)

        # Upgrade an older database without losing data
        columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(devices)").fetchall()
        }

        new_columns = {
            "min_moisture": "REAL DEFAULT 35",
            "max_moisture": "REAL DEFAULT 55",
            "last_raw": "INTEGER",
            "pending_measure": "INTEGER DEFAULT 0",
            "next_measure_at": "TEXT",
            "alert_state": "TEXT DEFAULT 'ok'",
        }

        for name, definition in new_columns.items():
            if name not in columns:
                db.execute(f"ALTER TABLE devices ADD COLUMN {name} {definition}")

        if "raw" in columns:
            db.execute("""
                       UPDATE devices
                       SET last_raw = raw
                       WHERE last_raw IS NULL AND raw IS NOT NULL
                       """)

        db.execute("""
                   CREATE TABLE IF NOT EXISTS measurements (
                                                               id INTEGER PRIMARY KEY AUTOINCREMENT,
                                                               device_id TEXT NOT NULL,
                                                               raw INTEGER NOT NULL,
                                                               moisture REAL NOT NULL,
                                                               measured_at TEXT NOT NULL,
                                                               measurement_type TEXT NOT NULL
                   )
                   """)

        db.execute("""
                   CREATE INDEX IF NOT EXISTS idx_measurements_device_time
                       ON measurements (device_id, measured_at)
                   """)

        db.execute("""
                   CREATE TABLE IF NOT EXISTS users (
                                                        chat_id INTEGER PRIMARY KEY,
                                                        device_id TEXT,
                                                        created_at TEXT
                   )
                   """)


def get_user_device(db, chat_id: int):
    return db.execute(
        "SELECT * FROM devices WHERE chat_id = ?", (chat_id,)
    ).fetchone()


def device_range(device) -> tuple:
    min_m = device["min_moisture"]
    max_m = device["max_moisture"]
    return (
        DEFAULT_MIN if min_m is None else min_m,
        DEFAULT_MAX if max_m is None else max_m,
    )


# =====================================
# TELEGRAM: START
# =====================================

@dp.message(Command("start"))
async def start_command(message: Message):

    with get_db() as db:
        db.execute("""
                   INSERT OR IGNORE INTO users (chat_id, created_at)
            VALUES (?, ?)
                   """, (message.chat.id, iso(now_utc())))

    await message.answer(
        "Hello! This is FloraLink — I monitor the soil moisture "
        "of your indoor plant.\n\n"
        "Commands:\n"
        "/bind FL-001 — link a device\n"
        "/status — request a new measurement\n"
        "/unbind — unlink a device\n\n"
        "Send a photo of your plant, and I will identify it and select "
        "a suitable moisture range.\n\n"
        "I only send notifications when the moisture level is outside the target range."
    )


# =====================================
# TELEGRAM: BIND / UNBIND
# =====================================

@dp.message(Command("bind"))
async def bind_command(message: Message):

    parts = (message.text or "").split(maxsplit=1)

    if len(parts) != 2:
        await message.answer("Command format:\n/bind FL-001")
        return

    device_id = parts[1].strip().upper()
    chat_id = message.chat.id

    with get_db() as db:

        mine = get_user_device(db, chat_id)
        device = db.execute(
            "SELECT * FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()

        if mine and mine["device_id"] == device_id:
            reply = f"Device {device_id} is already linked to your account."

        elif mine:
            reply = (
                f"Device "
                f"{mine['device_id']} is already linked to your account. One account can be linked to one device.\n"
                "To link another device, send /unbind first."
            )

        elif not device or device["updated_at"] is None:
            reply = (
                f"Device {device_id} was not found.\n\n"
                "Turn on the sensor and wait for its first measurement "
                "(it is sent immediately after startup), then "
                "try the command again."
            )

        elif device["chat_id"] and device["chat_id"] != chat_id:
            reply = (
                f"Device {device_id} is already linked to another "
                "user."
            )

        else:
            db.execute(
                "UPDATE devices SET chat_id = ?, alert_state = 'ok' "
                "WHERE device_id = ?",
                (chat_id, device_id),
            )
            db.execute("""
                       INSERT INTO users (chat_id, device_id, created_at)
                       VALUES (?, ?, ?)
                           ON CONFLICT(chat_id) DO UPDATE SET device_id = excluded.device_id
                       """, (chat_id, device_id, iso(now_utc())))

            min_m, max_m = device_range(device)
            reply = (
                f"Device {device_id} linked successfully!\n\n"
                f"Plant: {device['plant_name'] or DEFAULT_PLANT}\n"
                f"Target moisture range: {min_m:.0f}–{max_m:.0f}%\n"
                f"Last measurement: {device['last_moisture']:.1f}% "
                f"({fmt_local(device['updated_at'])})\n\n"
                "To identify the plant and set its moisture range automatically, "
                "send a photo of it."
            )

    await message.answer(reply)


@dp.message(Command("unbind"))
async def unbind_command(message: Message):

    chat_id = message.chat.id

    with get_db() as db:
        device = get_user_device(db, chat_id)

        if not device:
            reply = "You do not have a linked device."
        else:
            db.execute("""
                       UPDATE devices
                       SET chat_id = NULL, pending_measure = 0, alert_state = 'ok'
                       WHERE device_id = ?
                       """, (device["device_id"],))
            db.execute(
                "UPDATE users SET device_id = NULL WHERE chat_id = ?",
                (chat_id,),
            )
            reply = f"Device {device['device_id']} unlinked."

    await message.answer(reply)


# =====================================
# TELEGRAM: STATUS
# =====================================

@dp.message(Command("status"))
async def status_command(message: Message):

    with get_db() as db:

        device = get_user_device(db, message.chat.id)

        if not device:
            reply = (
                "No device is linked to your account.\n"
                "Link a device using /bind FL-001"
            )

        else:
            # Several /status in a row create only one pending command
            cursor = db.execute("""
                                UPDATE devices
                                SET pending_measure = 1
                                WHERE device_id = ? AND pending_measure = 0
                                """, (device["device_id"],))

            last = ""
            if device["last_moisture"] is not None:
                last = (
                    f"\n\nLast known reading: "
                    f"{device['last_moisture']:.1f}% "
                    f"({fmt_local(device['updated_at'])})"
                )

            if cursor.rowcount:
                reply = (
                        "Request received. The sensor checks for commands every "
                        "20 minutes. The result will arrive within 20 minutes."
                        + last
                )
            else:
                reply = (
                        "A measurement request has already been sent and is waiting for "
                        "the sensor to wake up. You do not need to request another "
                        "measurement."
                        + last
                )

    await message.answer(reply)


# =====================================
# TELEGRAM: PLANT PHOTO
# =====================================

PLANT_PROMPT = (
    "Identify the indoor plant in the photo.\n"
    "Reply strictly in the following format:\n"
    "Plant: <name in English>\n"
    "Optimal soil moisture: <min>-<max>%\n"
    "Tips:\n"
    "1. <short care tip in English>\n"
    "2. <short care tip in English>\n"
    "Moisture must be given as a range, not a single number. "
    "If there is no plant in the photo, reply only: Plant: Unknown\n"
    "Keep the response brief, under 400 characters."
)


async def ask_vision(image_b64: str) -> str:
    response = await vision_client.chat.completions.create(
        model=VISION_MODEL,
        max_tokens=300,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": PLANT_PROMPT},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{image_b64}"
                    },
                },
            ],
        }],
    )
    return response.choices[0].message.content or ""


def parse_plant_answer(text: str):
    """Returns (name, min, max, tips) or None if the answer is unusable."""

    name_match = re.search(r"Plant:\s*(.+)", text, re.I)
    range_match = re.search(
        r"moisture[^\d]*(\d{1,3}(?:[.,]\d+)?)\s*(?:-|–|—|to)\s*"
        r"(\d{1,3}(?:[.,]\d+)?)",
        text,
        re.I,
    )

    if not name_match or not range_match:
        return None

    name = re.sub(r"[^\w\s\-'.()]", "", name_match.group(1)).strip()[:60]

    if not name or name.lower().startswith("unknown"):
        return None

    min_m = float(range_match.group(1).replace(",", "."))
    max_m = float(range_match.group(2).replace(",", "."))

    # Sanity check of the range given by the AI
    if not (0 <= min_m < max_m <= 100):
        return None
    if max_m - min_m < 10 or max_m - min_m > 60:
        return None

    tips_match = re.search(r"Tips?:\s*(.+)", text, re.I | re.S)
    tips = tips_match.group(1).strip()[:300] if tips_match else ""

    return name, min_m, max_m, tips


@dp.message(F.photo)
async def photo_handler(message: Message):

    with get_db() as db:
        device = get_user_device(db, message.chat.id)

    if not device:
        await message.answer(
            "First, link a device using /bind FL-001. "
            "The photo will be used for your linked device."
        )
        return

    if not vision_client:
        await message.answer(
            "Plant recognition is not configured yet "
            "(VISION_API_KEY is not set)."
        )
        return

    await message.answer("Identifying the plant…")

    try:
        buffer = io.BytesIO()
        await message.bot.download(message.photo[-1], destination=buffer)
        image_b64 = base64.b64encode(buffer.getvalue()).decode()

        answer = await ask_vision(image_b64)

    except Exception as error:
        log.error("Vision error: %s", error)
        await message.answer(
            "Could not connect to the plant recognition service. "
            "Please try again later."
        )
        return

    parsed = parse_plant_answer(answer)

    if not parsed:
        await message.answer(
            "Could not confidently identify the plant or determine its moisture range. "
            "Try taking a photo of the entire plant in good "
            "lighting. Your previous settings have been preserved."
        )
        return

    name, min_m, max_m, tips = parsed

    with get_db() as db:
        db.execute("""
                   UPDATE devices
                   SET plant_name = ?, min_moisture = ?, max_moisture = ?
                   WHERE device_id = ?
                   """, (name, min_m, max_m, device["device_id"]))

        current = ""
        if device["last_moisture"] is not None:
            state = moisture_state(device["last_moisture"], min_m, max_m)
            # Silent re-check so the next measurement doesn't repeat an alert
            db.execute(
                "UPDATE devices SET alert_state = ? WHERE device_id = ?",
                (state, device["device_id"]),
            )
            current = (
                f"\n\nCurrent moisture: {device['last_moisture']:.1f}% — "
                f"{STATE_TEXT[state]}"
            )

    await message.answer(
        f"Plant: {name}\n"
        f"Target soil moisture: {min_m:.0f}–{max_m:.0f}%\n\n"
        f"{tips}{current}"
    )


# =====================================
# FASTAPI DATA MODEL
# =====================================

class MoistureData(BaseModel):
    device_id: str
    raw: int = Field(ge=0, le=4095)
    api_key: Optional[str] = None
    type: str = "scheduled"                      # "scheduled" or "manual"
    age_s: int = Field(default=0, ge=0, le=7 * 24 * 3600)


# =====================================
# API KEY CHECK
# =====================================

def check_device_key(key) -> bool:

    if not DEVICE_API_KEY or not key:
        return False

    return secrets.compare_digest(
        key.encode(),
        DEVICE_API_KEY.encode()
    )


# =====================================
# FASTAPI APPLICATION
# =====================================

@asynccontextmanager
async def lifespan(app: FastAPI):

    init_db()

    polling_task = None

    if bot:
        polling_task = asyncio.create_task(
            dp.start_polling(bot)
        )

    yield

    if bot:
        await dp.stop_polling()

        if polling_task:
            await polling_task

        await bot.session.close()


app = FastAPI(
    title="FloraLink API",
    lifespan=lifespan
)


@app.get("/")
async def home():
    return {
        "project": "FloraLink",
        "status": "online"
    }


# =====================================
# ESP32: WHAT SHOULD I DO NOW?
# =====================================

@app.get("/api/command")
async def get_command(
        device_id: str,
        x_device_key: Optional[str] = Header(
            default=None,
            alias="X-Device-Key"
        )
):

    if not check_device_key(x_device_key):
        raise HTTPException(status_code=401, detail="Invalid device key")

    device_id = normalize_device_id(device_id)
    now = now_utc()

    with get_db() as db:

        device = db.execute("""
                            SELECT next_measure_at
                            FROM devices
                            WHERE device_id = ?
                            """, (device_id,)).fetchone()

        if not device:
            # Unknown device: ask for the first measurement
            return {"measure": True, "manual": False, "scheduled": True}

        # Atomic: only one wake-up can pick up the command
        cursor = db.execute("""
                            UPDATE devices
                            SET pending_measure = 0
                            WHERE device_id = ? AND pending_measure = 1
                            """, (device_id,))
        manual = cursor.rowcount > 0

        next_at = device["next_measure_at"]
        scheduled = (
                not next_at
                or now >= parse_iso(next_at) - SCHEDULE_TOLERANCE
        )

    return {
        "measure": manual or scheduled,
        "manual": manual,
        "scheduled": scheduled,
    }


# =====================================
# ESP32: RECEIVE MEASUREMENT
# =====================================

@app.post("/api/moisture")
async def receive_moisture(
        data: MoistureData,
        x_device_key: Optional[str] = Header(
            default=None,
            alias="X-Device-Key"
        )
):

    if not check_device_key(x_device_key or data.api_key):
        raise HTTPException(status_code=401, detail="Invalid device key")

    device_id = normalize_device_id(data.device_id)

    measured_at = now_utc() - timedelta(seconds=data.age_s)
    measured_iso = iso(measured_at)
    moisture = raw_to_percent(data.raw)
    mtype = "manual" if data.type == "manual" else "scheduled"

    chat_id = None
    text = None

    with get_db() as db:

        db.execute(
            "INSERT OR IGNORE INTO devices (device_id) VALUES (?)",
            (device_id,),
        )

        device = db.execute(
            "SELECT * FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()

        db.execute("""
                   INSERT INTO measurements
                       (device_id, raw, moisture, measured_at, measurement_type)
                   VALUES (?, ?, ?, ?, ?)
                   """, (device_id, data.raw, moisture, measured_iso, mtype))

        next_at = iso(advance_schedule(device["next_measure_at"], measured_at))

        is_latest = (
                device["updated_at"] is None
                or measured_iso >= device["updated_at"]
        )

        if not is_latest:
            # A delayed reading from the device's buffer: history only
            db.execute(
                "UPDATE devices SET next_measure_at = ? WHERE device_id = ?",
                (next_at, device_id),
            )

        else:
            min_m, max_m = device_range(device)
            plant = device["plant_name"] or DEFAULT_PLANT
            state = moisture_state(moisture, min_m, max_m)
            previous = device["alert_state"] or "ok"

            db.execute("""
                       UPDATE devices
                       SET last_raw = ?,
                           last_moisture = ?,
                           updated_at = ?,
                           next_measure_at = ?,
                           alert_state = ?
                       WHERE device_id = ?
                       """, (data.raw, moisture, measured_iso, next_at, state, device_id))

            chat_id = device["chat_id"]

            if mtype == "manual":
                text = (
                    f"Soil moisture ({plant}): {moisture:.1f}% — "
                    f"{STATE_TEXT[state]}\n"
                    f"Target range: {min_m:.0f}–{max_m:.0f}%\n"
                    f"Measured: {fmt_local(measured_iso)}"
                )

            elif state != "ok" and state != previous:
                if state == "low":
                    text = (
                        f"⚠️ {plant}: the soil is too dry — {moisture:.1f}% "
                        f"(target range: {min_m:.0f}–{max_m:.0f}%). "
                        "Time to water the plant."
                    )
                else:
                    text = (
                        f"⚠️ {plant}: the soil is too wet — "
                        f"{moisture:.1f}% (target range: {min_m:.0f}–{max_m:.0f}%). "
                        "Do not water the plant for now."
                    )

    if bot and chat_id and text:
        try:
            await bot.send_message(chat_id, text)
        except Exception as error:
            log.error("Telegram notification error: %s", error)

    return {
        "success": True,
        "device_id": device_id,
        "raw": data.raw,
        "moisture": moisture,
    }