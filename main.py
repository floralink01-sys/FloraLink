
import os
import asyncio
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
DEVICE_KEY = os.environ["DEVICE_API_KEY"]
DB = "flora.db"

bot = Bot(token=TOKEN)
dp = Dispatcher()


def db():
    return sqlite3.connect(DB)


def init_db():
    with db() as con:
        con.execute("""
                    CREATE TABLE IF NOT EXISTS devices (
                                                           device_id TEXT PRIMARY KEY,
                                                           chat_id INTEGER,
                                                           plant_name TEXT DEFAULT 'Monstera',
                                                           last_moisture INTEGER,
                                                           updated_at TEXT
                    )
                    """)


@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "🌱 Welcome to FloraLink!\n"
        "Please send your device code, for example FL-001."
    )


@dp.message(Command("status"))
async def status(message: Message):
    with db() as con:
        row = con.execute(
            "SELECT device_id, plant_name, last_moisture, updated_at "
            "FROM devices WHERE chat_id=?",
            (message.chat.id,)
        ).fetchone()

    if not row:
        await message.answer(
            "Your device is not connected yet.\n"
            "Please send your device code, for example FL-001."
        )
        return

    device, plant, moisture, updated = row

    if moisture is None:
        await message.answer(
            f"🌱 Plant: {plant}\n"
            "Waiting for the first measurement..."
        )
        return

    threshold = 15 if plant in ("Cactus", "Succulents") else (
        50 if plant in ("Fern", "Spathiphyllum") else 35
    )

    state = (
        "⚠️ Watering required"
        if moisture < threshold
        else "✅ Moisture level is normal"
    )

    await message.answer(
        f"🌱 FloraLink Status\n"
        f"Plant: {plant}\n"
        f"Moisture: {moisture}%\n"
        f"Status: {state}\n"
        f"Device: {device}\n"
        f"Last updated: {updated} UTC"
    )


@dp.message(lambda m: m.text and not m.text.startswith("/"))
async def bind_device(message: Message):
    device_id = message.text.strip().upper()

    if not device_id.startswith("FL-"):
        await message.answer(
            "Invalid device code.\n"
            "Please enter a code such as FL-001."
        )
        return

    with db() as con:
        row = con.execute(
            "SELECT device_id FROM devices WHERE device_id=?",
            (device_id,)
        ).fetchone()

        if row:
            con.execute(
                "UPDATE devices SET chat_id=? WHERE device_id=?",
                (message.chat.id, device_id)
            )
        else:
            con.execute(
                "INSERT INTO devices(device_id, chat_id) VALUES (?, ?)",
                (device_id, message.chat.id)
            )

    await message.answer(
        f"✅ Device {device_id} successfully connected!\n"
        "Use /status to check soil moisture."
    )


class MoistureData(BaseModel):
    device_id: str
    moisture: int
    raw: int


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    polling = asyncio.create_task(dp.start_polling(bot))
    yield
    await dp.stop_polling()
    polling.cancel()
    try:
        await polling
    except asyncio.CancelledError:
        pass
    await bot.session.close()


app = FastAPI(title="FloraLink API", lifespan=lifespan)


@app.get("/")
async def home():
    return {"project": "FloraLink", "status": "online"}


@app.post("/api/moisture")
async def receive_data(
        data: MoistureData,
        x_device_key: str = Header(default="")
):
    if x_device_key != DEVICE_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")

    if not 0 <= data.moisture <= 100:
        raise HTTPException(status_code=400, detail="Invalid moisture")

    with db() as con:
        row = con.execute(
            "SELECT chat_id, plant_name FROM devices WHERE device_id=?",
            (data.device_id,)
        ).fetchone()

        if not row:
            con.execute(
                "INSERT INTO devices "
                "(device_id, last_moisture, updated_at) "
                "VALUES (?, ?, datetime('now'))",
                (data.device_id, data.moisture)
            )
        else:
            con.execute(
                "UPDATE devices SET last_moisture=?, "
                "updated_at=datetime('now') WHERE device_id=?",
                (data.moisture, data.device_id)
            )

            chat_id, plant = row

            threshold = 15 if plant in ("Cactus", "Succulents") else (
                50 if plant in ("Fern", "Spathiphyllum") else 35
            )

            if chat_id and data.moisture < threshold:
                await bot.send_message(
                    chat_id,
                    f"⚠️ Watering required!\n"
                    f"Plant: {plant}\n"
                    f"Soil moisture: {data.moisture}%\n"
                    f"Please water your plant."
                )

    return {"status": "ok"}
