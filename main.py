import os
import sqlite3
import asyncio
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from aiogram.enums import ParseMode

load_dotenv()

# ==================== CONFIG ====================
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DB_PATH = "floralink.db"
DRY_RAW = 75
WET_RAW = 600

# ==================== DATABASE ====================
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute("""
              CREATE TABLE IF NOT EXISTS devices (
                                                     device_id TEXT PRIMARY KEY,
                                                     api_key TEXT NOT NULL,
                                                     chat_id INTEGER,
                                                     plant_name TEXT DEFAULT 'Unknown',
                                                     min_moisture INTEGER DEFAULT 30,
                                                     max_moisture INTEGER DEFAULT 70,
                                                     last_raw INTEGER,
                                                     last_moisture REAL,
                                                     updated_at TEXT,
                                                     last_notify_state TEXT DEFAULT 'unknown'
              )
              """)
    conn.commit()
    conn.close()

def raw_to_percent(raw: int) -> float:
    if raw <= DRY_RAW:
        return 0.0
    if raw >= WET_RAW:
        return 100.0
    return round((raw - DRY_RAW) / (WET_RAW - DRY_RAW) * 100, 1)

# ==================== MODELS ====================
class MoisturePayload(BaseModel):
    device_id: str
    raw: int
    api_key: str

# ==================== FASTAPI + BOT ====================
bot: Optional[Bot] = None
dp = Dispatcher()

@asynccontextmanager
async def lifespan(app: FastAPI):
    global bot
    init_db()
    if BOT_TOKEN:
        bot = Bot(token=BOT_TOKEN)
        asyncio.create_task(dp.start_polling(bot))
    yield
    if bot:
        await bot.session.close()

app = FastAPI(title="FloraLink API", lifespan=lifespan)

# ==================== TELEGRAM HANDLERS ====================
@dp.message(Command("start"))
async def cmd_start(message: Message):
    text = (
        "🌿 *FloraLink Bot*\n\n"
        "I monitor your plant's soil moisture.\n\n"
        "*Commands:*\n"
        "/bind <device_id> — Link your device (example: /bind FL-001)\n"
        "/status — Show the latest measurement stored on the server\n"
        "/unbind — Unlink the current device\n\n"
        "The device sends a new measurement every hour."
    )
    await message.answer(text, parse_mode=ParseMode.MARKDOWN)

@dp.message(Command("bind"))
async def cmd_bind(message: Message, command: CommandObject):
    if not command.args:
        await message.answer("Usage: /bind FL-001")
        return

    device_id = command.args.strip().upper()
    chat_id = message.chat.id

    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,))
    row = c.fetchone()

    if not row:
        # Auto-create for simplicity (change api_key later for production)
        c.execute(
            "INSERT INTO devices (device_id, api_key, chat_id) VALUES (?, ?, ?)",
            (device_id, "CHANGE_ME_TO_SECURE_KEY", chat_id)
        )
    else:
        c.execute("UPDATE devices SET chat_id = ? WHERE device_id = ?", (chat_id, device_id))

    conn.commit()
    conn.close()
    await message.answer(f"✅ Device *{device_id}* linked.", parse_mode=ParseMode.MARKDOWN)

@dp.message(Command("unbind"))
async def cmd_unbind(message: Message):
    chat_id = message.chat.id
    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE devices SET chat_id = NULL WHERE chat_id = ?", (chat_id,))
    conn.commit()
    conn.close()
    await message.answer("✅ Device unlinked.")

@dp.message(Command("status"))
async def cmd_status(message: Message):
    chat_id = message.chat.id
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM devices WHERE chat_id = ?", (chat_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        await message.answer("❌ No device linked. Use /bind first.")
        return

    if row["last_moisture"] is None:
        await message.answer("⏳ No measurements yet. The device will send the first one after it connects.")
        return

    text = (
        f"📊 *Latest measurement*\n"
        f"Plant: {row['plant_name']}\n"
        f"Moisture: *{row['last_moisture']}%* (RAW: {row['last_raw']})\n"
        f"Range: {row['min_moisture']}–{row['max_moisture']}%\n"
        f"Updated: {row['updated_at']}"
    )
    await message.answer(text, parse_mode=ParseMode.MARKDOWN)

# ==================== API ====================
@app.post("/api/moisture")
async def receive_moisture(payload: MoisturePayload):
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM devices WHERE device_id = ? AND api_key = ?",
              (payload.device_id, payload.api_key))
    device = c.fetchone()

    if not device:
        conn.close()
        raise HTTPException(status_code=401, detail="Invalid device or API key")

    moisture = raw_to_percent(payload.raw)
    now = datetime.now(timezone.utc).isoformat()

    # Overwrite last measurement
    c.execute("""
              UPDATE devices
              SET last_raw = ?, last_moisture = ?, updated_at = ?
              WHERE device_id = ?
              """, (payload.raw, moisture, now, payload.device_id))

    # State logic
    min_m = device["min_moisture"]
    max_m = device["max_moisture"]
    if moisture < min_m:
        state = "low"
    elif moisture > max_m:
        state = "high"
    else:
        state = "normal"

    last_state = device["last_notify_state"]
    chat_id = device["chat_id"]
    plant = device["plant_name"]

    # Notify only on state change (or first time)
    if chat_id and state != last_state and bot:
        if state == "low":
            msg = f"⚠️ *Low moisture!* {plant} is at *{moisture}%* (needs {min_m}–{max_m}%)"
        elif state == "high":
            msg = f"⚠️ *High moisture!* {plant} is at *{moisture}%* (needs {min_m}–{max_m}%)"
        else:
            msg = f"✅ *Moisture is normal.* {plant}: *{moisture}%* (range {min_m}–{max_m}%)"

        try:
            await bot.send_message(chat_id, msg, parse_mode=ParseMode.MARKDOWN)
            c.execute("UPDATE devices SET last_notify_state = ? WHERE device_id = ?",
                      (state, payload.device_id))
        except Exception as e:
            print(f"Telegram send error: {e}")

    conn.commit()
    conn.close()
    return {"status": "ok", "moisture": moisture, "state": state}

@app.get("/")
async def root():
    return {"message": "FloraLink API is running"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
