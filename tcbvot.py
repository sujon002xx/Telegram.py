import os
import sys
import subprocess
import importlib
import asyncio
import shutil
import logging
from threading import Thread
from datetime import datetime, timedelta, timezone

# --- DYNAMIC PYREBASE4 INSTALLATION (BYPASS HOSTER) ---
try:
    importlib.import_module('pyrebase')
except ImportError:
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "Pyrebase4"])
    except Exception as e:
        print(f"Dynamic install error: {e}")

# Dynamic Import
pyrebase = importlib.import_module('pyrebase')

# Library Imports
from telethon import TelegramClient, events, Button, functions, types
from telethon.sessions import MemorySession  
from telethon.errors import (
    SessionPasswordNeededError, PhoneCodeInvalidError, 
    FloodWaitError, PhoneCodeExpiredError
)
from flask import Flask

# Suppress Flask Werkzeug logs to keep the console clean
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

# ===============================
# ⚙️ CONFIGURATION & PATH RESOLUTION
# ===============================
API_ID = 33051805
API_HASH = '1d1cc0d5d44e87936c7b9fabe7213db3'
BOT_TOKEN = '8238932591:AAHTy8HWlHzzGToLZuhbEvjLdAeZ2pHqdh0'
ADMIN_ID = 8404893492

# Get absolute path of current script directory to avoid permission issues
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SESSION_DIR = os.path.join(BASE_DIR, "sessions")
TEMP_SESSION_DIR = os.path.join(BASE_DIR, "temp_sessions")

if not os.path.exists(SESSION_DIR): os.makedirs(SESSION_DIR)
if not os.path.exists(TEMP_SESSION_DIR): os.makedirs(TEMP_SESSION_DIR)

# Firebase Configuration
firebase_config = {
    "apiKey": "AIzaSyAmPG5lY9Hc6t03NVlhZZgpR0OiWBdiwoM",
    "authDomain": "telegram-bot-7efd8.firebaseapp.com",
    "databaseURL": "https://telegram-bot-7efd8-default-rtdb.firebaseio.com",
    "projectId": "telegram-bot-7efd8",
    "storageBucket": "telegram-bot-7efd8.firebasestorage.app",
    "messagingSenderId": "143531458606",
    "appId": "1:143531458606:web:7a71d68826666c4edc1fbf",
    "measurementId": "G-MKTPVZNS60"
}

try:
    firebase = pyrebase.initialize_app(firebase_config)
    db = firebase.database()
except Exception as e:
    print(f"Database Error: {e}")

# Main Bot Client (Uses MemorySession)
bot = TelegramClient(MemorySession(), API_ID, API_HASH).start(bot_token=BOT_TOKEN)

# State Management
user_state = {}
temp_data = {} 
bad_account_logs = [] 

# ===============================
# 🌐 KEEP ALIVE SERVER
# ===============================
app = Flask(__name__)

@app.route('/')
def home(): return "Bot is Running..."

def run_web():
    app.run(host="0.0.0.0", port=8080)

def keep_alive():
    t = Thread(target=run_web)
    t.start()

# ===============================
# 🛠 ASYNC DATABASE HELPER FUNCTIONS
# ===============================
async def db_get_config(key):
    return await asyncio.to_thread(lambda: db.child("settings").child(key).get().val())

async def db_set_config(key, val):
    await asyncio.to_thread(lambda: db.child("settings").child(key).set(val))

async def db_update_balance(uid, amount, set_zero=False):
    def update():
        try:
            current = db.child("users").child(uid).child("balance").get().val() or 0.0
            new_bal = 0.0 if set_zero else round(current + float(amount), 2)
            db.child("users").child(uid).update({"balance": new_bal})
            return new_bal
        except: return 0.0
    return await asyncio.to_thread(update)

async def db_get_capacity():
    return await asyncio.to_thread(lambda: db.child("capacity").get().val() or {})

async def db_get_user(uid):
    return await asyncio.to_thread(lambda: db.child("users").child(uid).get().val())

async def db_get_history(uid):
    return await asyncio.to_thread(lambda: db.child("history").child(uid).get().val() or {})

def get_simple_time():
    utc = datetime.now(timezone.utc) + timedelta(hours=6)
    return utc.strftime("%d/%m/%Y %H:%M:%S")

def parse_iso(dt_str):
    try:
        return datetime.fromisoformat(dt_str)
    except:
        return datetime.now(timezone.utc)

async def is_joined(user_id):
    ch = await db_get_config("force_channel")
    if not ch: return True
    try:
        await bot(functions.channels.GetParticipantRequest(channel=ch, participant=user_id))
        return True
    except: return False

def log_bad_account(uid, phone, reason):
    reason_escaped = str(reason).replace("_", "\\_").replace("*", "\\*")
    entry = f"🆔 ID: `{uid}` | 📱 `{phone}` | ❌ {reason_escaped}"
    bad_account_logs.append(entry)

# ===============================
# 🧹 BACKGROUND TASK (CLEANUP IDLE SESSIONS)
# ===============================
async def cleanup_idle_sessions():
    while True:
        await asyncio.sleep(60) 
        now = datetime.now()
        to_delete = []
        
        for uid, data in list(temp_data.items()):
            last_act = data.get("last_active", now)
            if (now - last_act).total_seconds() > 300:
                to_delete.append(uid)
                
        for uid in to_delete:
            try:
                data = temp_data.pop(uid, None)
                if data and data.get("client"):
                    client = data["client"]
                    if client.is_connected():
                        await client.disconnect()
                    phone = data.get("phone")
                    sess_path = os.path.join(TEMP_SESSION_DIR, f"{phone}.session")
                    if os.path.exists(sess_path):
                        os.remove(sess_path)
            except Exception as e:
                print(f"Error cleaning idle session: {e}")

# ===============================
# 🔐 BULK 2FA MASTER PROCESSOR
# ===============================
async def bulk_change_2fa(event, filter_cc=None, new_pass=None, disable=False):
    files = [f for f in os.listdir(SESSION_DIR) if f.endswith(".session")]
    if filter_cc:
        files = [f for f in files if f.startswith(filter_cc)]
        
    if not files:
        await event.respond("❌ No session files found to update.")
        return
        
    progress_msg = await event.respond(f"🔄 **Updating 2FA for {len(files)} sessions... Please wait.**")
    success_count = 0
    fail_count = 0
    
    cap_data = await db_get_capacity()
    
    for fname in files:
        phone = fname[:-8]
        sess_path = os.path.join(SESSION_DIR, phone)
        client = TelegramClient(sess_path, API_ID, API_HASH)
        try:
            await client.connect()
            if await client.is_user_authorized():
                found_cc = None
                for cc in cap_data:
                    if phone.startswith(cc):
                        found_cc = cc
                        break
                current_pass = cap_data[found_cc].get("pass") if found_cc else None
                
                if disable:
                    await client.edit_2fa(current_password=current_pass, new_password=None)
                else:
                    await client.edit_2fa(current_password=current_pass, new_password=new_pass)
                success_count += 1
            else:
                fail_count += 1
            await client.disconnect()
        except Exception:
            fail_count += 1
            if client.is_connected():
                await client.disconnect()
                
    action_name = "Disabled" if disable else f"Set to '{new_pass}'"
    await bot.delete_messages(event.chat_id, progress_msg.id)
    await event.respond(f"✅ **Bulk 2FA Update Completed!**\n\n➔ Target: `{filter_cc if filter_cc else 'Global'}`\n➔ Action: `{action_name}`\n➔ Success: `{success_count}`\n➔ Failed: `{fail_count}`")

# ===============================
# ⏱ AUTOMATIC HOLDING CHECKER (BACKGROUND RUNNER)
# ===============================
async def verify_and_credit_session(uid, phone, record, status_msg=None, manual=False):
    sess_path = os.path.join(SESSION_DIR, phone)
    client = TelegramClient(sess_path, API_ID, API_HASH)
    rate = record.get("rate", 0.0)
    
    try:
        await client.connect()
        authorized = await client.is_user_authorized()
        
        if not authorized:
            await client.disconnect()
            await asyncio.to_thread(lambda: db.child("history").child(uid).child(phone).update({"status": "Failed (Logged Out)"}))
            sess_file = os.path.join(SESSION_DIR, f"{phone}.session")
            if os.path.exists(sess_file): os.remove(sess_file)
            
            msg = f"❌ **Claim Failed!**\nSession `{phone}` is no longer logged in. This balance is forfeited."
            await bot.send_message(int(uid), msg)
            return False
            
        # Check if other devices are logged in
        auths = await client(functions.account.GetAuthorizationsRequest())
        if len(auths.authorizations) > 1:
            await client.disconnect()
            await asyncio.to_thread(lambda: db.child("history").child(uid).child(phone).update({"status": "Failed (Multi-device)"}))
            sess_file = os.path.join(SESSION_DIR, f"{phone}.session")
            if os.path.exists(sess_file): os.remove(sess_file)
                
            msg = f"❌ **Claim Failed!**\nOther active devices were detected on session `{phone}`. Only the bot session is allowed during hold time."
            await bot.send_message(int(uid), msg)
            return False
            
        # Check if the account is spam/restricted
        me = await client.get_me()
        is_spam = getattr(me, "restricted", False)
        await client.disconnect()
        
        if is_spam:
            # Claim successful but balance is 0.0 as requested
            await db_update_balance(uid, 0.0)
            await asyncio.to_thread(lambda: db.child("history").child(uid).child(phone).update({"status": "Approved (Spam - $0)"}))
            
            msg = f"⚠️ **Claim Approved (Spam Account)!**\nYour account `{phone}` is spam/restricted. Succeeded but `$0.0` was added to your balance."
            await bot.send_message(int(uid), msg)
        else:
            # Succeeded and full balance credited
            await db_update_balance(uid, rate)
            await asyncio.to_thread(lambda: db.child("history").child(uid).child(phone).update({"status": "Approved"}))
            
            msg = f"✅ **Claim Successful!**\n`${rate}` has been successfully added to your balance for session `{phone}`!"
            await bot.send_message(int(uid), msg)
            
        return True
    except Exception as e:
        if client.is_connected(): await client.disconnect()
        return False

async def auto_verify_holding_sessions():
    while True:
        await asyncio.sleep(300) # Runs automatic scans every 5 minutes
        now = datetime.now(timezone.utc)
        try:
            histories = await asyncio.to_thread(lambda: db.child("history").get().val()) or {}
            for uid, user_hist in histories.items():
                for phone, record in user_hist.items():
                    if record.get("status") == "Holding":
                        claim_after_str = record.get("claim_after")
                        if claim_after_str:
                            claim_time = parse_iso(claim_after_str)
                            if now >= claim_time:
                                await verify_and_credit_session(uid, phone, record)
        except Exception as e:
            print(f"Error in automatic verification loop: {e}")

# ===============================
# 💰 MANUAL CLAIM BALANCE SYSTEM
# ===============================
async def claim_user_balance(event, uid):
    history = await db_get_history(uid)
    if not history:
        await event.respond("❌ You don't have any submitted accounts in history.")
        return
        
    holding_found = False
    now = datetime.now(timezone.utc)
    progress_msg = await event.respond("🔄 **Checking your pending balances...**")
    
    for phone, record in history.items():
        if record.get("status") == "Holding":
            holding_found = True
            claim_after_str = record.get("claim_after")
            if not claim_after_str: continue
            
            claim_time = parse_iso(claim_after_str)
            if now < claim_time:
                # Time is not up yet
                diff = claim_time - now
                hours, remainder = divmod(diff.seconds, 3600)
                minutes, _ = divmod(remainder, 60)
                days = diff.days
                
                time_str = ""
                if days > 0: time_str += f"{days}d "
                if hours > 0: time_str += f"{hours}h "
                time_str += f"{minutes}m"
                
                await event.respond(f"⏳ **Account `{phone}` is on hold.**\nRemaining hold time: `{time_str}`. You cannot claim yet.")
            else:
                # Time is up! Trigger active check and credit balance
                await verify_and_credit_session(uid, phone, record, progress_msg, manual=True)
                
    if not holding_found:
        await bot.delete_messages(event.chat_id, progress_msg.id)
        await event.respond("✅ **All of your submitted balances have already been processed!**")

# ===============================
# 👨‍✈️ ADMIN PANEL FUNCTION
# ===============================
async def send_admin_panel(event):
    msg = """
👮‍♂️ **ADMIN PANEL CONTROLLER**
━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Select administrative tasks below:
    """
    buttons = [
        [Button.inline("👥 Users", "adm_users"), Button.inline("📂 Sessions", "adm_sess")],
        [Button.inline("💹 Capacity", "adm_cap"), Button.inline("⚙️ Settings", "adm_set")],
        [Button.inline("🗑 Reset List / Logs", "adm_logs")], 
        [Button.inline("❌ Close Panel", "close")]
    ]
    await event.respond(msg, buttons=buttons)

# ===============================
# 🏠 USER INTERFACE
# ===============================

@bot.on(events.NewMessage(pattern='/start'))
async def start_handler(event):
    uid = str(event.sender_id)
    
    if uid in user_state: user_state.pop(uid)

    u_data = await db_get_user(uid)
    if not u_data:
        await asyncio.to_thread(lambda: db.child("users").child(uid).set({
            "name": event.sender.first_name,
            "username": event.sender.username or "None",
            "balance": 0.0,
            "banned": False,
            "joined": str(datetime.now())
        }))
        u_data = {"banned": False}
    
    if u_data.get("banned") is True:
        return await event.respond("❌ You are BANNED.")

    # Force Join Check (Strict)
    if not await is_joined(event.sender_id):
        ch = await db_get_config("force_channel") or ""
        ch_clean = ch.replace("@", "").strip()
        ch_escaped = ch.replace("_", "\\_")
        await event.respond(f"⚠️ To use this bot, you must join our channel.\nChannel: {ch_escaped}", 
                            buttons=[[Button.url("Join Channel", f"https://t.me/{ch_clean}")], 
                                     [Button.inline("✅ Joined", "check_join")]])
        return

    await main_menu(event)

async def main_menu(event):
    uid = str(event.chat_id)
    msg = f"👋 **Hello {event.chat.first_name}!**\nSelect an option below:"
    
    buttons = [
        [Button.text("📤 Send Account", resize=True)],
        [Button.text("👤 User Dashboard", resize=True), Button.text("💰 Claim Balance", resize=True)],
        [Button.text("💰 Withdraw", resize=True), Button.text("☎️ Support", resize=True)]
    ]
    
    if int(uid) == ADMIN_ID:
        buttons.append([Button.text("/admin", resize=True)])
        
    await bot.send_message(event.chat_id, msg, buttons=buttons)

# ===============================
# 📩 TEXT HANDLER (LOGIC OPTIMIZED)
# ===============================
@bot.on(events.NewMessage)
async def message_handler(event):
    if not event.is_private: return
    text = event.text
    uid = str(event.sender_id)
    
    # --- PRIORITY 1: ADMIN COMMAND ---
    if text == "/admin":
        if int(uid) == ADMIN_ID:
            if uid in user_state: user_state.pop(uid)
            await send_admin_panel(event)
        return

    # --- PRIORITY 0: STRICT FORCE JOIN CHECK ---
    if text != "/start" and not await is_joined(event.sender_id):
        ch = await db_get_config("force_channel") or ""
        ch_clean = ch.replace("@", "").strip()
        ch_escaped = ch.replace("_", "\\_")
        await event.respond(f"⚠️ **Access Denied!**\nYou must join {ch_escaped} to use this bot.", 
                            buttons=[[Button.url("Join Channel", f"https://t.me/{ch_clean}")], 
                                     [Button.inline("✅ Check Join", "check_join")]])
        return

    # --- PRIORITY 2: GLOBAL COMMANDS & MENUS ---
    if text == "/start": return 
    
    if text == "🔙 Back":
        if uid in user_state: user_state.pop(uid)
        await main_menu(event)
        return

    # Check for Menu Buttons
    if text == "/cap":
        if uid in user_state: user_state.pop(uid)
        caps = await db_get_capacity()
        if not caps: return await event.respond("❌ No rates available.")
        msg = "📉 **Available Countries:**\n\n"
        for cc, d in caps.items():
            if d.get('limit', 0) > 0:
                cc_escaped = cc.replace("_", "\\_")
                msg += f"🏳️ `{cc_escaped}` = ${d['rate']} (Limit: {d['limit']})\n"
        await event.respond(msg)
        return

    elif text == "📤 Send Account":
        if uid in user_state: user_state.pop(uid)
        msg = """
╭──────────────────────────────╮
│       📤 ACCOUNT SUBMISSION  
├──────────────────────────────┤
│ 🏳️ Type /cap to view rates.
│
│ 📱 Enter your phone number 
│    with country code.
│    Example: +628xxxxxxxx
╰──────────────────────────────╯
        """
        user_state[uid] = {"step": "input_num"}
        await event.respond(msg, buttons=[[Button.text("🔙 Back", resize=True)]])
        return

    elif text == "👤 User Dashboard":
        if uid in user_state: user_state.pop(uid)
        u = await db_get_user(uid) or {}
        hist = await db_get_history(uid)
        verified = sum(1 for k, v in hist.items() if v.get('status') == 'Approved')
        pending = sum(1 for k, v in hist.items() if v.get('status') == 'Pending' or v.get('status') == 'Holding')
        
        # Clickable User Profile & Username resolved beautifully
        username = u.get('username', 'None')
        username_clean = username.replace("@", "").strip()
        username_display = f"[@{username_clean}](https://t.me/{username_clean})" if username != "None" else "None"
        user_profile_link = f"[{u.get('name', 'User')}](tg://user?id={uid})"
        
        dashboard = f"""
╭──────────────────────────────╮
│       👤 USER DASHBOARD      
├──────────────────────────────┤
│ 🟡 Holding/Pending: {pending}
│ 🟢 Verified: {verified}
│ 💰 Balance: ${u.get('balance', 0.0)}
│
│ 🆔 User ID: `{uid}`
│ 👤 Profile Link: {user_profile_link}
│ 👥 Username: {username_display}
│ ⏱ Server Time: {get_simple_time()}
╰──────────────────────────────╯
        """
        await event.respond(dashboard)
        return

    elif text == "💰 Claim Balance":
        await claim_user_balance(event, uid)
        return

    elif text == "💰 Withdraw":
        if uid in user_state: user_state.pop(uid)
        min_w = await db_get_config("min_withdraw") or 1.0
        u = await db_get_user(uid) or {}
        bal = u.get('balance', 0.0)
        
        if bal < min_w:
            await event.respond(f"❌ Minimum withdraw is ${min_w}\nYour Balance: ${bal}")
        else:
            msg = f"💰 **Withdrawal Request**\n\nYour Balance: ${bal}\n\nPlease Enter your **Card Info / Number** to receive payment:"
            user_state[uid] = {"step": "w_card_info", "bal": bal}
            await event.respond(msg, buttons=[[Button.text("🔙 Back", resize=True)]])
        return

    elif text == "☎️ Support":
        if uid in user_state: user_state.pop(uid)
        sup = await db_get_config("support_user") or "@Developer_Nishat"
        sup_clean = sup.replace("@", "").strip()
        await event.respond(f"📞 Support Chat: https://t.me/{sup_clean}")
        return

    # --- PRIORITY 3: ADMIN INPUTS ---
    if uid in user_state and int(uid) == ADMIN_ID:
        adm_st = user_state[uid]
        if isinstance(adm_st, dict) and adm_st.get("step") in ["adm_set_2fa", "upload_sess_pass", "bulk_cc_2fa", "global_bulk_2fa"]:
            await admin_input_handler(event, uid, text)
            return
        elif adm_st in ["add_cap", "set_bk", "set_wd", "set_fc", "set_mw", "set_sp", "adm_add_fc"]:
            await admin_input_handler(event, uid, text)
            return

    # --- PRIORITY 4: USER INPUT PROCESSING ---
    if uid in user_state:
        await user_process_handler(event, uid, text)
        return


# ===============================
# 🔄 PROCESS LOGIC (PREMIUM TEXTS)
# ===============================
async def user_process_handler(event, uid, text):
    st = user_state[uid]

    if st['step'] == "input_num":
        phone = text.replace(" ", "").replace("-", "").strip()
        caps = await db_get_capacity()
        found_cc = None
        for cc in caps:
            if phone.startswith(cc):
                found_cc = cc
                break
        
        if not found_cc:
            return await event.respond(f"❌ Country code not supported or Limit Full.\nCheck /cap")
        
        if caps[found_cc]['limit'] <= 0:
            return await event.respond("❌ This country limit is full.")

        msg = await event.respond(f"🔄 **Connecting...**\nSending OTP to `{phone}`")
        
        # Resolve absolute temp file path
        sess_path = os.path.join(TEMP_SESSION_DIR, phone)
        client = TelegramClient(sess_path, API_ID, API_HASH)
        
        try:
            await client.connect()
            if not await client.is_user_authorized():
                s = await client.send_code_request(phone)
                user_state[uid].update({
                    "step": "input_code", "phone": phone, "hash": s.phone_code_hash, "cc": found_cc
                })
                temp_data[uid] = {
                    "client": client, 
                    "phone": phone, 
                    "cc": found_cc,
                    "last_active": datetime.now()
                }
                
                secure_msg = f"""
╭──────────────────────────────╮
│       🔐 SECURE CONNECTION   
├──────────────────────────────┤
│ 📱 Number: `{phone}`
│
│ 🔑 Please check your Telegram 
│    app and enter the OTP code.
╰──────────────────────────────╯
                """
                await bot.edit_message(event.chat_id, msg.id, secure_msg, buttons=[[Button.text("🔙 Back")]])
            else:
                await bot.edit_message(event.chat_id, msg.id, "⚠️ Account already exists!")
                await client.disconnect()
                if os.path.exists(sess_path + ".session"): os.remove(sess_path + ".session")

        except FloodWaitError as e:
            await bot.edit_message(event.chat_id, msg.id, f"⚠️ Too many requests! Please wait `{e.seconds}` seconds before trying again.")
            if client.is_connected(): await client.disconnect()
            if os.path.exists(sess_path + ".session"): os.remove(sess_path + ".session")
        except Exception as e:
            await bot.edit_message(event.chat_id, msg.id, f"❌ Failed: `{e}`")
            if client.is_connected(): await client.disconnect()
            if os.path.exists(sess_path + ".session"): os.remove(sess_path + ".session")
            log_bad_account(uid, phone, f"Login Init Error: {e}")

    elif st['step'] == "input_code":
        if uid not in temp_data: return await event.respond("❌ Session Time Out. Start again.")
        
        temp_data[uid]['last_active'] = datetime.now()
        
        client = temp_data[uid]['client']
        phone = temp_data[uid]['phone']
        sess_path = os.path.join(TEMP_SESSION_DIR, f"{phone}.session")
        
        try:
            await client.sign_in(phone, text, phone_code_hash=st['hash'])
            
            success_msg = f"""
╭──────────────────────────────╮
│       ✅ LOGIN SUCCESSFUL    
├──────────────────────────────┤
│ 📱 Connected: `{phone}`
│
│ ⚠️ IMPORTANT DEVICE CLEANUP:
│ 1. Go to Telegram Settings > Devices
│ 2. Terminate ALL other sessions!
│ 3. Return here and tap "Confirm"
╰──────────────────────────────╯
            """
            await event.respond(success_msg, buttons=[[Button.inline("✅ Confirm / Done", "conf_login")]])
            user_state.pop(uid)

        except SessionPasswordNeededError:
            await event.respond("⚠️ 2FA Password Detected! This account is protected. Please remove 2FA and try again.")
            await client.disconnect()
            if os.path.exists(sess_path): os.remove(sess_path)
            log_bad_account(uid, phone, "2FA Detected")
            temp_data.pop(uid, None)
            
        except PhoneCodeInvalidError:
            await event.respond("❌ Invalid OTP.")
            
        except FloodWaitError as e:
            await event.respond(f"⚠️ Telegram limitation reached. Please wait `{e.seconds}` seconds.")
            
        except Exception as e:
            await event.respond(f"❌ Error: `{e}`")
            if client.is_connected(): await client.disconnect()
            if os.path.exists(sess_path): os.remove(sess_path)
            log_bad_account(uid, phone, f"OTP Error: {e}")
            temp_data.pop(uid, None)

    elif st['step'] == "w_card_info":
        card_info = text 
        amount = st['bal']
        u = await db_get_user(uid) or {}
        
        # Clear transaction state first to prevent anti-lag memory leaks
        user_state.pop(uid, None)
        await db_update_balance(uid, 0, set_zero=True)
        
        card_info_escaped = card_info.replace("_", "\\_").replace("*", "\\*")
        name_escaped = str(u.get('name')).replace("_", "\\_").replace("*", "\\*")
        
        receipt = f"""
💸 **Withdrawal Request Sent!**

𝙲𝚊𝚛𝚍/𝙸𝚗𝚏𝚘: {card_info_escaped}
𝙽𝚊𝚖𝚎: {name_escaped}
𝙸𝚍: `{uid}`
Amount: ${amount}

📅 {get_simple_time()}
        """
        await event.respond(receipt, buttons=[[Button.text("🔙 Back")]])
        
        w_ch = await db_get_config("withdraw_channel")
        try:
            if w_ch: await bot.send_message(int(w_ch), receipt)
            await bot.send_message(ADMIN_ID, receipt)
        except: pass


# ===============================
# 📂 SESSION FILE UPLOADER & RE-ACTIVATOR
# ===============================
@bot.on(events.NewMessage)
async def file_uploader_handler(event):
    if not event.is_private or event.sender_id != ADMIN_ID: return
    
    st = user_state.get(str(ADMIN_ID))
    if st == "upload_sess_file":
        if not event.document or not event.document.attributes[0].file_name.endswith(".session"):
            return await event.respond("⚠️ Please send a valid `.session` file.")
            
        fname = event.document.attributes[0].file_name
        phone = fname[:-8]
        msg = await event.respond("🔄 **Downloading uploaded session...**")
        
        temp_path = os.path.join(TEMP_SESSION_DIR, fname)
        await event.download_media(temp_path)
        
        user_state[str(ADMIN_ID)] = {
            "step": "upload_sess_pass", 
            "phone": phone, 
            "temp_path": temp_path
        }
        await bot.edit_message(event.chat_id, msg.id, f"🔑 **Session File Received!**\nNow, enter the **2FA Password** for `{phone}`\n*(If there is no password, type `none`)*")


# ===============================
# 👮‍♂️ CALLBACK HANDLER (ADVANCED CONTROLS)
# ===============================
@bot.on(events.CallbackQuery)
async def callback_handler(event):
    uid = event.sender_id
    uid_str = str(uid)
    data = event.data.decode()
    
    # --- LOGIN CONFIRMATION ---
    if data == "conf_login":
        if uid_str not in temp_data:
            await event.answer("❌ Session expired!", alert=True)
            return
            
        dt = temp_data[uid_str]
        client = dt['client']
        phone = dt['phone']
        cc = dt['cc']
        temp_file = os.path.join(TEMP_SESSION_DIR, f"{phone}.session")
        final_file = os.path.join(SESSION_DIR, f"{phone}.session")
        
        try:
            try:
                auths = await client(functions.account.GetAuthorizationsRequest())
                if len(auths.authorizations) > 1:
                    await event.answer("❌ Other devices found! Logout them first.", alert=True)
                    return 
            except: pass 
            
            cap_data = await asyncio.to_thread(lambda: db.child("capacity").child(cc).get().val())
            if cap_data.get('pass'):
                try: await client.edit_2fa(new_password=cap_data['pass'])
                except: pass

            await client.disconnect()
            
            if os.path.exists(temp_file):
                shutil.move(temp_file, final_file)
            
            # Reduce Capacity limits
            new_limit = int(cap_data['limit']) - 1
            await asyncio.to_thread(lambda: db.child("capacity").child(cc).update({"limit": new_limit}))
            rate = cap_data['rate']
            hold_hours = int(cap_data.get('time', 0))
            
            # Setup Verification hold duration
            now = datetime.now(timezone.utc)
            claim_after = now + timedelta(hours=hold_hours)
            
            # Save history record under "Holding" status
            await asyncio.to_thread(lambda: db.child("history").child(uid_str).child(phone).set({
                "date": now.isoformat(), 
                "rate": rate, 
                "status": "Holding",
                "claim_after": claim_after.isoformat(),
                "cc": cc
            }))
            
            # Sent live submission log to Admin DM & Backup Channel
            admin_log = f"""
╭──────────────────────────────╮
│     🔔 NEW ACCOUNT SUBMITTED  
├──────────────────────────────┤
│ 📱 Phone: `{phone}`
│ 👤 User: [{event.sender.first_name}](tg://user?id={uid_str})
│ 💰 Price: ${rate}
│ ⏳ Hold Duration: {hold_hours} hours
│ ⏱ Date: {get_simple_time()}
╰──────────────────────────────╯
            """
            try:
                await bot.send_message(ADMIN_ID, admin_log)
            except: pass
            
            bk_ch = await db_get_config("backup_channel")
            if bk_ch:
                try: await bot.send_file(int(bk_ch), final_file, caption=admin_log)
                except: pass

            await event.edit(f"✅ **Account Verified!**\nBalance holds for checking. Claim balance manually or auto after `{hold_hours}` hours.")
            temp_data.pop(uid_str, None)
            
        except Exception as e:
            await event.answer(f"Error: {e}", alert=True)
            log_bad_account(uid_str, phone, f"Confirm Error: {e}")

    # --- ADMIN ACTIONS ---
    elif data == "check_join":
        if await is_joined(uid):
            await event.answer("✅ Verified!", alert=True)
            await event.delete()
            if uid_str in user_state: user_state.pop(uid_str)
            await main_menu(event)
        else: 
            await event.answer("❌ Not Joined!", alert=True)
        return

    # Check for Admin Actions (Only allowed for ADMIN_ID)
    if uid != ADMIN_ID: return

    if data == "close": 
        await event.answer()
        await event.delete()
        return

    elif data == "back_adm": 
        await event.answer()
        await send_admin_panel(event)
        return

    # --- ADMIN USER STATS ---
    elif data == "adm_users":
        await event.answer()
        try:
            users_data = await asyncio.to_thread(lambda: db.child("users").get().val()) or {}
            total_users = len(users_data)
            banned_users = sum(1 for k, u in users_data.items() if u.get("banned") is True)
            active_users = total_users - banned_users
            
            user_list = []
            for u_id, u in users_data.items():
                u_profile = f"[{u.get('name', 'User')}](tg://user?id={u_id})"
                u_status = "🔴 Banned" if u.get("banned") else "🟢 Active"
                user_list.append(f"➔ {u_profile} (ID: `{u_id}`) | {u_status}")
                
            msg = f"""
👥 **User Statistics**
━━━━━━━━━━━━━━━━━━━
Total Registered: `{total_users}`
Active Users: `{active_users}`
Banned Users: `{banned_users}`

📝 **User List:**
{chr(10).join(user_list[:30])}
            """
            await event.edit(msg, buttons=[[Button.inline("🔙 Back", "back_adm")]])
        except Exception as e:
            await event.edit(f"❌ Error fetching users: `{e}`", buttons=[[Button.inline("🔙 Back", "back_adm")]])

    # --- ADMIN RESET LIST ---
    elif data == "adm_logs":
        await event.answer()
        if not bad_account_logs:
            await event.answer("✅ Logs are clean!", alert=True)
            return
        
        log_text = "🗑 **Deleted / Bad Accounts Log:**\n\n"
        for l in bad_account_logs[-15:]:
            log_text += f"{l}\n"
        
        await event.edit(log_text, buttons=[
            [Button.inline("🧹 Clear All Logs", "clear_logs")],
            [Button.inline("🔙 Back", "back_adm")]
        ])
    
    elif data == "clear_logs":
        await event.answer()
        bad_account_logs.clear()
        await event.answer("Logs Cleared!", alert=True)
        await send_admin_panel(event)

    # --- SESSION MANAGER ---
    elif data == "adm_sess":
        await event.answer()
        caps = await db_get_capacity()
        files = [f for f in os.listdir(SESSION_DIR) if f.endswith(".session")]
        
        bts = []
        for cc in caps.keys():
            count = sum(1 for f in files if f.startswith(cc))
            if count > 0:
                cc_escaped = cc.replace("_", "\\_")
                bts.append(Button.inline(f"📂 {cc_escaped} ({count})", f"view_cc_{cc}"))
        
        bts = [bts[i:i+2] for i in range(0, len(bts), 2)]
        bts.append([
            Button.inline("➕ Activate Session File", "adm_upload_sess"),
        ])
        bts.append([
            Button.inline("🔐 Global Bulk 2FA", "global_bulk_set"),
            Button.inline("🔓 Global Disable 2FA", "global_bulk_dis")
        ])
        bts.append([
            Button.inline("🔍 Global Check (Alive/Block)", "check_active_blocked"),
        ])
        bts.append([Button.inline("🔙 Back", "back_adm")])
        await event.edit("📂 **Session Manager**", buttons=bts)

    # --- GLOBAL SESS FILE UPLOAD LAUNCHER ---
    elif data == "adm_upload_sess":
        await event.answer()
        user_state[uid_str] = "upload_sess_file"
        await event.respond("📁 **Please upload/send the `.session` file now:**")

    # --- GLOBAL BULK 2FA ACTIONS ---
    elif data == "global_bulk_set":
        await event.answer()
        user_state[uid_str] = {"step": "global_bulk_2fa", "disable": False}
        await event.respond("🔐 **Global Bulk 2FA Setup:**\nEnter the password to set for **ALL sessions** globally:")

    elif data == "global_bulk_dis":
        await event.answer()
        await bulk_change_2fa(event, disable=True)

    # --- GLOBAL ACTIVE/BLOCKED SESSIONS CHECKER ---
    elif data == "check_active_blocked":
        await event.answer("Checking... Please wait", alert=False)
        msg_progress = await event.respond("🔄 **Checking all global session statuses...**")
        
        files = [f for f in os.listdir(SESSION_DIR) if f.endswith(".session")]
        active = []
        blocked = []
        
        for fname in files:
            phone = fname[:-8]
            sess_path = os.path.join(SESSION_DIR, phone)
            client = TelegramClient(sess_path, API_ID, API_HASH)
            try:
                await client.connect()
                if await client.is_user_authorized():
                    active.append(phone)
                else:
                    blocked.append(phone)
                await client.disconnect()
            except Exception:
                blocked.append(phone)
                if client.is_connected():
                    await client.disconnect()
                    
        # Check histories to trace submission source
        blocked_details = []
        if blocked:
            users_data = await asyncio.to_thread(lambda: db.child("users").get().val()) or {}
            histories = await asyncio.to_thread(lambda: db.child("history").get().val()) or {}
            for phone in blocked:
                submitted_by = "Unknown"
                for uid_sub, history in histories.items():
                    if phone in history:
                        user_info = users_data.get(uid_sub, {})
                        u_link = f"[{user_info.get('name', 'User')}](tg://user?id={uid_sub})"
                        submitted_by = f"{u_link} (ID: `{uid_sub}`)"
                        break
                blocked_details.append(f"🔴 `{phone}` ➔ {submitted_by}")
                
        report = f"""
╭──────────────────────────────╮
│     🔍 GLOBAL STATUS REPORT   
├──────────────────────────────┤
│ 🟢 Active: `{len(active)}`
│ 🔴 Blocked: `{len(blocked)}`
╰──────────────────────────────╯
        """
        if blocked_details:
            report += "\n⚠️ **Details of Blocked Accounts:**\n" + "\n".join(blocked_details)
            
        await bot.delete_messages(event.chat_id, msg_progress.id)
        await event.respond(report)

    elif data.startswith("view_cc_"):
        await event.answer()
        cc = data.split("_")[2]
        cc_escaped = cc.replace("_", "\\_")
        
        files = [f for f in os.listdir(SESSION_DIR) if f.startswith(cc) and f.endswith(".session")]
        count = len(files)
        
        msg = f"""
╭──────────────────────────────╮
│ 📂 Country Category: `{cc_escaped}` 
├──────────────────────────────┤
│ 📦 Total Stored Sessions: `{count}`
╰──────────────────────────────╯
Choose an option below:
        """
        await event.edit(msg, buttons=[
            [Button.inline("🔍 Check Status (cc)", f"chk_status_cc_{cc}")],
            [Button.inline("#️⃣ View Stored Numbers", f"otp_list_{cc}")],
            [Button.inline("🔐 Bulk 2FA (cc)", f"bulk_cc2fa_{cc}"), Button.inline("🔓 Disable 2FA (cc)", f"bulk_ccdis_{cc}")],
            [Button.inline("📥 Download All ZIP (Purge)", f"dl_zip_purge_{cc}")],
            [Button.inline("🔙 Back", "adm_sess")]
        ])

    # --- COUNTRY WISE LIVE SESSIONS STATUS ---
    elif data.startswith("chk_status_cc_"):
        cc = data.split("_")[3]
        cc_escaped = cc.replace("_", "\\_")
        await event.answer(f"Checking {cc_escaped} status...", alert=False)
        msg_wait = await event.respond(f"🔄 **Checking live session status for category `{cc_escaped}`...**")
        
        files = [f for f in os.listdir(SESSION_DIR) if f.startswith(cc) and f.endswith(".session")]
        active = []
        blocked = []
        
        for fname in files:
            phone = fname[:-8]
            sess_path = os.path.join(SESSION_DIR, phone)
            client = TelegramClient(sess_path, API_ID, API_HASH)
            try:
                await client.connect()
                if await client.is_user_authorized():
                    active.append(phone)
                else:
                    blocked.append(phone)
                await client.disconnect()
            except Exception:
                blocked.append(phone)
                if client.is_connected():
                    await client.disconnect()
                    
        report = f"""
╭──────────────────────────────╮
│     🔍 STATUS REPORT ({cc_escaped})   
├──────────────────────────────┤
│ 🟢 Active Accounts: `{len(active)}`
│ 🔴 Blocked Accounts: `{len(blocked)}`
╰──────────────────────────────╯
        """
        await bot.delete_messages(event.chat_id, msg_wait.id)
        await event.respond(report)

    # --- COUNTRY WISE BULK 2FA CONTROLS ---
    elif data.startswith("bulk_cc2fa_"):
        await event.answer()
        cc = data.split("_")[2]
        user_state[uid_str] = {"step": "bulk_cc_2fa", "cc": cc, "disable": False}
        await event.respond(f"🔐 **Bulk 2FA for Category `{cc}`:**\nEnter the password to apply for all `{cc}` sessions:")

    elif data.startswith("bulk_ccdis_"):
        await event.answer()
        cc = data.split("_")[2]
        await bulk_change_2fa(event, filter_cc=cc, disable=True)

    elif data.startswith("dl_zip_purge_"):
        await event.answer("Preparing ZIP download...", alert=False)
        cc = data.split("_")[3]
        cc_escaped = cc.replace("_", "\\_")
        files = [f for f in os.listdir(SESSION_DIR) if f.startswith(cc)]
        if not files: 
            return await event.answer("No sessions available for this country.", alert=True)
        
        tmp_dir = os.path.join(BASE_DIR, f"temp_{cc}")
        os.makedirs(tmp_dir, exist_ok=True)
        for f in files: 
            shutil.copy(os.path.join(SESSION_DIR, f), os.path.join(tmp_dir, f))
        
        zip_path = os.path.join(BASE_DIR, f"sessions_{cc}")
        shutil.make_archive(zip_path, 'zip', tmp_dir)
        
        await bot.send_file(ADMIN_ID, f"{zip_path}.zip", caption=f"📦 Sessions ZIP for {cc_escaped}\n⚠️ *File downloaded. Removed from bot history!*")
        
        shutil.rmtree(tmp_dir)
        os.remove(f"{zip_path}.zip")
        
        for f in files:
            path_to_del = os.path.join(SESSION_DIR, f)
            if os.path.exists(path_to_del):
                os.remove(path_to_del)
                
        await event.respond(f"✅ **Zip downloaded successfully!** Sessions under `{cc_escaped}` have been purged from the bot's memory.")

    elif data.startswith("otp_list_"):
        await event.answer()
        cc = data.split("_")[2]
        cc_escaped = cc.replace("_", "\\_")
        files = [f for f in os.listdir(SESSION_DIR) if f.startswith(cc)]
        
        bts = [[Button.inline(f"📲 {f[:-8]}", f"manage_num_{f[:-8]}")] for f in files[:40]]
        bts.append([Button.inline("🔙 Back", "adm_sess")])
        await event.edit(f"👇 **Select Stored Number ({cc_escaped}):**\n*(Tap any number to view profile)*", buttons=bts)

    # --- ADVANCED INDIVIDUAL NUMBER CONTROLS ---
    elif data.startswith("manage_num_"):
        await event.answer()
        phone = data.split("_")[2]
        
        msg_profile = f"""
╭──────────────────────────────╮
│       📱 SESSION PROFILE     
├──────────────────────────────┤
│ 📞 Number: `{phone}`
│ *(Tap on the number above to copy)*
╰──────────────────────────────╯
Select actions for this session:
        """
        buttons = [
            [Button.inline("🔑 Retrieve Latest OTP", f"num_otp_{phone}")],
            [Button.inline("⚙️ Set/Change 2FA", f"num_set2fa_{phone}"), Button.inline("🔓 Disable 2FA", f"num_dis2fa_{phone}")],
            [Button.inline("📥 Download Session File", f"num_dl_{phone}")],
            [Button.inline("🔴 Delete File Permanently", f"num_del_{phone}")],
            [Button.inline("🔙 Back to Numbers", "adm_sess")]
        ]
        await event.edit(msg_profile, buttons=buttons)

    elif data.startswith("num_otp_"):
        await event.answer("Connecting to fetch latest SMS/OTP...", alert=False)
        phone = data.split("_")[2]
        sess_path = os.path.join(SESSION_DIR, phone)
        client = TelegramClient(sess_path, API_ID, API_HASH)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                return await event.respond(f"❌ Session `{phone}` is dead or unauthorized.")
            
            msgs = await client.get_messages(777000, limit=1)
            otp_txt = msgs[0].text if msgs else "No messages received in this session yet."
            await client.disconnect()
            
            otp_report = f"""
╭──────────────────────────────╮
│       📩 TELEGRAM OTP BOX    
├──────────────────────────────┤
│ 📱 Session: `{phone}`
│ 
│ 💬 Latest Service Message:
│ `{otp_txt}`
╰──────────────────────────────╯
            """
            await event.respond(otp_report)
        except Exception as e:
            if client.is_connected():
                await client.disconnect()
            await event.respond(f"❌ Failed to retrieve OTP from `{phone}`: `{e}`")

    elif data.startswith("num_set2fa_"):
        await event.answer()
        phone = data.split("_")[2]
        user_state[uid_str] = {"step": "adm_set_2fa", "phone": phone}
        await event.respond(f"📝 Enter the **New 2FA Password** you want to set for `{phone}`:")

    elif data.startswith("num_dis2fa_"):
        await event.answer("Removing 2FA...", alert=False)
        phone = data.split("_")[2]
        sess_path = os.path.join(SESSION_DIR, phone)
        client = TelegramClient(sess_path, API_ID, API_HASH)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                return await event.respond("❌ Session is unauthorized.")
            
            cap_data = await db_get_capacity()
            found_cc = None
            for cc in cap_data:
                if phone.startswith(cc):
                    found_cc = cc
                    break
            
            current_pass = cap_data[found_cc].get("pass") if found_cc else None
            await client.edit_2fa(current_password=current_pass, new_password=None)
            await client.disconnect()
            await event.respond(f"✅ **2FA Password successfully disabled** for `{phone}`!")
        except Exception as e:
            if client.is_connected():
                await client.disconnect()
            await event.respond(f"❌ Failed to disable 2FA for `{phone}`: `{e}`")

    elif data.startswith("num_dl_"):
        await event.answer("Downloading...", alert=False)
        phone = data.split("_")[2]
        sess_file = os.path.join(SESSION_DIR, f"{phone}.session")
        if os.path.exists(sess_file):
            await bot.send_file(ADMIN_ID, sess_file, caption=f"📥 Downloaded session for `{phone}`\n⚠️ *This session has been purged/deleted from the bot.*")
            os.remove(sess_file) 
            await event.respond(f"✅ Session `{phone}` sent to your DM and permanently deleted from the bot.")
        else:
            await event.respond("❌ File not found.")

    elif data.startswith("num_del_"):
        await event.answer()
        phone = data.split("_")[2]
        sess_file = os.path.join(SESSION_DIR, f"{phone}.session")
        if os.path.exists(sess_file):
            os.remove(sess_file)
            await event.respond(f"🗑 Session `{phone}` has been permanently deleted.")
        else:
            await event.respond("❌ File already removed.")

    # --- CAPACITY & SETTINGS ---
    elif data == "adm_cap":
        await event.answer()
        caps = await db_get_capacity()
        bts = []
        for k, v in caps.items():
            k_escaped = k.replace("_", "\\_")
            bts.append([Button.inline(f"🗑 {k_escaped} ({v['limit']})", f"del_{k}")])
        bts.append([Button.inline("➕ Add New", "add_cap"), Button.inline("🔙 Back", "back_adm")])
        await event.edit("💹 **Manage Capacity**", buttons=bts)

    elif data == "add_cap":
        await event.answer()
        user_state[uid_str] = "add_cap"
        await event.respond("📝 Format: `+Code Rate Limit Time Pass`")

    elif data.startswith("del_"):
        await event.answer()
        db.child("capacity").child(data.split("_")[1]).remove()
        await event.answer("Deleted!")
        await send_admin_panel(event)

    elif data == "adm_set":
        await event.answer()
        await event.edit("⚙️ **Settings Controller**", buttons=[
            [Button.inline("Backup CH", "set_bk"), Button.inline("Withdraw CH", "set_wd")],
            [Button.inline("➕ Add Force Channel", "adm_add_fc"), Button.inline("❌ Clear Force CH", "set_fc")],
            [Button.inline("Min Withdraw", "set_mw"), Button.inline("Support Handle", "set_sp")],
            [Button.inline("🔙 Back", "back_adm")]
        ])
    
    elif data in ["set_bk", "set_wd", "set_fc", "set_mw", "set_sp", "adm_add_fc"]:
        await event.answer()
        if data == "set_fc":
            await db_set_config("force_channel", "")
            await event.respond("✅ Force join channel cleared/disabled.")
        else:
            user_state[uid_str] = data
            await event.respond("📝 Enter Value:")


# ===============================
# 📝 ADMIN INPUT HANDLERS
# ===============================
async def admin_input_handler(event, uid, text):
    st = user_state[uid]
    
    # INDIVIDUAL 2FA PASSWORD SETTER AT RUNTIME
    if isinstance(st, dict) and st.get("step") == "adm_set_2fa":
        phone = st.get("phone")
        sess_path = os.path.join(SESSION_DIR, phone)
        client = TelegramClient(sess_path, API_ID, API_HASH)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                await event.respond("❌ Unauthorized session file.")
                user_state.pop(uid)
                return
            
            cap_data = await db_get_capacity()
            found_cc = None
            for cc in cap_data:
                if phone.startswith(cc):
                    found_cc = cc
                    break
            current_pass = cap_data[found_cc].get("pass") if found_cc else None
            
            await client.edit_2fa(current_password=current_pass, new_password=text)
            await client.disconnect()
            await event.respond(f"✅ **2FA Password set to `{text}`** for `{phone}` successfully!")
        except Exception as e:
            if client.is_connected():
                await client.disconnect()
            await event.respond(f"❌ Failed to set 2FA for `{phone}`: `{e}`")
        user_state.pop(uid)
        return

    # BULK COUNTRY 2FA PASSWORD SETTER AT RUNTIME
    elif isinstance(st, dict) and st.get("step") == "bulk_cc_2fa":
        cc = st.get("cc")
        user_state.pop(uid)
        await bulk_change_2fa(event, filter_cc=cc, new_pass=text)
        return

    # BULK GLOBAL 2FA PASSWORD SETTER AT RUNTIME
    elif isinstance(st, dict) and st.get("step") == "global_bulk_2fa":
        user_state.pop(uid)
        await bulk_change_2fa(event, new_pass=text)
        return

    # MANUAL SESSION ACTIVATION INTERRUPT
    elif isinstance(st, dict) and st.get("step") == "upload_sess_pass":
        phone = st.get("phone")
        temp_path = st.get("temp_path")
        user_state.pop(uid)
        
        final_pass = None if text.lower() == "none" else text
        final_path = os.path.join(SESSION_DIR, f"{phone}.session")
        
        if os.path.exists(temp_path):
            shutil.move(temp_path, final_path)
            
        msg_process = await event.respond(f"🔄 **Connecting and verifying session `{phone}`...**")
        client = TelegramClient(os.path.join(SESSION_DIR, phone), API_ID, API_HASH)
        try:
            await client.connect()
            if await client.is_user_authorized():
                if final_pass:
                    try:
                        await client.edit_2fa(new_password=final_pass)
                    except Exception:
                        pass 
                await client.disconnect()
                await bot.edit_message(event.chat_id, msg_process.id, f"✅ **Session `{phone}` successfully activated with password:** `{final_pass}`")
            else:
                await client.disconnect()
                if os.path.exists(final_path):
                    os.remove(final_path)
                await bot.edit_message(event.chat_id, msg_process.id, f"❌ **Activation failed!** The session file is dead or revoked.")
        except Exception as e:
            if client.is_connected():
                await client.disconnect()
            if os.path.exists(final_path):
                os.remove(final_path)
            await bot.edit_message(event.chat_id, msg_process.id, f"❌ **Error activating session:** `{e}`")
        return

    # CONFIG VALUES SETTERS
    if st == "add_cap":
        try:
            p = text.split()
            db.child("capacity").child(p[0]).set({"rate": float(p[1]), "limit": int(p[2]), "time": int(p[3]), "pass": p[4]})
            await event.respond("✅ Added")
        except: await event.respond("❌ Error")
    
    elif st == "set_bk": await db_set_config("backup_channel", int(text)); await event.respond("✅ Backup Channel Set")
    elif st == "set_wd": await db_set_config("withdraw_channel", int(text)); await event.respond("✅ Withdraw Channel Set")
    elif st == "adm_add_fc": await db_set_config("force_channel", text); await event.respond(f"✅ Force Join Channel set to `{text}`")
    elif st == "set_mw": await db_set_config("min_withdraw", float(text)); await event.respond("✅ Minimum Withdraw Limit Set")
    elif st == "set_sp": await db_set_config("support_user", text); await event.respond("✅ Support Username Set")
    
    user_state.pop(uid)

if __name__ == '__main__':
    keep_alive()
    bot.loop.create_task(cleanup_idle_sessions())
    # Create background loop for automatic verify and balance credit holding sessions
    bot.loop.create_task(auto_verify_holding_sessions())
    print("Bot Started...")
    bot.run_until_disconnected()
