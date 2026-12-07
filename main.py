import os
import asyncio
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message


# =====================================
# SETTINGS
# =====================================

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEVICE_API_KEY = os.getenv("DEVICE_API_KEY")
DATABASE_PATH = os.getenv("DATABASE_PATH", "flora.db")

if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")

if not DEVICE_API_KEY:
    raise RuntimeError("DEVICE_API_KEY is not configured")


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# =====================================
# DATABASE
# =====================================

def get_db():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with get_db() as db:
        db.execute("""
                   CREATE TABLE IF NOT EXISTS devices (
                                                          device_id TEXT PRIMARY KEY,
                                                          chat_id INTEGER,
                                                          plant_name TEXT DEFAULT 'Monstera',
                                                          last_moisture REAL,
                                                          updated_at TEXT
                   )
                   """)
        db.commit()


# =====================================
# MOISTURE SETTINGS
# =====================================

def get_threshold(plant_name):
    plant = (plant_name or "").lower()

    if "cactus" in plant or "succulent" in plant:
        return 15

    if "fern" in plant or "spathiphyllum" in plant:
        return 50

    return 35


def get_moisture_status(moisture, plant_name):
    threshold = get_threshold(plant_name)

    if moisture < threshold:
        return "Watering may be needed"

    return "Moisture level is OK"


# =====================================
# TELEGRAM COMMANDS
# =====================================

@dp.message(Command("start"))
async def start_command(message: Message):
    await message.answer(
        "Welcome to FloraLink!\n\n"
        "Available commands:\n"
        "/bind FL-001 - connect your device\n"
        "/status - check current soil moisture\n\n"
        "You will receive an automatic message "
        "every time your ESP32 sends new data."
    )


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

    if not device_id.startswith("FL-"):
        await message.answer(
            "Invalid device ID. Example: FL-001"
        )
        return

    with get_db() as db:
        db.execute("""
                   INSERT INTO devices (device_id, chat_id)
                   VALUES (?, ?)
                       ON CONFLICT(device_id)
            DO UPDATE SET chat_id = excluded.chat_id
                   """, (device_id, message.chat.id))

        db.commit()

    await message.answer(
        f"Device {device_id} has been connected successfully!"
    )


@dp.message(Command("status"))
async def status_command(message: Message):
    with get_db() as db:
        devices = db.execute("""
                             SELECT device_id, plant_name, last_moisture, updated_at
                             FROM devices
                             WHERE chat_id = ?
                             ORDER BY device_id
                             """, (message.chat.id,)).fetchall()

    if not devices:
        await message.answer(
            "No devices connected yet.\n"
            "Use /bind FL-001 to connect a device."
        )
        return

    for device in devices:
        if device["last_moisture"] is None:
            await message.answer(
                f"Device: {device['device_id']}\n"
                "No measurements received yet."
            )
            continue

        moisture = device["last_moisture"]
        plant = device["plant_name"] or "Monstera"
        status = get_moisture_status(moisture, plant)

        await message.answer(
            f"FloraLink Status\n\n"
            f"Device: {device['device_id']}\n"
            f"Plant: {plant}\n"
            f"Soil moisture: {moisture:.1f}%\n"
            f"Status: {status}\n"
            f"Last update: {device['updated_at']}"
        )


# =====================================
# API DATA MODEL
# =====================================

class MoistureData(BaseModel):
    device_id: str
    moisture: float = Field(ge=0, le=100)
    raw: int


# =====================================
# FASTAPI
# =====================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()

    polling_task = asyncio.create_task(
        dp.start_polling(bot)
    )

    yield

    await dp.stop_polling()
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


@app.post("/api/moisture")
async def receive_moisture(
        data: MoistureData,
        x_device_key: str = Header(None, alias="X-Device-Key")
):
    # Check device API key
    if x_device_key != DEVICE_API_KEY:
        raise HTTPException(
            status_code=401,
            detail="Invalid device API key"
        )

    device_id = data.device_id.strip().upper()

    if not device_id.startswith("FL-"):
        raise HTTPException(
            status_code=400,
            detail="Invalid device ID"
        )

    updated_at = datetime.now(
        timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")

    # Save the new measurement
    with get_db() as db:
        db.execute("""
                   INSERT INTO devices (
                       device_id,
                       plant_name,
                       last_moisture,
                       updated_at
                   )
                   VALUES (?, 'Monstera', ?, ?)

                       ON CONFLICT(device_id)
            DO UPDATE SET
                       last_moisture = excluded.last_moisture,
                                          updated_at = excluded.updated_at
                   """, (
                       device_id,
                       data.moisture,
                       updated_at
                   ))

        db.commit()

        device = db.execute("""
                            SELECT chat_id, plant_name
                            FROM devices
                            WHERE device_id = ?
                            """, (device_id,)).fetchone()

    # Send a Telegram message after EVERY measurement
    if device and device["chat_id"]:
        plant = device["plant_name"] or "Monstera"
        status = get_moisture_status(
            data.moisture,
            plant
        )

        telegram_text = (
            "FloraLink — New Measurement\n\n"
            f"Device: {device_id}\n"
            f"Plant: {plant}\n"
            f"Soil moisture: {data.moisture:.1f}%\n"
            f"Raw sensor value: {data.raw}\n"
            f"Status: {status}\n"
            f"Updated: {updated_at}"
        )

        try:
            await bot.send_message(
                chat_id=device["chat_id"],
                text=telegram_text
            )
        except Exception as error:
            print(
                f"Telegram notification failed: {error}"
            )

    print(
        f"Received {device_id}: "
        f"{data.moisture}% (raw={data.raw})"
    )

    return {
        "status": "ok",
        "device_id": device_id,
        "moisture": data.moisture,
        "raw": data.raw
    }