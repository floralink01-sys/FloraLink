
import os
import json
import base64
import asyncio
import logging
import sqlite3

from io import BytesIO
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

from openai import AsyncOpenAI


# =========================================================
# CONFIGURATION
# =========================================================

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEVICE_API_KEY = os.getenv("DEVICE_API_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

DATABASE_PATH = os.getenv("DATABASE_PATH", "floralink.db")

OPENAI_MODEL = "gpt-4o-mini"

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

if not DEVICE_API_KEY:
    raise RuntimeError("DEVICE_API_KEY is not set")

if not OPENAI_API_KEY:
    raise RuntimeError("OPENAI_API_KEY is not set")


# =========================================================
# LOGGING
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("FloraLink")


# =========================================================
# BOT AND OPENAI CLIENT
# =========================================================

bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = Dispatcher()

openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)


# =========================================================
# DATABASE
# =========================================================

def get_db():
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def init_database():
    with get_db() as db:
        db.execute("""
                   CREATE TABLE IF NOT EXISTS devices (
                                                          device_id TEXT PRIMARY KEY,
                                                          chat_id INTEGER,
                                                          plant_name TEXT DEFAULT 'Unknown',
                                                          moisture_min INTEGER DEFAULT 35,
                                                          moisture_max INTEGER DEFAULT 65,
                                                          last_moisture INTEGER,
                                                          last_raw INTEGER,
                                                          updated_at TEXT
                   )
                   """)

        # Add columns if the database was created by an older version.
        existing_columns = {
            row["name"]
            for row in db.execute("PRAGMA table_info(devices)").fetchall()
        }

        if "moisture_min" not in existing_columns:
            db.execute(
                "ALTER TABLE devices ADD COLUMN moisture_min INTEGER DEFAULT 35"
            )

        if "moisture_max" not in existing_columns:
            db.execute(
                "ALTER TABLE devices ADD COLUMN moisture_max INTEGER DEFAULT 65"
            )

        if "last_raw" not in existing_columns:
            db.execute(
                "ALTER TABLE devices ADD COLUMN last_raw INTEGER"
            )

        db.commit()

    logger.info("Database initialized")


def get_device(device_id: str):
    with get_db() as db:
        return db.execute(
            "SELECT * FROM devices WHERE device_id = ?",
            (device_id,)
        ).fetchone()


def get_device_for_chat(chat_id: int):
    with get_db() as db:
        return db.execute(
            """
            SELECT * FROM devices
            WHERE chat_id = ?
            ORDER BY updated_at DESC
                LIMIT 1
            """,
            (chat_id,)
        ).fetchone()


def bind_device_to_chat(device_id: str, chat_id: int):
    with get_db() as db:
        db.execute("""
                   INSERT INTO devices (device_id, chat_id, plant_name)
                   VALUES (?, ?, 'Unknown')
                       ON CONFLICT(device_id) DO UPDATE SET
                       chat_id = excluded.chat_id
                   """, (device_id, chat_id))
        db.commit()


def save_plant_info(
        device_id: str,
        plant_name: str,
        moisture_min: int,
        moisture_max: int
):
    with get_db() as db:
        db.execute("""
                   INSERT INTO devices (
                       device_id,
                       plant_name,
                       moisture_min,
                       moisture_max
                   )
                   VALUES (?, ?, ?, ?)
                       ON CONFLICT(device_id) DO UPDATE SET
                       plant_name = excluded.plant_name,
                                                     moisture_min = excluded.moisture_min,
                                                     moisture_max = excluded.moisture_max
                   """, (
                       device_id,
                       plant_name,
                       moisture_min,
                       moisture_max
                   ))
        db.commit()


def save_measurement(device_id: str, moisture: int, raw: int):
    with get_db() as db:
        old_row = db.execute(
            "SELECT * FROM devices WHERE device_id = ?",
            (device_id,)
        ).fetchone()

        previous_moisture = (
            old_row["last_moisture"] if old_row else None
        )

        if old_row:
            db.execute("""
                       UPDATE devices
                       SET last_moisture = ?,
                           last_raw = ?,
                           updated_at = datetime('now')
                       WHERE device_id = ?
                       """, (moisture, raw, device_id))
        else:
            db.execute("""
                       INSERT INTO devices (
                           device_id,
                           last_moisture,
                           last_raw,
                           updated_at
                       )
                       VALUES (?, ?, ?, datetime('now'))
                       """, (device_id, moisture, raw))

        db.commit()

    return old_row, previous_moisture


# =========================================================
# PLANT MOISTURE THRESHOLDS
# =========================================================

def default_moisture_range(plant_name: str):
    """
    Returns an approximate moisture range.
    The values are starting points, not universal requirements.
    """

    name = plant_name.lower()

    if any(word in name for word in [
        "cactus", "succulent", "aloe"
    ]):
        return 10, 25

    if any(word in name for word in [
        "fern", "spathy", "peace lily"
    ]):
        return 45, 70

    if any(word in name for word in [
        "monstera", "ficus", "pothos"
    ]):
        return 30, 55

    return 35, 60


# =========================================================
# TELEGRAM COMMANDS
# =========================================================

@dp.message(Command("start"))
async def start_command(message: Message):
    await message.answer(
        "Welcome to FloraLink! 🌱\n\n"
        "I can help you monitor your plant's soil moisture "
        "and identify plants from photos.\n\n"
        "Available commands:\n"
        "/bind DEVICE_ID - connect your sensor\n"
        "/status - show the latest sensor reading\n"
        "/plant - show saved plant information\n"
        "/help - show this message\n\n"
        "You can also send me a plant photo."
    )


@dp.message(Command("help"))
async def help_command(message: Message):
    await start_command(message)


@dp.message(Command("bind"))
async def bind_command(message: Message):
    parts = (message.text or "").split(maxsplit=1)

    if len(parts) != 2 or not parts[1].strip():
        await message.answer(
            "Please provide your device ID.\n\n"
            "Example:\n"
            "/bind FLORALINK_001"
        )
        return

    device_id = parts[1].strip()

    if len(device_id) > 100:
        await message.answer("That device ID is too long.")
        return

    bind_device_to_chat(device_id, message.chat.id)

    await message.answer(
        f"Your device has been connected successfully! 🌱\n"
        f"Device ID: {device_id}\n\n"
        "Use /status to check the latest reading."
    )


@dp.message(Command("status"))
async def status_command(message: Message):
    row = get_device_for_chat(message.chat.id)

    if not row:
        await message.answer(
            "No device is connected yet.\n\n"
            "Connect one using:\n"
            "/bind DEVICE_ID"
        )
        return

    moisture = row["last_moisture"]
    plant_name = row["plant_name"] or "Unknown"

    if moisture is None:
        await message.answer(
            f"Device: {row['device_id']}\n"
            f"Plant: {plant_name}\n\n"
            "No measurements have been received yet."
        )
        return

    await message.answer(
        "🌱 FloraLink status\n\n"
        f"Device: {row['device_id']}\n"
        f"Plant: {plant_name}\n"
        f"Soil moisture: {moisture}%\n"
        f"Last update: {row['updated_at'] or 'Unknown'}"
    )


@dp.message(Command("plant"))
async def plant_command(message: Message):
    row = get_device_for_chat(message.chat.id)

    if not row:
        await message.answer(
            "No device is connected yet.\n"
            "Use /bind DEVICE_ID first."
        )
        return

    await message.answer(
        "🌿 Saved plant information\n\n"
        f"Plant: {row['plant_name'] or 'Unknown'}\n"
        f"Recommended soil moisture: "
        f"{row['moisture_min']}–{row['moisture_max']}%\n\n"
        "To update this information, send me a new plant photo."
    )


# =========================================================
# PHOTO HANDLER — OPENAI VISION
# =========================================================

@dp.message(F.photo)
async def photo_handler(message: Message):
    await message.answer(
        "🌿 I am analyzing your plant photo. Please wait..."
    )

    try:
        # Get the highest-resolution Telegram photo.
        photo = message.photo[-1]

        # Download photo into memory.
        telegram_file = await bot.get_file(photo.file_id)

        photo_buffer = BytesIO()

        await bot.download_file(
            telegram_file.file_path,
            destination=photo_buffer
        )

        photo_buffer.seek(0)

        # Convert image to base64.
        image_base64 = base64.b64encode(
            photo_buffer.read()
        ).decode("utf-8")

        image_url = (
            f"data:image/jpeg;base64,{image_base64}"
        )

        prompt = """
You are a houseplant identification assistant.

Analyze the supplied photo.

Return ONLY valid JSON with these fields:
{
  "plant_name": "Common English plant name",
  "moisture_min": 35,
  "moisture_max": 60,
  "care_tip_1": "One short practical care tip.",
  "care_tip_2": "One short practical care tip."
}

Rules:
- Identify the plant as accurately as possible.
- If you are uncertain, say "Possibly: [plant name]".
- moisture_min and moisture_max must be integers from 0 to 100.
- Give an approximate soil moisture range suitable for this plant.
- Care tips must be short and practical.
- Do not claim certainty if the photo is unclear.
- Do not include Markdown or text outside the JSON.
"""

        response = await openai_client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": prompt
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": image_url
                            }
                        }
                    ]
                }
            ],
            response_format={"type": "json_object"},
            max_tokens=300
        )

        result_text = response.choices[0].message.content

        if not result_text:
            raise ValueError("The AI returned an empty response")

        plant_data = json.loads(result_text)

        plant_name = str(
            plant_data.get("plant_name", "Unknown")
        )[:100]

        moisture_min = int(
            plant_data.get("moisture_min", 35)
        )

        moisture_max = int(
            plant_data.get("moisture_max", 60)
        )

        moisture_min = max(0, min(100, moisture_min))
        moisture_max = max(0, min(100, moisture_max))

        if moisture_min > moisture_max:
            moisture_min, moisture_max = moisture_max, moisture_min

        # Use the connected device if available.
        device = get_device_for_chat(message.chat.id)

        if device:
            save_plant_info(
                device["device_id"],
                plant_name,
                moisture_min,
                moisture_max
            )

            saved_message = (
                "\n\nYour plant information has been saved "
                "to your connected device."
            )
        else:
            saved_message = (
                "\n\nNo device is connected yet. "
                "Use /bind DEVICE_ID to connect your sensor."
            )

        tip_1 = str(
            plant_data.get("care_tip_1", "Avoid overwatering.")
        )[:150]

        tip_2 = str(
            plant_data.get("care_tip_2", "Check the soil regularly.")
        )[:150]

        answer = (
            "🌿 Plant identification\n\n"
            f"Plant: {plant_name}\n"
            f"Recommended soil moisture: "
            f"{moisture_min}–{moisture_max}%\n\n"
            f"Care tips:\n"
            f"1. {tip_1}\n"
            f"2. {tip_2}"
            f"{saved_message}"
        )

        await message.answer(answer)

    except Exception:
        logger.exception("Plant photo analysis failed")

        await message.answer(
            "Sorry, I could not analyze this photo.\n\n"
            "Please try again with a clearer picture "
            "of the plant and its leaves."
        )


# =========================================================
# FASTAPI REQUEST MODEL
# =========================================================

class MoistureRequest(BaseModel):
    device_id: str
    moisture: int
    raw: int


# =========================================================
# MOISTURE API
# =========================================================


# =========================================================
# FASTAPI APPLICATION AND BOT LIFECYCLE
# =========================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_database()

    polling_task = asyncio.create_task(
        dp.start_polling(bot)
    )

    logger.info("FloraLink server started")

    try:
        yield
    finally:
        polling_task.cancel()

        try:
            await polling_task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Telegram polling stopped with an error")

        await bot.session.close()
        await openai_client.close()

        logger.info("FloraLink server stopped")


app = FastAPI(
    title="FloraLink API",
    lifespan=lifespan
)


# =========================================================
# HEALTH CHECK
# =========================================================

@app.get("/")
async def home():
    return {
        "status": "online",
        "service": "FloraLink"
    }


# =========================================================
# RECEIVE MOISTURE FROM ESP32
# =========================================================

@app.post("/api/moisture")
async def receive_moisture(
        data: MoistureRequest,
        x_device_key: str = Header(default=None, alias="x-device-key")
):
    # Check device API key.
    if x_device_key != DEVICE_API_KEY:
        raise HTTPException(
            status_code=401,
            detail="Invalid device API key"
        )

    if not data.device_id or len(data.device_id) > 100:
        raise HTTPException(
            status_code=400,
            detail="Invalid device ID"
        )

    if not 0 <= data.moisture <= 100:
        raise HTTPException(
            status_code=400,
            detail="Moisture must be between 0 and 100"
        )

    if data.raw < 0:
        raise HTTPException(
            status_code=400,
            detail="Raw value cannot be negative"
        )

    try:
        old_row, previous_moisture = save_measurement(
            data.device_id,
            data.moisture,
            data.raw
        )

        # Get plant settings.
        updated_row = get_device(data.device_id)

        plant_name = (
            updated_row["plant_name"]
            if updated_row and updated_row["plant_name"]
            else "Unknown"
        )

        moisture_min = (
            updated_row["moisture_min"]
            if updated_row and updated_row["moisture_min"] is not None
            else 35
        )

        chat_id = (
            updated_row["chat_id"]
            if updated_row
            else None
        )

        # Notify only when moisture crosses below the minimum.
        crossed_threshold = (
                data.moisture < moisture_min
                and (
                        previous_moisture is None
                        or previous_moisture >= moisture_min
                )
        )

        if chat_id and crossed_threshold:
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "⚠️ Low soil moisture alert!\n\n"
                        f"Plant: {plant_name}\n"
                        f"Current moisture: {data.moisture}%\n"
                        f"Recommended minimum: {moisture_min}%\n\n"
                        "Please check your plant's soil."
                    )
                )
            except Exception:
                logger.exception(
                    "Could not send moisture notification"
                )

        logger.info(
            "Measurement received: device=%s moisture=%s raw=%s",
            data.device_id,
            data.moisture,
            data.raw
        )

        return {
            "status": "success",
            "device_id": data.device_id,
            "moisture": data.moisture,
            "raw": data.raw,
            "plant": plant_name
        }

    except HTTPException:
        raise

    except Exception:
        logger.exception("Failed to process moisture measurement")

        raise HTTPException(
            status_code=500,
            detail="Internal server error"
        )

