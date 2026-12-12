import os
import sqlite3
import re
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, Update
from aiogram.enums import ParseMode

from google import genai
from google.genai import types

load_dotenv()

# ==================== CONFIG ====================
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "")  # e.g. https://floralink.onrender.com/webhook
DB_PATH = "floralink.db"
DRY_RAW = 75
WET_RAW = 600

gemini_client = None
if GEMINI_API_KEY:
    gemini_client = genai.Client(api_key=GEMINI_API_KEY)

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
        if WEBHOOK_URL:
            await bot.set_webhook(WEBHOOK_URL)
            print(f"Webhook set to {WEBHOOK_URL}")
    yield
    if bot:
        await bot.delete_webhook()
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
        "Send a photo of your plant to automatically set the optimal moisture range.\n"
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

@dp.message(F.photo)
async def handle_photo(message: Message):
    chat_id = message.chat.id

    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT device_id FROM devices WHERE chat_id = ?", (chat_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        await message.answer("❌ No device linked. Use /bind first.")
        return
    device_id = row["device_id"]
    conn.close()

    if not gemini_client:
        await message.answer("❌ Vision AI is not configured (missing GEMINI_API_KEY).")
        return

    await message.answer("🔍 Analyzing the photo with Gemini...")

    try:
        photo = message.photo[-1]
        file = await bot.get_file(photo.file_id)
        file_bytes = await bot.download_file(file.file_path)
        image_data = file_bytes.read()

        prompt = (
            "Identify the houseplant in the photo.\n"
            "Reply in this exact format (nothing else):\n"
            "Plant: <English name>\n"
            "Optimal soil moisture: <min>–<max>%\n"
            "Tips:\n"
            "1. <short tip>\n"
            "2. <short tip>\n"
            "Keep the whole answer under 400 characters."
        )

        response = gemini_client.models.generate_content(
            model="gemini-4-hydrogen",
            contents=[
                types.Part.from_bytes(data=image_data, mime_type="image/jpeg"),
                prompt,
            ],
        )

        answer = response.text.strip()

        plant_match = re.search(r"Plant:\s*(.+)", answer, re.IGNORECASE)
        moisture_match = re.search(r"(\d+)\s*[–-]\s*(\d+)\s*%", answer)

        plant_name = plant_match.group(1).strip() if plant_match else "Unknown"
        if moisture_match:
            min_m = int(moisture_match.group(1))
            max_m = int(moisture_match.group(2))
            min_m = max(5, min(95, min_m))
            max_m = max(min_m + 5, min(95, max_m))
        else:
            min_m, max_m = 30, 70

        conn = get_db()
        c = conn.cursor()
        c.execute(
            "UPDATE devices SET plant_name = ?, min_moisture = ?, max_moisture = ? WHERE device_id = ?",
            (plant_name, min_m, max_m, device_id),
        )
        conn.commit()
        conn.close()

        await message.answer(
            f"✅ Plant identified and saved!\n\n{answer}\n\n"
            f"Moisture range set to *{min_m}–{max_m}%* for this device.",
            parse_mode=ParseMode.MARKDOWN,
        )

    except Exception as e:
        print(f"Gemini vision error: {e}")
        await message.answer("❌ Failed to analyze the photo. Please try again later.")

# ==================== WEBHOOK ENDPOINT ====================
@app.post("/webhook")
async def webhook(request: Request):
    if not bot:
        raise HTTPException(status_code=500, detail="Bot not initialized")
    update = Update.model_validate(await request.json(), context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}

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

    c.execute("""
              UPDATE devices
              SET last_raw = ?, last_moisture = ?, updated_at = ?
              WHERE device_id = ?
              """, (payload.raw, moisture, now, payload.device_id))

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
