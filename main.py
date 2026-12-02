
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
        "🌱 Добро пожаловать в FloraLink!\n"
        "Отправь код устройства, например FL-001."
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
        await message.answer("Сначала отправь код устройства, например FL-001.")
        return

    device, plant, moisture, updated = row

    if moisture is None:
        await message.answer(f"🌱 {plant}\nОжидаем первое измерение.")
        return

    threshold = 15 if plant == "Cactus" else (
        50 if plant in ("Fern", "Spathiphyllum") else 35
    )
    state = "⚠️ Требуется полив" if moisture < threshold else "✅ Норма"

    await message.answer(
        f"🌱 FloraLink\n"
        f"Растение: {plant}\n"
        f"Влажность: {moisture}%\n"
        f"Статус: {state}\n"
        f"Устройство: {device}\n"
        f"Обновлено: {updated}"
    )


@dp.message(lambda m: m.text and not m.text.startswith("/"))
async def bind_device(message: Message):
    device_id = message.text.strip().upper()

    if not device_id.startswith("FL-"):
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
        f"✅ Устройство {device_id} привязано!\n"
        "Используй /status для проверки."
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
            "SELECT chat_id FROM devices WHERE device_id=?",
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

    return {"status": "ok"}
