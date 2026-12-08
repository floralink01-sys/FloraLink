
import os
import asyncio
import sqlite3
import secrets

from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message


# =====================================
# SETTINGS
# =====================================

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEVICE_API_KEY = os.getenv("DEVICE_API_KEY")

DB_PATH = "flora.db"

bot = Bot(token=TELEGRAM_BOT_TOKEN) if TELEGRAM_BOT_TOKEN else None
dp = Dispatcher()


# =====================================
# DATABASE
# =====================================

@contextmanager
def get_db():
    db = sqlite3.connect(DB_PATH)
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
                                                          last_moisture REAL,
                                                          raw INTEGER,
                                                          updated_at TEXT,
                                                          pending_measure INTEGER DEFAULT 0
                   )
                   """)

        # Add columns if an older database is being used
        columns = {
            row["name"]
            for row in db.execute(
                "PRAGMA table_info(devices)"
            ).fetchall()
        }

        if "raw" not in columns:
            db.execute("""
                       ALTER TABLE devices
                           ADD COLUMN raw INTEGER
                       """)

        if "pending_measure" not in columns:
            db.execute("""
                       ALTER TABLE devices
                           ADD COLUMN pending_measure INTEGER DEFAULT 0
                       """)


# =====================================
# TELEGRAM: START
# =====================================

@dp.message(Command("start"))
async def start_command(message: Message):

    await message.answer(
        "Welcome to FloraLink!\n\n"
        "I can monitor your plant soil moisture.\n\n"
        "Available commands:\n"
        "/bind FL-001 - connect a device\n"
        "/status - request a new measurement\n"
        "/status FL-001 - check a specific device\n\n"
        "Your ESP32 must send data to the server "
        "before you can connect it."
    )


# =====================================
# TELEGRAM: BIND DEVICE
# =====================================

@dp.message(Command("bind"))
async def bind_command(message: Message):

    parts = (message.text or "").split(maxsplit=1)

    if len(parts) != 2:
        await message.answer(
            "Please use this format:\n"
            "/bind FL-001"
        )
        return

    device_id = parts[1].strip().upper()

    with get_db() as db:

        device = db.execute("""
                            SELECT device_id, last_moisture
                            FROM devices
                            WHERE device_id = ?
                            """, (device_id,)).fetchone()

        if not device or device["last_moisture"] is None:
            await message.answer(
                f"Device {device_id} was not found.\n\n"
                "Make sure your ESP32 has sent at least "
                "one measurement to FloraLink first."
            )
            return

        db.execute("""
                   UPDATE devices
                   SET chat_id = ?
                   WHERE device_id = ?
                   """, (message.chat.id, device_id))

    await message.answer(
        f"Device {device_id} has been connected successfully!"
    )


# =====================================
# TELEGRAM: STATUS
# =====================================

@dp.message(Command("status"))
async def status_command(message: Message):

    parts = (message.text or "").split(maxsplit=1)

    requested_id = None

    if len(parts) == 2:
        requested_id = parts[1].strip().upper()

    with get_db() as db:

        if requested_id:
            devices = db.execute("""
                                 SELECT device_id
                                 FROM devices
                                 WHERE chat_id = ?
                                   AND device_id = ?
                                 """, (message.chat.id, requested_id)).fetchall()

        else:
            devices = db.execute("""
                                 SELECT device_id
                                 FROM devices
                                 WHERE chat_id = ?
                                 """, (message.chat.id,)).fetchall()

        if not devices:
            await message.answer(
                "No connected devices found.\n"
                "Connect a device using /bind FL-001"
            )
            return

        if len(devices) > 1 and not requested_id:
            device_list = "\n".join(
                f"- {row['device_id']}"
                for row in devices
            )

            await message.answer(
                "You have several connected devices:\n\n"
                f"{device_list}\n\n"
                "Choose one using:\n"
                "/status FL-001"
            )
            return

        device_id = devices[0]["device_id"]

        db.execute("""
                   UPDATE devices
                   SET pending_measure = 1
                   WHERE device_id = ?
                   """, (device_id,))

    await message.answer(
        f"Measurement requested for {device_id}.\n"
        "The ESP32 will check the request when it wakes up. "
        "Please wait for the new measurement."
    )


# =====================================
# FASTAPI DATA MODEL
# =====================================

class MoistureData(BaseModel):
    device_id: str
    moisture: float = Field(ge=0, le=100)
    raw: int


# =====================================
# API KEY CHECK
# =====================================

def check_device_key(key):

    if not DEVICE_API_KEY or not key:
        return False

    return secrets.compare_digest(
        key,
        DEVICE_API_KEY
    )


# =====================================
# ESP32: CHECK PENDING COMMAND
# =====================================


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


@app.get("/api/command")
async def get_command(
        device_id: str,
        x_device_key: str = Header(
            default=None,
            alias="X-Device-Key"
        )
):

    if not check_device_key(x_device_key):
        raise HTTPException(
            status_code=401,
            detail="Invalid device key"
        )

    with get_db() as db:

        device = db.execute("""
                            SELECT pending_measure
                            FROM devices
                            WHERE device_id = ?
                            """, (device_id,)).fetchone()

        if not device:
            return {"measure": False}

        pending = bool(device["pending_measure"])

        if pending:
            db.execute("""
                       UPDATE devices
                       SET pending_measure = 0
                       WHERE device_id = ?
                       """, (device_id,))

    return {"measure": pending}


# =====================================
# ESP32: RECEIVE MEASUREMENT
# =====================================

@app.post("/api/moisture")
async def receive_moisture(
        data: MoistureData,
        x_device_key: str = Header(
            default=None,
            alias="X-Device-Key"
        )
):

    if not check_device_key(x_device_key):
        raise HTTPException(
            status_code=401,
            detail="Invalid device key"
        )

    device_id = data.device_id.strip().upper()

    if not device_id:
        raise HTTPException(
            status_code=400,
            detail="Device ID is required"
        )

    updated_at = datetime.now(
        timezone.utc
    ).isoformat()

    with get_db() as db:

        db.execute("""
                   INSERT INTO devices (
                       device_id,
                       plant_name,
                       last_moisture,
                       raw,
                       updated_at
                   )
                   VALUES (?, 'Monstera', ?, ?, ?)

                       ON CONFLICT(device_id)
            DO UPDATE SET
                       last_moisture = excluded.last_moisture,
                                          raw = excluded.raw,
                                          updated_at = excluded.updated_at
                   """, (
                       device_id,
                       data.moisture,
                       data.raw,
                       updated_at
                   ))

        device = db.execute("""
                            SELECT chat_id
                            FROM devices
                            WHERE device_id = ?
                            """, (device_id,)).fetchone()

    # Notify Telegram after every measurement
    if bot and device and device["chat_id"]:

        try:
            await bot.send_message(
                device["chat_id"],
                f"FloraLink update\n\n"
                f"Device: {device_id}\n"
                f"Soil moisture: {data.moisture:.1f}%\n"
                f"Raw value: {data.raw}\n"
                f"Updated: {updated_at}"
            )

        except Exception as error:
            print("Telegram notification error:", error)

    return {
        "success": True,
        "device_id": device_id,
        "moisture": data.moisture,
        "raw": data.raw
    }

