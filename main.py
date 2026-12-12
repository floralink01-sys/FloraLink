import asyncio
import base64
import io
import logging
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

try:
    from google import genai
    from google.genai import types
except ImportError:
    genai = None

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("floralink")

# ==================== SETTINGS ====================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEVICE_API_KEY = os.getenv("DEVICE_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DB_PATH = os.getenv("DB_PATH", "floralink.db")

DRY_RAW = int(os.getenv("DRY_RAW", "75"))
WET_RAW = int(os.getenv("WET_RAW", "600"))

DEFAULT_PLANT = "Unknown"
DEFAULT_MIN = 30.0
DEFAULT_MAX = 70.0

bot = Bot(token=TELEGRAM_BOT_TOKEN) if TELEGRAM_BOT_TOKEN else None
dp = Dispatcher()

gemini_client = None
if genai and GEMINI_API_KEY:
    gemini_client = genai.Client(api_key=GEMINI_API_KEY)

# ==================== HELPERS ====================
def now_utc() -> datetime:
    return datetime.now(timezone.utc)

def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()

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

# ==================== DATABASE ====================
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
                                                          plant_name TEXT DEFAULT 'Unknown',
                                                          min_moisture REAL DEFAULT 30,
                                                          max_moisture REAL DEFAULT 70,
                                                          last_raw INTEGER,
                                                          last_moisture REAL,
                                                          updated_at TEXT,
                                                          alert_state TEXT DEFAULT 'unknown'
                   )
                   """)

def get_user_device(db, chat_id: int):
    return db.execute(
        "SELECT * FROM devices WHERE chat_id = ?", (chat_id,)
    ).fetchone()

# ==================== TELEGRAM HANDLERS ====================
@dp.message(Command("start"))
async def start_command(message: Message):
    await message.answer(
        "🌿 *FloraLink Bot*\n\n"
        "/bind <id> — link device (example: /bind FL-001)\n"
        "/status — show the last measurement from the server\n"
        "/unbind — unlink device\n\n"
        "Send a photo of your plant to set the optimal moisture range.\n"
        "The device sends a new measurement every hour.",
        parse_mode="Markdown"
    )

@dp.message(Command("bind"))
async def bind_command(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Usage: /bind FL-001")
        return

    device_id = parts[1].strip().upper()
    chat_id = message.chat.id

    with get_db() as db:
        mine = get_user_device(db, chat_id)
        device = db.execute(
            "SELECT * FROM devices WHERE device_id = ?", (device_id,)
        ).fetchone()

        # Already linked to this user
        if mine and mine["device_id"] == device_id:
            reply = f"✅ Device *{device_id}* is already linked to you."

        # User already has another device
        elif mine:
            reply = f"You already have device *{mine['device_id']}*. Use /unbind first."

        # Device exists but is linked to someone else
        elif device and device["chat_id"] and device["chat_id"] != chat_id:
            reply = f"❌ Device *{device_id}* is already linked to another user."

        # Device has never been seen (never sent data)
        elif not device or device["updated_at"] is None:
            reply = (
                f"❌ Device *{device_id}* was not found or has never connected.\n\n"
                "Power on the sensor and wait until it sends its first measurement, then try again."
            )

        # Device is free and has been seen → bind it
        else:
            db.execute(
                "UPDATE devices SET chat_id = ? WHERE device_id = ?",
                (chat_id, device_id)
            )
            reply = f"✅ Device *{device_id}* linked successfully."

    await message.answer(reply, parse_mode="Markdown")

@dp.message(Command("unbind"))
async def unbind_command(message: Message):
    chat_id = message.chat.id
    with get_db() as db:
        device = get_user_device(db, chat_id)
        if not device:
            reply = "No device linked."
        else:
            db.execute(
                "UPDATE devices SET chat_id = NULL WHERE device_id = ?",
                (device["device_id"],)
            )
            reply = f"✅ Device {device['device_id']} unlinked."
    await message.answer(reply)

@dp.message(Command("status"))
async def status_command(message: Message):
    with get_db() as db:
        device = get_user_device(db, message.chat.id)
        if not device:
            await message.answer("❌ No device linked. Use /bind first.")
            return
        if device["last_moisture"] is None:
            await message.answer("⏳ No measurements yet.")
            return

        min_m = device["min_moisture"] or DEFAULT_MIN
        max_m = device["max_moisture"] or DEFAULT_MAX
        await message.answer(
            f"📊 *Latest measurement*\n"
            f"Plant: {device['plant_name']}\n"
            f"Moisture: *{device['last_moisture']}%* (RAW: {device['last_raw']})\n"
            f"Range: {min_m:.0f}–{max_m:.0f}%\n"
            f"Updated: {device['updated_at']}",
            parse_mode="Markdown"
        )

# -------------------- Photo → Gemini --------------------
@dp.message(F.photo)
async def photo_handler(message: Message):
    with get_db() as db:
        device = get_user_device(db, message.chat.id)

    if not device:
        await message.answer("❌ No device linked. Use /bind first.")
        return
    if not gemini_client:
        await message.answer("❌ GEMINI_API_KEY not configured.")
        return

    await message.answer("🔍 Analyzing photo...")

    try:
        buffer = io.BytesIO()
        await message.bot.download(message.photo[-1], destination=buffer)
        image_data = buffer.getvalue()

        prompt = (
            "Identify the houseplant in the photo.\n"
            "Reply exactly in this format:\n"
            "Plant: <English name>\n"
            "Optimal soil moisture: <min>–<max>%\n"
            "Tips:\n1. <short tip>\n2. <short tip>\n"
            "Keep under 400 characters."
        )

        response = gemini_client.models.generate_content(
            model="gemini-4-hydrogen",
            contents=[
                types.Part.from_bytes(data=image_data, mime_type="image/jpeg"),
                prompt,
            ],
        )
        answer = response.text.strip()

        plant_m = re.search(r"Plant:\s*(.+)", answer, re.I)
        moist_m = re.search(r"(\d+)\s*[–-]\s*(\d+)\s*%", answer)

        plant_name = plant_m.group(1).strip() if plant_m else "Unknown"
        if moist_m:
            min_m = max(5, min(95, int(moist_m.group(1))))
            max_m = max(min_m + 5, min(95, int(moist_m.group(2))))
        else:
            min_m, max_m = DEFAULT_MIN, DEFAULT_MAX

        with get_db() as db:
            db.execute(
                "UPDATE devices SET plant_name=?, min_moisture=?, max_moisture=? WHERE device_id=?",
                (plant_name, min_m, max_m, device["device_id"])
            )

        await message.answer(
            f"✅ Saved!\n\n{answer}\n\nRange set to *{min_m}–{max_m}%*",
            parse_mode="Markdown"
        )
    except Exception as e:
        log.error("Gemini error: %s", e)
        await message.answer("❌ Failed to analyze the photo.")

# ==================== API KEY CHECK ====================
def check_device_key(key: Optional[str]) -> bool:
    if not DEVICE_API_KEY or not key:
        return False
    return secrets.compare_digest(key.encode(), DEVICE_API_KEY.encode())

# ==================== FASTAPI ====================
class MoistureData(BaseModel):
    device_id: str
    raw: int = Field(ge=0, le=4095)
    api_key: Optional[str] = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    polling_task = None
    if bot:
        polling_task = asyncio.create_task(dp.start_polling(bot))
    yield
    if bot:
        await dp.stop_polling()
        if polling_task:
            await polling_task
        await bot.session.close()

app = FastAPI(title="FloraLink API", lifespan=lifespan)

@app.get("/")
async def home():
    return {"project": "FloraLink", "status": "online"}

@app.post("/api/moisture")
async def receive_moisture(
        data: MoistureData,
        x_device_key: Optional[str] = Header(default=None, alias="X-Device-Key")
):
    if not check_device_key(x_device_key or data.api_key):
        raise HTTPException(status_code=401, detail="Invalid device key")

    device_id = data.device_id.strip().upper()
    moisture = raw_to_percent(data.raw)
    now = iso(now_utc())

    chat_id = None
    text = None

    with get_db() as db:
        db.execute("INSERT OR IGNORE INTO devices (device_id) VALUES (?)", (device_id,))
        device = db.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,)).fetchone()

        min_m = device["min_moisture"] or DEFAULT_MIN
        max_m = device["max_moisture"] or DEFAULT_MAX
        plant = device["plant_name"] or DEFAULT_PLANT
        previous = device["alert_state"] or "unknown"
        state = moisture_state(moisture, min_m, max_m)

        # Overwrite last measurement
        db.execute("""
                   UPDATE devices
                   SET last_raw = ?, last_moisture = ?, updated_at = ?, alert_state = ?
                   WHERE device_id = ?
                   """, (data.raw, moisture, now, state, device_id))

        chat_id = device["chat_id"]

        # Notify only on state change
        if chat_id and state != previous:
            if state == "low":
                text = f"⚠️ *Low moisture!* {plant} is at *{moisture}%* (needs {min_m:.0f}–{max_m:.0f}%)"
            elif state == "high":
                text = f"⚠️ *High moisture!* {plant} is at *{moisture}%* (needs {min_m:.0f}–{max_m:.0f}%)"
            else:
                text = f"✅ *Moisture is normal.* {plant}: *{moisture}%* (range {min_m:.0f}–{max_m:.0f}%)"

    if bot and chat_id and text:
        try:
            await bot.send_message(chat_id, text, parse_mode="Markdown")
        except Exception as e:
            log.error("Telegram send error: %s", e)

    return {"success": True, "moisture": moisture, "state": state}
