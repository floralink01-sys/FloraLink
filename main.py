import os
import sqlite3
import asyncio
import re
from datetime import datetime, timezone
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from aiogram.enums import ParseMode

from google import genai
from google.genai import types

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DB_PATH = "floralink.db"
DRY_RAW = 75
WET_RAW = 600

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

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

class MoisturePayload(BaseModel):
    device_id: str
    raw: int
    api_key: str

bot = None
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

app = FastAPI(lifespan=lifespan)

# -------------------- Commands --------------------
@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "🌿 *FloraLink Bot*\n\n"
        "/bind <id> — link device (e.g. /bind FL-001)\n"
        "/status — show last measurement\n"
        "/unbind — unlink device\n\n"
        "Send a photo of your plant to set the moisture range automatically.",
        parse_mode=ParseMode.MARKDOWN
    )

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
    if not c.fetchone():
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
    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE devices SET chat_id = NULL WHERE chat_id = ?", (message.chat.id,))
    conn.commit()
    conn.close()
    await message.answer("✅ Device unlinked.")

@dp.message(Command("status"))
async def cmd_status(message: Message):
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM devices WHERE chat_id = ?", (message.chat.id,))
    row = c.fetchone()
    conn.close()

    if not row:
        await message.answer("❌ No device linked. Use /bind first.")
        return
    if row["last_moisture"] is None:
        await message.answer("⏳ No measurements yet.")
        return

    await message.answer(
        f"📊 *Latest*\n"
        f"Plant: {row['plant_name']}\n"
        f"Moisture: *{row['last_moisture']}%* (RAW {row['last_raw']})\n"
        f"Range: {row['min_moisture']}–{row['max_moisture']}%\n"
        f"Updated: {row['updated_at']}",
        parse_mode=ParseMode.MARKDOWN
    )

# -------------------- Photo → Gemini --------------------
@dp.message(F.photo)
async def handle_photo(message: Message):
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT device_id FROM devices WHERE chat_id = ?", (message.chat.id,))
    row = c.fetchone()
    conn.close()

    if not row:
        await message.answer("❌ No device linked. Use /bind first.")
        return
    if not gemini_client:
        await message.answer("❌ GEMINI_API_KEY not set.")
        return

    await message.answer("🔍 Analyzing photo...")

    try:
        photo = message.photo[-1]
        file = await bot.get_file(photo.file_id)
        img_bytes = (await bot.download_file(file.file_path)).read()

        prompt = (
            "Identify the houseplant. Reply exactly:\n"
            "Plant: <name>\n"
            "Optimal soil moisture: <min>–<max>%\n"
            "Tips:\n1. ...\n2. ...\n"
            "Under 400 characters."
        )

        resp = gemini_client.models.generate_content(
            model="gemini-4-hydrogen",
            contents=[
                types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
                prompt,
            ],
        )
        answer = resp.text.strip()

        plant_m = re.search(r"Plant:\s*(.+)", answer, re.I)
        moist_m = re.search(r"(\d+)\s*[–-]\s*(\d+)\s*%", answer)

        plant_name = plant_m.group(1).strip() if plant_m else "Unknown"
        if moist_m:
            min_m = max(5, min(95, int(moist_m.group(1))))
            max_m = max(min_m + 5, min(95, int(moist_m.group(2))))
        else:
            min_m, max_m = 30, 70

        conn = get_db()
        c = conn.cursor()
        c.execute(
            "UPDATE devices SET plant_name=?, min_moisture=?, max_moisture=? WHERE device_id=?",
            (plant_name, min_m, max_m, row["device_id"])
        )
        conn.commit()
        conn.close()

        await message.answer(
            f"✅ Saved!\n\n{answer}\n\nRange set to *{min_m}–{max_m}%*",
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        print("Gemini error:", e)
        await message.answer("❌ Failed to analyze photo.")

# -------------------- Device API --------------------
@app.post("/api/moisture")
async def receive_moisture(payload: MoisturePayload):
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM devices WHERE device_id=? AND api_key=?",
              (payload.device_id, payload.api_key))
    device = c.fetchone()
    if not device:
        conn.close()
        raise HTTPException(401)

    moisture = raw_to_percent(payload.raw)
    now = datetime.now(timezone.utc).isoformat()

    c.execute("""
              UPDATE devices SET last_raw=?, last_moisture=?, updated_at=?
              WHERE device_id=?
              """, (payload.raw, moisture, now, payload.device_id))

    min_m = device["min_moisture"]
    max_m = device["max_moisture"]
    state = "low" if moisture < min_m else "high" if moisture > max_m else "normal"

    if device["chat_id"] and state != device["last_notify_state"] and bot:
        if state == "low":
            msg = f"⚠️ *Low moisture!* {device['plant_name']} is at *{moisture}%* (needs {min_m}–{max_m}%)"
        elif state == "high":
            msg = f"⚠️ *High moisture!* {device['plant_name']} is at *{moisture}%* (needs {min_m}–{max_m}%)"
        else:
            msg = f"✅ *Normal.* {device['plant_name']}: *{moisture}%* ({min_m}–{max_m}%)"
        try:
            await bot.send_message(device["chat_id"], msg, parse_mode=ParseMode.MARKDOWN)
            c.execute("UPDATE devices SET last_notify_state=? WHERE device_id=?",
                      (state, payload.device_id))
        except Exception as e:
            print("Send error:", e)

    conn.commit()
    conn.close()
    return {"ok": True, "moisture": moisture}

@app.get("/")
async def root():
    return {"status": "FloraLink running"}
