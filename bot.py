import asyncio
import sqlite3
import logging
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PhoneNumberInvalidError,
    PasswordHashInvalidError,
    FloodWaitError
)

# --- CONFIGURATION ---
BOT_TOKEN = "9037321991:AAHAvPXYRzwli3fVSmCGnO5lBQUZ8l8OiiE"
API_ID = 34308628
API_HASH = "d99006bc3ac1a2cf7e9c164c0d22e3fc"
DB_FILE = "sessions_bot.db"

logging.basicConfig(level=logging.INFO)

# --- DATABASE SETUP ---
def init_db():
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            auto_delete_msg INTEGER DEFAULT 1
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            tg_user_id INTEGER,
            first_name TEXT,
            username TEXT,
            phone TEXT,
            session_string TEXT,
            status TEXT DEFAULT 'active'
        )
    """)
    conn.commit()
    conn.close()

def register_user(user_id: int):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    conn.commit()
    conn.close()

def get_user_setting(user_id: int) -> int:
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("SELECT auto_delete_msg FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else 1

def toggle_user_setting(user_id: int) -> int:
    current = get_user_setting(user_id)
    new_val = 0 if current == 1 else 1
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("UPDATE users SET auto_delete_msg = ? WHERE user_id = ?", (new_val, user_id))
    conn.commit()
    conn.close()
    return new_val

def save_session(user_id: int, tg_user_id: int, first_name: str, username: str, phone: str, session_string: str):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO sessions (user_id, tg_user_id, first_name, username, phone, session_string)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (user_id, tg_user_id, first_name, username, phone, session_string))
    conn.commit()
    conn.close()

def get_stats(user_id: int):
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users")
    total_users = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM sessions")
    total_sessions = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user_id,))
    user_sessions = cur.fetchone()[0]
    conn.close()
    return total_users, total_sessions, user_sessions

def get_latest_client_for_user(bot_user_id: int):
    """Return (tg_user_id, client) of the most recently saved account for this bot user."""
    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()
    cur.execute(
        "SELECT tg_user_id FROM sessions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
        (bot_user_id,)
    )
    row = cur.fetchone()
    conn.close()
    if row and row[0] in ACTIVE_CLIENTS:
        return row[0], ACTIVE_CLIENTS[row[0]]
    return None

# --- FSM STATES ---
class LoginFlow(StatesGroup):
    waiting_for_session = State()
    confirm_direct_login = State()
    waiting_for_phone = State()
    waiting_for_otp = State()
    waiting_for_2fa = State()

# --- INLINE KEYBOARDS ---
def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔑 Login (OTP/2FA)", callback_data="login_otp"),
            InlineKeyboardButton(text="⚡ Direct Login (No OTP/Pass)", callback_data="direct_login_start")
        ],
        [
            InlineKeyboardButton(text="⚙️ Settings", callback_data="settings"),
            InlineKeyboardButton(text="📊 Stats", callback_data="stats")
        ]
    ])

def confirm_login_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Direct Login Account", callback_data="execute_direct_login"),
            InlineKeyboardButton(text="❌ Cancel", callback_data="cancel_action")
        ]
    ])

def cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel", callback_data="cancel_action")]
    ])

def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Back to Menu", callback_data="back_main")]
    ])

def instant_login_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Generate New Link", callback_data="refresh_link")]
    ])

def retry_link_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Retry Link Generation", callback_data="refresh_link")],
        [InlineKeyboardButton(text="🔙 Back to Menu", callback_data="back_main")]
    ])

# --- BOT & DISPATCHER ---
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

ACTIVE_CLIENTS: dict[int, TelegramClient] = {}
PENDING_LOGINS: dict[int, TelegramClient] = {}

# --- CONNECTION HELPERS (FIX for "Cannot send requests while disconnected") ---
async def ensure_connected(client: TelegramClient) -> bool:
    """Make sure the Telethon client is connected AND authorized."""
    try:
        if client is None:
            return False
        if not client.is_connected():
            await client.connect()
            await asyncio.sleep(0.3)
        return await client.is_user_authorized()
    except Exception as e:
        logging.error(f"ensure_connected failed: {e}")
        return False


async def safe_qr_login(client: TelegramClient):
    """
    Robust wrapper around client.qr_login() that reconnects and retries
    once if the client happens to be disconnected.
    """
    last_err = None
    for attempt in range(2):
        try:
            if not client.is_connected():
                await client.connect()
                await asyncio.sleep(0.4)
            return await client.qr_login()
        except Exception as e:
            last_err = e
            logging.warning(f"qr_login attempt {attempt + 1} failed: {e}")
            if attempt == 0:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(1)
    raise last_err


async def cleanup_pending_client(user_id: int):
    client = PENDING_LOGINS.pop(user_id, None)
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass


# --- INSTANT LOGIN LINK ---
async def send_instant_login_link(target_msg: Message, client: TelegramClient):
    """Generate and send a one-tap tg://login?token=... deep link."""
    try:
        qr_login = await safe_qr_login(client)
        login_url = qr_login.url
    except Exception as e:
        logging.error(f"send_instant_login_link failed: {e}")
        try:
            await target_msg.answer(
                "⚠️ **Instant login link could not be generated.**\n\n"
                f"`{str(e)[:150]}`\n\n"
                "Your account is still logged in — you can retry the link below.",
                parse_mode="Markdown",
                reply_markup=retry_link_kb()
            )
        except Exception:
            pass
        return

    try:
        info_msg = await target_msg.answer(
            "🚀 **Instant Login to Telegram App**\n\n"
            "Tap the link below **on your phone** to instantly log this account into your Telegram app "
            "and see all messages syncing in real time:\n\n"
            f"👉 [🔗 Open Telegram & Log In]({login_url})\n\n"
            "⏱ *Link expires in ~30 seconds — tap 🔄 below for a fresh one.*\n"
            "🔐 *If 2FA is enabled, you'll be prompted for your password inside the app.*",
            parse_mode="Markdown",
            disable_web_page_preview=True,
            reply_markup=instant_login_kb()
        )
    except Exception as e:
        logging.error(f"Failed to send link message: {e}")
        return

    asyncio.create_task(wait_for_qr_login(qr_login, info_msg, timeout=35))


async def wait_for_qr_login(qr_login, info_msg: Message, timeout: int = 35):
    try:
        user = await asyncio.wait_for(qr_login.wait(), timeout=timeout)
        try:
            await info_msg.edit_text(
                f"✅ **Telegram App Logged In!**\n\n"
                f"Account **{user.first_name}** is now active on your Telegram app. "
                f"All messages are syncing in real time.",
                parse_mode="Markdown"
            )
        except Exception:
            pass
    except asyncio.TimeoutError:
        pass
    except SessionPasswordNeededError:
        try:
            await info_msg.edit_text(
                "🔐 **2FA Required**\n\n"
                "Please complete the password prompt in your Telegram app.",
                parse_mode="Markdown"
            )
        except Exception:
            pass
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logging.error(f"QR wait error: {e}")


@dp.callback_query(F.data == "refresh_link")
async def cb_refresh_link(callback: CallbackQuery):
    result = get_latest_client_for_user(callback.from_user.id)
    if not result:
        await callback.answer("No active account found. Please log in first.", show_alert=True)
        return

    tg_user_id, client = result

    if not await ensure_connected(client):
        await callback.answer(
            "Client is disconnected. Please log in again from the menu.",
            show_alert=True
        )
        return

    try:
        qr_login = await safe_qr_login(client)
        login_url = qr_login.url
    except Exception as e:
        logging.error(f"refresh_link qr_login failed: {e}")
        await callback.answer(f"Error: {str(e)[:100]}", show_alert=True)
        return

    try:
        await callback.message.edit_text(
            "🚀 **Fresh Login Link (Tap on Your Phone)**\n\n"
            f"👉 [🔗 Open Telegram & Log In]({login_url})\n\n"
            "⏱ *Valid for ~30 seconds.*",
            parse_mode="Markdown",
            disable_web_page_preview=True,
            reply_markup=instant_login_kb()
        )
    except Exception as e:
        logging.error(f"refresh_link edit failed: {e}")

    asyncio.create_task(wait_for_qr_login(qr_login, callback.message, timeout=35))
    await callback.answer("✅ New link generated")


# --- FINALIZE LOGIN ---
async def finalize_account_login(
    target_msg: Message,
    bot_user_id: int,
    client: TelegramClient,
    session_str: str,
    show_session_key: bool = False
):
    me = await client.get_me()
    username = f"@{me.username}" if me.username else "No Username"
    phone = f"+{me.phone}" if me.phone else "Hidden"

    save_session(
        user_id=bot_user_id,
        tg_user_id=me.id,
        first_name=me.first_name or "User",
        username=username,
        phone=phone,
        session_string=session_str
    )
    ACTIVE_CLIENTS[me.id] = client

    session_block = (
        f"\n🔑 **Generated Session String:**\n`{session_str}`\n"
        if show_session_key else "\nYour session is now stored and active."
    )

    await target_msg.answer(
        f"✅ **Account Logged In Successfully!**\n\n"
        f"👤 **Name:** {me.first_name}\n"
        f"🆔 **User ID:** `{me.id}`\n"
        f"🔗 **Username:** {username}\n"
        f"📱 **Phone:** `{phone}`"
        f"{session_block}",
        reply_markup=back_kb(),
        parse_mode="Markdown"
    )

    # Generate instant login link (never raises — failures are reported inline)
    await send_instant_login_link(target_msg, client)


# --- START & NAVIGATION ---
@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await cleanup_pending_client(message.from_user.id)
    await state.clear()
    register_user(message.from_user.id)
    await message.answer(
        f"👋 **Welcome, {message.from_user.first_name}!**\n\n"
        "Manage and connect your Telegram accounts seamlessly.\n"
        "Choose an option below to get started:",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )

@dp.callback_query(F.data == "back_main")
async def cb_back_main(callback: CallbackQuery, state: FSMContext):
    await cleanup_pending_client(callback.from_user.id)
    await state.clear()
    await callback.message.edit_text(
        "🏠 **Main Menu**\nChoose an option below:",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )
    await callback.answer()

@dp.callback_query(F.data == "cancel_action")
async def cb_cancel_action(callback: CallbackQuery, state: FSMContext):
    await cleanup_pending_client(callback.from_user.id)
    await state.clear()
    await callback.message.edit_text(
        "🚫 **Action Cancelled.**\nReturned to main menu:",
        reply_markup=main_menu_kb(),
        parse_mode="Markdown"
    )
    await callback.answer()

# --- FLOW 1: PHONE + OTP + 2FA ---
@dp.callback_query(F.data == "login_otp")
async def cb_login_otp(callback: CallbackQuery, state: FSMContext):
    await cleanup_pending_client(callback.from_user.id)
    await state.set_state(LoginFlow.waiting_for_phone)
    await callback.message.edit_text(
        "🔑 **Login via Phone + OTP + 2FA**\n\n"
        "Send your phone number with country code (e.g., `+919876543210`):",
        reply_markup=cancel_kb(),
        parse_mode="Markdown"
    )
    await callback.answer()

@dp.message(LoginFlow.waiting_for_phone)
async def handle_phone_input(message: Message, state: FSMContext):
    phone = message.text.strip().replace(" ", "")
    if not phone.startswith("+") or not phone[1:].isdigit():
        await message.answer(
            "⚠️ Invalid format. Include the `+` and country code (e.g., `+919876543210`).",
            reply_markup=cancel_kb()
        )
        return

    status_msg = await message.answer("⏳ **Sending OTP to Telegram...**", parse_mode="Markdown")
    client = TelegramClient(StringSession(), API_ID, API_HASH)

    try:
        await client.connect()
        sent_code = await client.send_code_request(phone)
        PENDING_LOGINS[message.from_user.id] = client

        await state.update_data(phone=phone, phone_code_hash=sent_code.phone_code_hash)
        await state.set_state(LoginFlow.waiting_for_otp)

        await status_msg.edit_text(
            f"📩 **OTP Sent to `{phone}`!**\n\n"
            "Enter the 5-digit verification code you received.\n"
            "💡 *Tip: You can send it with spaces (e.g., `1 2 3 4 5`) so Telegram doesn't invalidate it:*",
            reply_markup=cancel_kb(),
            parse_mode="Markdown"
        )
    except PhoneNumberInvalidError:
        await client.disconnect()
        await status_msg.edit_text("❌ **Invalid phone number.** Try again or press Cancel:", reply_markup=cancel_kb(), parse_mode="Markdown")
    except FloodWaitError as e:
        await client.disconnect()
        await status_msg.edit_text(f"⏳ **Rate limited by Telegram.** Wait `{e.seconds}` seconds before retrying.", reply_markup=back_kb(), parse_mode="Markdown")
        await state.clear()
    except Exception as e:
        await client.disconnect()
        await status_msg.edit_text(f"⚠️ **Error:** `{str(e)}`", reply_markup=back_kb(), parse_mode="Markdown")
        await state.clear()

@dp.message(LoginFlow.waiting_for_otp)
async def handle_otp_input(message: Message, state: FSMContext):
    otp_code = message.text.strip().replace(" ", "").replace("-", "")
    if not otp_code.isdigit():
        await message.answer("⚠️ OTP must contain digits only. Try again:", reply_markup=cancel_kb())
        return

    client = PENDING_LOGINS.get(message.from_user.id)
    if not client:
        await state.clear()
        await message.answer("⚠️ Session expired. Start login again from the menu.", reply_markup=main_menu_kb())
        return

    data = await state.get_data()
    phone = data.get("phone")
    phone_code_hash = data.get("phone_code_hash")

    status_msg = await message.answer("⏳ **Verifying OTP...**", parse_mode="Markdown")

    try:
        await client.sign_in(phone=phone, code=otp_code, phone_code_hash=phone_code_hash)

        PENDING_LOGINS.pop(message.from_user.id, None)
        session_str = client.session.save()
        try:
            await status_msg.delete()
        except Exception:
            pass
        await finalize_account_login(message, message.from_user.id, client, session_str, show_session_key=True)
        await state.clear()

    except PhoneCodeInvalidError:
        await status_msg.edit_text("❌ **Invalid OTP.** Check the code and enter it again:", reply_markup=cancel_kb(), parse_mode="Markdown")
    except PhoneCodeExpiredError:
        await cleanup_pending_client(message.from_user.id)
        await state.clear()
        await status_msg.edit_text("⌛ **OTP Expired.** Please start login again.", reply_markup=back_kb(), parse_mode="Markdown")
    except SessionPasswordNeededError:
        await state.set_state(LoginFlow.waiting_for_2fa)
        await status_msg.edit_text(
            "🔐 **Two-Step Verification (2FA) Enabled**\n\n"
            "Enter your Telegram Cloud Password now:",
            reply_markup=cancel_kb(),
            parse_mode="Markdown"
        )
    except Exception as e:
        await cleanup_pending_client(message.from_user.id)
        await state.clear()
        await status_msg.edit_text(f"⚠️ **Login Error:** `{str(e)}`", reply_markup=back_kb(), parse_mode="Markdown")

@dp.message(LoginFlow.waiting_for_2fa)
async def handle_2fa_input(message: Message, state: FSMContext):
    password = message.text.strip()

    try:
        await message.delete()
    except Exception:
        pass

    client = PENDING_LOGINS.get(message.from_user.id)
    if not client:
        await state.clear()
        await message.answer("⚠️ Login session expired. Please start again.", reply_markup=main_menu_kb())
        return

    status_msg = await message.answer("⏳ **Verifying 2FA Password...**", parse_mode="Markdown")

    try:
        await client.sign_in(password=password)

        PENDING_LOGINS.pop(message.from_user.id, None)
        session_str = client.session.save()
        try:
            await status_msg.delete()
        except Exception:
            pass
        await finalize_account_login(message, message.from_user.id, client, session_str, show_session_key=True)
        await state.clear()

    except PasswordHashInvalidError:
        await status_msg.edit_text("❌ **Wrong 2FA Password.** Try entering it again:", reply_markup=cancel_kb(), parse_mode="Markdown")
    except Exception as e:
        await cleanup_pending_client(message.from_user.id)
        await state.clear()
        await status_msg.edit_text(f"⚠️ **2FA Error:** `{str(e)}`", reply_markup=back_kb(), parse_mode="Markdown")

# --- FLOW 2: DIRECT LOGIN ---
@dp.callback_query(F.data == "direct_login_start")
async def cb_direct_login_start(callback: CallbackQuery, state: FSMContext):
    await cleanup_pending_client(callback.from_user.id)
    await state.set_state(LoginFlow.waiting_for_session)
    await callback.message.edit_text(
        "⚡ **Direct Login (Without OTP / 2FA)**\n\n"
        "Please send your **Telethon Session Key / String** now:",
        reply_markup=cancel_kb(),
        parse_mode="Markdown"
    )
    await callback.answer()

@dp.message(LoginFlow.waiting_for_session)
async def receive_session_string(message: Message, state: FSMContext):
    session_str = message.text.strip()

    if get_user_setting(message.from_user.id) == 1:
        try:
            await message.delete()
        except Exception:
            pass

    if len(session_str) < 50:
        await message.answer("⚠️ Invalid session key format. Send a valid Telethon string session or press Cancel.", reply_markup=cancel_kb())
        return

    await state.update_data(session_string=session_str)
    await state.set_state(LoginFlow.confirm_direct_login)

    await message.answer(
        "🔐 **Session Key Received**\n\n"
        "Click **Direct Login Account** to verify and connect this account automatically, or **Cancel** to abort.",
        reply_markup=confirm_login_kb(),
        parse_mode="Markdown"
    )

@dp.callback_query(LoginFlow.confirm_direct_login, F.data == "execute_direct_login")
async def cb_execute_direct_login(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    session_str = data.get("session_string")

    status_msg = await callback.message.edit_text(
        "⏳ **Connecting to Telegram... Please wait.**",
        parse_mode="Markdown"
    )

    client = TelegramClient(StringSession(session_str), API_ID, API_HASH)
    connected = False
    try:
        await client.connect()
        connected = True
        if not await client.is_user_authorized():
            await client.disconnect()
            connected = False
            await callback.message.edit_text(
                "❌ **Login Failed!**\nThis session string is expired, revoked, or invalid.",
                reply_markup=back_kb(),
                parse_mode="Markdown"
            )
            await state.clear()
            await callback.answer()
            return

        # ⚠️ FIX: do NOT delete callback.message here.
        # We keep it as the target so finalize/answer works.
        await finalize_account_login(callback.message, callback.from_user.id, client, session_str, show_session_key=False)

        # Safe cleanup of the "Connecting..." message now that finalize finished.
        try:
            await callback.message.delete()
        except Exception:
            pass

    except Exception as e:
        if connected:
            try:
                await client.disconnect()
            except Exception:
                pass
        try:
            await callback.message.edit_text(
                f"⚠️ **Connection Error:**\n`{str(e)[:150]}`",
                reply_markup=back_kb(),
                parse_mode="Markdown"
            )
        except Exception:
            pass
    finally:
        await state.clear()
        await callback.answer()

# --- SETTINGS & STATS ---
@dp.callback_query(F.data == "settings")
async def cb_settings(callback: CallbackQuery):
    auto_del = get_user_setting(callback.from_user.id)
    status_icon = "ON ✅" if auto_del == 1 else "OFF ❌"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🗑 Auto-Delete Session Msg: {status_icon}", callback_data="toggle_autodel")],
        [InlineKeyboardButton(text="🔙 Back to Menu", callback_data="back_main")]
    ])
    await callback.message.edit_text(
        "⚙️ **Bot Settings**\n\n"
        "• **Auto-Delete Session Msg:** Automatically deletes your session key message from chat after you paste it.",
        reply_markup=kb,
        parse_mode="Markdown"
    )
    await callback.answer()

@dp.callback_query(F.data == "toggle_autodel")
async def cb_toggle_autodel(callback: CallbackQuery):
    toggle_user_setting(callback.from_user.id)
    await cb_settings(callback)

@dp.callback_query(F.data == "stats")
async def cb_stats(callback: CallbackQuery):
    total_users, total_sessions, user_sessions = get_stats(callback.from_user.id)
    await callback.message.edit_text(
        "📊 **Bot & Account Statistics**\n\n"
        f"👥 **Total Bot Users:** `{total_users}`\n"
        f"🔐 **Total Connected Accounts:** `{total_sessions}`\n"
        f"📂 **Your Saved Accounts:** `{user_sessions}`\n"
        f"🟢 **Live Active Clients:** `{len(ACTIVE_CLIENTS)}`",
        reply_markup=back_kb(),
        parse_mode="Markdown"
    )
    await callback.answer()

# --- ENTRY POINT ---
async def main():
    init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
