import os
import asyncio
import sqlite3
import base64
import json

from io import BytesIO
from contextlib import asynccontextmanager, contextmanager, suppress

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message

from openai import AsyncOpenAI


# ==========================================
# CONFIGURATION
# ==========================================

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
DEVICE_KEY = os.environ["DEVICE_API_KEY"]
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

DB = "flora.db"

SERVER_URL = "https://floralink.onrender.com"

bot = Bot(token=TOKEN)
dp = Dispatcher()

ai_client = (
    AsyncOpenAI(api_key=OPENAI_API_KEY)
    if OPENAI_API_KEY
    else None
)


# ==========================================
# DATABASE
# ==========================================

@contextmanager
def db():
    con = sqlite3.connect(DB, timeout=30)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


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


def get_threshold(plant):
    plant = (plant or "").lower()

    if any(name in plant for name in (
            "cactus", "succulent", "кактус", "суккулент"
    )):
        return 15

    if any(name in plant for name in (
            "fern", "spathiphyllum", "папоротник", "спатифиллум"
    )):
        return 50

    return 35


# ==========================================
# START COMMAND
# ==========================================

@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "🌱 Welcome to FloraLink!\n\n"
        "Send your device code to connect it "
        "(for example: FL-001).\n\n"
        "You can also send a plant photo to identify it.\n\n"
        "Commands:\n"
        "/status - Check soil moisture"
    )


# ==========================================
# STATUS COMMAND
# ==========================================

@dp.message(Command("status"))
async def status(message: Message):

    with db() as con:
        row = con.execute(
            """
            SELECT device_id, plant_name, last_moisture, updated_at
            FROM devices
            WHERE chat_id=?
            """,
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

    threshold = get_threshold(plant)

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


# ==========================================
# PHOTO HANDLER - OPENAI VISION
# ==========================================

@dp.message(F.photo)
async def photo_handler(message: Message):

    if ai_client is None:
        await message.answer(
            "Plant identification is currently unavailable. "
            "Please contact the administrator."
        )
        return

    await message.answer("🔍 Identifying your plant...")

    try:
        photo = message.photo[-1]

        image_data = BytesIO()

        await bot.download(
            photo,
            destination=image_data
        )

        image_data.seek(0)

        encoded_image = base64.b64encode(
            image_data.getvalue()
        ).decode("utf-8")

        response = await ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a professional indoor plant expert. "
                        "Identify plants carefully. "
                        "Do not invent an identification if the image "
                        "is unclear. Respond in English only. "
                        "Return valid JSON with these fields: "
                        "plant_name, moisture_range, tips. "
                        "The tips field must contain exactly two "
                        "short care tips."
                    )
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Identify the indoor plant in this photo. "
                                "Give its recommended soil moisture range "
                                "in percent and two short care tips. "
                                "Keep the response concise."
                            )
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": (
                                        "data:image/jpeg;base64,"
                                        + encoded_image
                                )
                            }
                        }
                    ]
                }
            ],
            response_format={"type": "json_object"},
            max_tokens=250
        )

        result = json.loads(
            response.choices[0].message.content
        )

        plant = str(result.get("plant_name", "Unknown plant"))
        moisture_range = str(
            result.get("moisture_range", "Not available")
        )

        tips = result.get("tips", [])

        if not isinstance(tips, list):
            tips = []

        tips = [str(tip) for tip in tips[:2]]

        # Save plant name for the connected device
        with db() as con:
            con.execute(
                """
                UPDATE devices
                SET plant_name=?
                WHERE chat_id=?
                """,
                (plant, message.chat.id)
            )

        answer = (
            f"🌿 Plant identified!\n\n"
            f"Plant: {plant}\n"
            f"Recommended soil moisture: {moisture_range}\n\n"
            f"Care tips:\n"
        )

        if tips:
            for index, tip in enumerate(tips, 1):
                answer += f"{index}. {tip}\n"
        else:
            answer += "Care tips are unavailable.\n"

        await message.answer(answer[:4000])

    except Exception as error:
        print("PHOTO ERROR:", repr(error))

        await message.answer(
            "Sorry, I could not identify this plant. "
            "Please try sending another photo."
        )


# ==========================================
# CONNECT DEVICE
# ==========================================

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
                """
                UPDATE devices
                SET chat_id=?
                WHERE device_id=?
                """,
                (message.chat.id, device_id)
            )
        else:
            con.execute(
                """
                INSERT INTO devices(device_id, chat_id)
                VALUES (?, ?)
                """,
                (device_id, message.chat.id)
            )

    await message.answer(
        f"✅ Device {device_id} successfully connected!\n"
        "Use /status to check soil moisture."
    )


# ==========================================
# ESP32 DATA MODEL
# ==========================================

class MoistureData(BaseModel):
    device_id: str
    moisture: int
    raw: int


# ==========================================
# APPLICATION LIFESPAN
# ==========================================

@asynccontextmanager
async def lifespan(app: FastAPI):

    init_db()

    polling = asyncio.create_task(
        dp.start_polling(
            bot,
            handle_signals=False,
            close_bot_session=False
        )
    )

    yield

    await dp.stop_polling()

    polling.cancel()

    with suppress(asyncio.CancelledError):
        await polling

    await bot.session.close()

    if ai_client:
        await ai_client.close()


# ==========================================
# FASTAPI APPLICATION
# ==========================================

app = FastAPI(
    title="FloraLink API",
    lifespan=lifespan,
    telemetry={
        "logs": False,
        "metrics": False,
        "tracing": False
    }
)


# ==========================================
# HOME PAGE
# ==========================================

@app.get("/")
async def home():

    return {
        "project": "FloraLink",
        "status": "online"
    }


# ==========================================
# RECEIVE ESP32 MOISTURE DATA
# ==========================================

@app.post("/api/moisture")
async def receive_data(
        data: MoistureData,
        x_device_key: str = Header(default="")
):

    if x_device_key != DEVICE_KEY:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized"
        )

    if not 0 <= data.moisture <= 100:
        raise HTTPException(
            status_code=400,
            detail="Invalid moisture"
        )

    if not data.device_id.startswith("FL-"):
        raise HTTPException(
            status_code=400,
            detail="Invalid device ID"
        )

    notification = None

    with db() as con:

        row = con.execute(
            """
            SELECT chat_id, plant_name, last_moisture
            FROM devices
            WHERE device_id=?
            """,
            (data.device_id,)
        ).fetchone()

        if not row:

            con.execute(
                """
                INSERT INTO devices (
                    device_id,
                    last_moisture,
                    updated_at
                )
                VALUES (?, ?, datetime('now'))
                """,
                (data.device_id, data.moisture)
            )

        else:

            chat_id, plant, previous_moisture = row

            threshold = get_threshold(plant)

            became_dry = (
                                 previous_moisture is None
                                 or previous_moisture >= threshold
                         ) and data.moisture < threshold

            con.execute(
                """
                UPDATE devices
                SET last_moisture=?,
                    updated_at=datetime('now')
                WHERE device_id=?
                """,
                (data.moisture, data.device_id)
            )

            if chat_id and became_dry:

                notification = (
                    chat_id,
                    f"⚠️ Watering required!\n"
                    f"Plant: {plant}\n"
                    f"Soil moisture: {data.moisture}%\n"
                    f"Please water your plant."
                )

    if notification:

        try:
            await bot.send_message(*notification)

        except Exception as error:
            print("TELEGRAM NOTIFICATION ERROR:", repr(error))

    return {
        "status": "ok",
        "device_id": data.device_id,
        "moisture": data.moisture
    }