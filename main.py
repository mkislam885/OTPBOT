import logging
import asyncio
import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import aiohttp
from telegram import (
    Update,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    CopyTextButton,
    BotCommand,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)

API_URL = (
    "https://universalp.cc/crapi/viewstats"
    "?token=HvnZTLYevvi01XqBQaaUvnczBH-u5uylXQ1DX-jsNX4&records=50"
)
BOT_TOKEN = "9291533457:AAEVjJQei7eABukjLbltdiAsBMbQvDdC3Oc"
STATE_FILE = "bot_state.json"

FORCE_GROUP_USERNAME = "@mkotppanel"
FORCE_CHANNEL_USERNAME = "@mkotp_panel"
FORCE_GROUP_URL = "https://t.me/mkotppanel"
FORCE_CHANNEL_URL = "https://t.me/mkotp_panel"
OTP_GROUP_ID = "@mkotppanel"
OTP_GROUP_URL = "https://t.me/mkotppanel"

ADMIN_USERNAME = "@btraaz1"
ADMIN_ID = 1103874973

USD_TO_BDT = 126.50
OTP_REWARD = 0.002              # প্রতি OTP রিসিভে কাজের আয় ($0.002)
REFERRAL_REWARD = 0.02          # রেফার করা ইউজার ৫০টি OTP পেলে বোনাস ($0.02)
REFERRAL_OTP_REQUIREMENT = 50   # সফল রেফার হওয়ার শর্ত
MIN_WORK_WITHDRAW = 1.00        # কাজের ব্যালেন্স মিনিমাম উইথড্র ($1.00)
MIN_REF_WITHDRAW = 0.50         # রেফার ব্যালেন্স মিনিমাম উইথড্র ($0.50)

FLAGS = {"Italy": "🇮🇹", "Germany": "🇩🇪", "UK": "🇬🇧"}

COUNTRY_NUMBERS = {
    "Italy": [
        "+393110213311",
        "+393110265237",
        "+393110179660",
        "+393110176342",
        "+393110176315",
        "+393110128667",
        "+393110215246",
        "+393110196918",
        "+393110182924",
        "+393110125248",
    ],
    "Germany": [],
    "UK": [],
}

BD_TIME = timezone(timedelta(hours=6))

assigned_numbers = {}
user_active_batches = {}
seen_messages = set()
used_numbers = set()

user_names = {}                 # {user_id: full_name}
user_otp_counts = {}            # আজকের OTP কাউন্ট {user_id: count}
user_lifetime_otp = {}          # লাইফটাইম OTP কাউন্ট {user_id: count}
country_otp_counts = {c: 0 for c in FLAGS}  # দেশভিত্তিক আজকের OTP কাউন্ট
country_lifetime_otp = {c: 0 for c in FLAGS}

work_balances = {}              # কাজের ব্যালেন্স {user_id: float_usd}
ref_balances = {}               # রেফার ব্যালেন্স {user_id: float_usd}
user_referrals = {}             # সফল রেফারেল (যারা ৫০ OTP পেয়েছে) {user_id: int}
user_ref_earnings = {}          # রেফার থেকে মোট আয় {user_id: float_usd}
referred_by = {}                # {user_id: referrer_id}
rewarded_referrals = set()      # যেসব ইউজারের রেফার বোনাস দেওয়া হয়েছে
known_users = set()
pending_withdrawals = {}        # {req_id: {...}}
awaiting_withdraw_type = {}     # {user_id: "work" | "ref"}
awaiting_binance_uid = set()

count_date = datetime.now(BD_TIME).date()
state_lock = asyncio.Lock()


def normalize_num(num: str) -> str:
    digits = "".join(ch for ch in str(num) if ch.isdigit())
    return f"+{digits}" if digits else ""


def detect_country(num: str) -> str:
    if num.startswith("+39"):
        return "Italy"
    if num.startswith("+49"):
        return "Germany"
    if num.startswith("+44"):
        return "UK"
    for uid, info in user_active_batches.items():
        if num in info.get("batch", []):
            return info.get("country", "Italy")
    return "Italy"


def load_state():
    global assigned_numbers, user_active_batches, seen_messages, used_numbers
    global user_names, user_otp_counts, user_lifetime_otp
    global country_otp_counts, country_lifetime_otp
    global work_balances, ref_balances, user_referrals, user_ref_earnings
    global referred_by, rewarded_referrals, known_users, pending_withdrawals
    global count_date

    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)

        assigned_numbers = {
            normalize_num(k): int(v)
            for k, v in raw.get("assigned_numbers", {}).items()
            if normalize_num(k)
        }
        user_active_batches = {
            int(k): {
                "country": v.get("country", "Italy"),
                "batch": [normalize_num(n) for n in v.get("batch", []) if normalize_num(n)],
            }
            for k, v in raw.get("user_active_batches", {}).items()
        }
        seen_messages = set(raw.get("seen_messages", []))
        used_numbers = {normalize_num(n) for n in raw.get("used_numbers", []) if normalize_num(n)}

        user_names = {int(k): str(v) for k, v in raw.get("user_names", {}).items()}
        user_otp_counts = {int(k): int(v) for k, v in raw.get("user_otp_counts", {}).items()}
        user_lifetime_otp = {int(k): int(v) for k, v in raw.get("user_lifetime_otp", {}).items()}

        for c in FLAGS:
            country_otp_counts[c] = int(raw.get("country_otp_counts", {}).get(c, 0))
            country_lifetime_otp[c] = int(raw.get("country_lifetime_otp", {}).get(c, 0))

        legacy_balances = {int(k): float(v) for k, v in raw.get("user_balances", {}).items()}
        work_balances = {int(k): float(v) for k, v in raw.get("work_balances", {}).items()}
        ref_balances = {int(k): float(v) for k, v in raw.get("ref_balances", {}).items()}
        if not work_balances and legacy_balances:
            work_balances = dict(legacy_balances)

        user_referrals = {int(k): int(v) for k, v in raw.get("user_referrals", {}).items()}
        user_ref_earnings = {int(k): float(v) for k, v in raw.get("user_ref_earnings", {}).items()}
        referred_by = {int(k): int(v) for k, v in raw.get("referred_by", {}).items()}
        rewarded_referrals = {int(u) for u in raw.get("rewarded_referrals", [])}
        known_users = {int(u) for u in raw.get("known_users", [])}
        pending_withdrawals = raw.get("pending_withdrawals", {})

        saved_date = raw.get("count_date")
        if saved_date:
            count_date = datetime.fromisoformat(saved_date).date()

        for pool in COUNTRY_NUMBERS.values():
            pool[:] = [n for n in pool if normalize_num(n) not in used_numbers]
        for n in list(assigned_numbers.keys()):
            if n in used_numbers:
                assigned_numbers.pop(n, None)
    except Exception as e:
        logging.error(f"State load failed: {e}")


def save_state():
    try:
        payload = {
            "assigned_numbers": assigned_numbers,
            "user_active_batches": {str(k): v for k, v in user_active_batches.items()},
            "seen_messages": list(seen_messages)[-2000:],
            "used_numbers": list(used_numbers),
            "user_names": {str(k): v for k, v in user_names.items()},
            "user_otp_counts": {str(k): v for k, v in user_otp_counts.items()},
            "user_lifetime_otp": {str(k): v for k, v in user_lifetime_otp.items()},
            "country_otp_counts": country_otp_counts,
            "country_lifetime_otp": country_lifetime_otp,
            "work_balances": {str(k): round(v, 4) for k, v in work_balances.items()},
            "ref_balances": {str(k): round(v, 4) for k, v in ref_balances.items()},
            "user_referrals": {str(k): v for k, v in user_referrals.items()},
            "user_ref_earnings": {str(k): round(v, 4) for k, v in user_ref_earnings.items()},
            "referred_by": {str(k): v for k, v in referred_by.items()},
            "rewarded_referrals": list(rewarded_referrals),
            "known_users": list(known_users),
            "pending_withdrawals": pending_withdrawals,
            "count_date": count_date.isoformat(),
        }
        tmp_file = f"{STATE_FILE}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_file, STATE_FILE)
    except Exception as e:
        logging.error(f"State save failed: {e}")


def reset_counts_if_new_day():
    global count_date
    today = datetime.now(BD_TIME).date()
    if today != count_date:
        user_otp_counts.clear()
        for c in FLAGS:
            country_otp_counts[c] = 0
        count_date = today
        save_state()


def top_users_text(limit: int = 10) -> str:
    reset_counts_if_new_day()
    if not user_otp_counts:
        return "No OTP received today yet."
    ranked = sorted(user_otp_counts.items(), key=lambda x: x[1], reverse=True)
    lines = ["🏅 Today Top Users:"]
    for i, (uid, total) in enumerate(ranked[:limit], start=1):
        name = user_names.get(uid) or f"User {str(uid)[-4:]}"
        lines.append(f"{i}. {html.escape(name)} — {total} OTP")
    return "\n".join(lines)


def mask_number(num: str) -> str:
    return f"{num[:4]}•••••{num[-3:]}" if len(num) >= 7 else num


def extract_otp_code(msg: str) -> str:
    match = re.search(r"\b\d{4,8}\b", msg)
    if match:
        return match.group(0)
    match_spaced = re.search(r"\d(?:[\s-]?\d){3,7}", msg)
    if match_spaced:
        return re.sub(r"\D", "", match_spaced.group(0))
    return ""


def masked_otp(msg: str) -> str:
    code = extract_otp_code(msg)
    if not code:
        return "••••••"
    return "•" * max(0, len(code) - 2) + code[-2:]


async def is_user_joined(bot, user_id: int) -> bool:
    for chat_ref in (FORCE_GROUP_USERNAME, FORCE_CHANNEL_USERNAME):
        try:
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=user_id)
            if member.status in ("left", "kicked"):
                return False
        except Exception as e:
            logging.warning(f"Membership check failed for {chat_ref}: {e}")
            return False
    return True


def join_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📣 Join Channel", url=FORCE_CHANNEL_URL)],
            [InlineKeyboardButton("🌐 Join Group", url=FORCE_GROUP_URL)],
            [InlineKeyboardButton("✔️ I Have Joined", callback_data="check_join")],
        ]
    )


def country_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"{flag} {name}", callback_data=f"country:{name}")]
            for name, flag in FLAGS.items()
        ]
    )


def assign_batch(country: str, user_id: int, count: int = 3):
    pool = [n for n in COUNTRY_NUMBERS.get(country, []) if n not in used_numbers]
    COUNTRY_NUMBERS[country] = pool

    old = user_active_batches.get(user_id, {}).get("batch", [])
    start_at = pool.index(old[-1]) + 1 if old and old[-1] in pool else 0
    ordered = pool[start_at:] + pool[:start_at]

    batch = [
        n for n in ordered
        if n not in used_numbers and assigned_numbers.get(n) in (None, user_id)
    ][:count]
    if not batch:
        return []

    for n in old:
        if assigned_numbers.get(n) == user_id:
            assigned_numbers.pop(n, None)

    for n in batch:
        assigned_numbers[n] = user_id

    user_active_batches[user_id] = {"country": country, "batch": batch}
    save_state()
    return batch


def build_batch_markup(country: str, batch: list[str]) -> InlineKeyboardMarkup:
    flag = FLAGS.get(country, "🌍")
    rows = [
        [InlineKeyboardButton(f"{flag} {num}", copy_text=CopyTextButton(num))]
        for num in batch
    ]
    rows.append([InlineKeyboardButton("🔁 Change Number", callback_data=f"change_num:{country}")])
    rows.append([InlineKeyboardButton("🌍 Change Country", callback_data="change_country")])
    rows.append([InlineKeyboardButton("📤 OTP GROUP", url=OTP_GROUP_URL)])
    return InlineKeyboardMarkup(rows)


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton("📲 GET NUMBER"), KeyboardButton("💳 Balance")],
        [KeyboardButton("📊 Live Traffic"), KeyboardButton("📥 Support")],
        [KeyboardButton("🏅 Today Top")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


async def build_balance_response(bot, user_id: int):
    reset_counts_if_new_day()
    w_bal = round(work_balances.get(user_id, 0.0), 4)
    r_bal = round(ref_balances.get(user_id, 0.0), 4)
    w_bdt = w_bal * USD_TO_BDT
    r_bdt = r_bal * USD_TO_BDT

    today_otp = user_otp_counts.get(user_id, 0)
    life_otp = user_lifetime_otp.get(user_id, 0)
    refs = user_referrals.get(user_id, 0)
    ref_earn = user_ref_earnings.get(user_id, 0.0)

    pending_refs = sum(
        1 for u, r in referred_by.items() if r == user_id and u not in rewarded_referrals
    )

    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{user_id}"
    share_text = quote(f"Earn USD by receiving OTPs! Join now:\n{ref_link}")
    share_url = f"https://t.me/share/url?url={quote(ref_link)}&text={share_text}"

    w_status = (
        "✅ Work ready to withdraw!"
        if w_bal >= MIN_WORK_WITHDRAW
        else f"⏳ Work need ${MIN_WORK_WITHDRAW - w_bal:.2f} more (Min ${MIN_WORK_WITHDRAW:.2f})"
    )
    r_status = (
        "✅ Ref ready to withdraw!"
        if r_bal >= MIN_REF_WITHDRAW
        else f"⏳ Ref need ${MIN_REF_WITHDRAW - r_bal:.2f} more (Min ${MIN_REF_WITHDRAW:.2f})"
    )

    text = (
        "╭─────────────────╮\n"
        "│  💼 <b>Account Status</b>  │\n"
        "╰─────────────────╯\n\n"
        f"🛠️ <b>Work Balance:</b> <code>${w_bal:.2f} USD</code> (≈ ৳{w_bdt:.2f})\n"
        f"{w_status}\n"
        f"🎁 <b>Ref Balance:</b> <code>${r_bal:.2f} USD</code> (≈ ৳{r_bdt:.2f})\n"
        f"{r_status}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>Today OTP:</b> {today_otp}\n"
        f"📈 <b>Lifetime OTP:</b> {life_otp}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🎯 <b>Earn ${REFERRAL_REWARD:.2f} per valid referral!</b>\n"
        f"<i>(Unlocks after referral receives {REFERRAL_OTP_REQUIREMENT} lifetime OTPs)</i>\n"
        f"👥 <b>Valid Referrals:</b> {refs} (Pending: {pending_refs})\n"
        f"💰 <b>Total Ref Earned:</b> <code>${ref_earn:.4f} USD</code>\n"
        f"🔗 <b>Your Referral Link:</b>\n<code>{ref_link}</code>"
    )

    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💸 Withdraw Work", callback_data="wd_type:work"),
                InlineKeyboardButton("🎁 Withdraw Ref", callback_data="wd_type:ref"),
            ],
            [InlineKeyboardButton("🎁 Share & Earn", url=share_url)],
        ]
    )
    return text, markup


def build_live_traffic_text() -> str:
    reset_counts_if_new_day()
    remaining = sum(len(v) for v in COUNTRY_NUMBERS.values())
    ranked = sorted(country_otp_counts.items(), key=lambda x: x[1], reverse=True)
    leader_country, leader_count = ranked[0] if ranked else ("Italy", 0)
    leader_flag = FLAGS.get(leader_country, "🌍")

    lines = [
        "📊 <b>Live Traffic Report</b>",
        f"🏆 <b>Top Receiving Now:</b> {leader_flag} {leader_country} ({leader_count} today)",
        "━━━━━━━━━━━━━━━━━━",
    ]
    for country, flag in FLAGS.items():
        today_c = country_otp_counts.get(country, 0)
        life_c = country_lifetime_otp.get(country, 0)
        rem_c = len(COUNTRY_NUMBERS.get(country, []))
        lines.append(f"{flag} <b>{country}:</b> Today {today_c} | Total {life_c} | Left {rem_c}")

    lines.extend(
        [
            "━━━━━━━━━━━━━━━━━━",
            f"Assigned: {len(assigned_numbers)} | Used: {len(used_numbers)} | Left: {remaining}",
        ]
    )
    return "\n".join(lines)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    user_id = user.id
    user_names[user_id] = user.full_name or f"User {str(user_id)[-4:]}"
    args = context.args or []

    if user_id not in known_users:
        known_users.add(user_id)
        if args and args[0].startswith("ref_"):
            try:
                ref_id = int(args[0].replace("ref_", "").strip())
                if ref_id != user_id and user_id not in referred_by:
                    referred_by[user_id] = ref_id
            except Exception as e:
                logging.warning(f"Referral parse failed: {e}")
    save_state()

    if update.message:
        joined = await is_user_joined(context.bot, user_id)
        await update.message.reply_text(
            "Choose an option:"
            if joined
            else "Please join our channel and group first, then press I Have Joined.",
            reply_markup=main_menu_keyboard() if joined else join_keyboard(),
        )


async def handle_livetraffic_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(build_live_traffic_text(), parse_mode="HTML")


async def handle_balance_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    bal_text, bal_markup = await build_balance_response(context.bot, user_id)
    await update.message.reply_text(bal_text, reply_markup=bal_markup, parse_mode="HTML")


async def handle_top_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(top_users_text(), parse_mode="HTML")


async def handle_support_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = f"https://t.me/{ADMIN_USERNAME.lstrip('@')}"
    await update.message.reply_text(
        f"Admin {ADMIN_USERNAME}",
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("📥 Contact Admin", url=url)]]
        ),
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    user_id = user.id
    user_names[user_id] = user.full_name or f"User {str(user_id)[-4:]}"
    text = (update.message.text or "").strip()

    if user_id in awaiting_binance_uid:
        awaiting_binance_uid.discard(user_id)
        wd_type = awaiting_withdraw_type.pop(user_id, "work")

        if text.lower() in ("cancel", "/cancel"):
            await update.message.reply_text("Withdrawal cancelled.", reply_markup=main_menu_keyboard())
            return
        if not re.fullmatch(r"\d{5,15}", text):
            awaiting_binance_uid.add(user_id)
            awaiting_withdraw_type[user_id] = wd_type
            await update.message.reply_text(
                "Invalid Binance UID. Please send digits only (e.g., 123456789) or type /cancel:"
            )
            return

        if wd_type == "ref":
            bal = round(ref_balances.get(user_id, 0.0), 4)
            min_req = MIN_REF_WITHDRAW
            label = "Referral"
        else:
            bal = round(work_balances.get(user_id, 0.0), 4)
            min_req = MIN_WORK_WITHDRAW
            label = "Work"

        if bal < min_req:
            await update.message.reply_text(
                f"❌ {label} withdrawal blocked! Minimum required is <b>${min_req:.2f} USD</b>.\n"
                f"Current {label} balance: <b>${bal:.2f} USD</b>",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
            return

        amount = bal
        if wd_type == "ref":
            ref_balances[user_id] = 0.0
        else:
            work_balances[user_id] = 0.0

        req_id = f"WD{int(datetime.now(BD_TIME).timestamp())}_{user_id % 1000}"
        pending_withdrawals[req_id] = {
            "user_id": user_id,
            "type": wd_type,
            "amount": amount,
            "binance_uid": text,
            "status": "pending",
        }
        save_state()

        await update.message.reply_text(
            f"✅ <b>{label} Withdrawal Request Submitted!</b>\n"
            f"ID: <code>{req_id}</code>\n"
            f"Amount: <b>${amount:.2f} USD</b>\n"
            f"Binance UID: <code>{text}</code>\n"
            f"Status: ⏳ Pending Admin Approval ({ADMIN_USERNAME})",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )

        uname = f"@{user.username}" if user.username else "N/A"
        life_otp = user_lifetime_otp.get(user_id, 0)
        valid_refs = user_referrals.get(user_id, 0)
        admin_markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Mark Paid", callback_data=f"wd_paid:{req_id}"),
                    InlineKeyboardButton("❌ Reject & Refund", callback_data=f"wd_rej:{req_id}"),
                ]
            ]
        )
        try:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"🚨 <b>New {label} Withdraw Request!</b>\n"
                    f"Request ID: <code>{req_id}</code>\n"
                    f"User: {html.escape(user.full_name)} ({uname})\n"
                    f"User ID: <code>{user_id}</code>\n"
                    f"Lifetime OTP: <b>{life_otp}</b> | Valid Refs: <b>{valid_refs}</b>\n"
                    f"Amount: <b>${amount:.2f} USD</b>\n"
                    f"Binance UID: <code>{text}</code>"
                ),
                parse_mode="HTML",
                reply_markup=admin_markup,
            )
        except Exception as e:
            logging.error(f"Admin notify failed for ADMIN_ID={ADMIN_ID}: {e}")
        return

    if text == "📥 Support":
        await handle_support_command(update, context)
        return

    if not await is_user_joined(context.bot, user_id):
        await update.message.reply_text(
            "Please join the group and channel first.", reply_markup=join_keyboard()
        )
        return

    if text == "🏅 Today Top":
        await update.message.reply_text(top_users_text(), parse_mode="HTML")
    elif text == "📲 GET NUMBER":
        await update.message.reply_text("Select a country:", reply_markup=country_keyboard())
    elif text == "💳 Balance":
        bal_text, bal_markup = await build_balance_response(context.bot, user_id)
        await update.message.reply_text(bal_text, reply_markup=bal_markup, parse_mode="HTML")
    elif text == "📊 Live Traffic":
        await update.message.reply_text(build_live_traffic_text(), parse_mode="HTML")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    user_names[user_id] = query.from_user.full_name or f"User {str(user_id)[-4:]}"
    data = query.data or ""

    if data.startswith(("wd_paid:", "wd_rej:")):
        if user_id != ADMIN_ID:
            await query.answer("Admin only!", show_alert=True)
            return
        action, req_id = data.split(":", 1)
        req = pending_withdrawals.get(req_id)
        if not req or req.get("status") != "pending":
            await query.answer("Already processed.", show_alert=True)
            return

        target_uid = req["user_id"]
        amt = req["amount"]
        wd_type = req.get("type", "work")

        if action == "wd_paid":
            req["status"] = "paid"
            save_state()
            await query.answer("Marked as Paid!")
            await query.edit_message_text(
                query.message.text + "\n\n✅ <b>STATUS: PAID</b>", parse_mode="HTML"
            )
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        f"✅ <b>Withdrawal Completed!</b>\n"
                        f"Type: <b>{wd_type.upper()}</b>\n"
                        f"Amount: <b>${amt:.2f} USD</b>\n"
                        f"Binance UID: <code>{req['binance_uid']}</code>"
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        else:
            req["status"] = "rejected"
            if wd_type == "ref":
                ref_balances[target_uid] = ref_balances.get(target_uid, 0.0) + amt
            else:
                work_balances[target_uid] = work_balances.get(target_uid, 0.0) + amt
            save_state()
            await query.answer("Rejected & Refunded!")
            await query.edit_message_text(
                query.message.text + "\n\n❌ <b>STATUS: REJECTED & REFUNDED</b>", parse_mode="HTML"
            )
            try:
                await context.bot.send_message(
                    chat_id=target_uid,
                    text=(
                        f"❌ <b>Withdrawal Rejected & Refunded!</b>\n"
                        f"Amount: <b>${amt:.2f} USD</b> has been returned to your {wd_type} balance."
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return

    if data == "check_join":
        if await is_user_joined(context.bot, user_id):
            await query.answer("Verified!")
            await query.message.edit_text("Verified! Use the menu below.")
            await context.bot.send_message(
                chat_id=user_id, text="Choose an option:", reply_markup=main_menu_keyboard()
            )
        else:
            await query.answer("Join both channel and group first!", show_alert=True)
        return

    if data.startswith("wd_type:"):
        wd_type = data.split(":", 1)[1]
        if wd_type == "ref":
            bal = round(ref_balances.get(user_id, 0.0), 4)
            min_req = MIN_REF_WITHDRAW
            label = "Referral"
        else:
            wd_type = "work"
            bal = round(work_balances.get(user_id, 0.0), 4)
            min_req = MIN_WORK_WITHDRAW
            label = "Work"

        if bal < min_req:
            await query.answer(
                f"Minimum {label} withdraw is ${min_req:.2f} USD!", show_alert=True
            )
            return

        awaiting_withdraw_type[user_id] = wd_type
        awaiting_binance_uid.add(user_id)
        await query.answer()
        await context.bot.send_message(
            chat_id=user_id,
            text=f"Please send your <b>Binance UID</b> for <b>{label}</b> withdrawal (digits only) or /cancel:",
            parse_mode="HTML",
        )
        return

    if data == "change_country":
        await query.answer()
        await query.message.edit_text("Select a country:", reply_markup=country_keyboard())
        return

    if data.startswith(("country:", "change_num:")):
        _, country = data.split(":", 1)
        batch = assign_batch(country, user_id, count=3)
        if not batch:
            await query.answer("No numbers available right now.", show_alert=True)
            return
        await query.answer()
        flag = FLAGS.get(country, "🌍")
        await query.message.edit_text(
            f"{flag} <b>{country}</b> numbers (tap to copy):",
            reply_markup=build_batch_markup(country, batch),
            parse_mode="HTML",
        )


async def poll_sms_api(app):
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.get(API_URL, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        records = data if isinstance(data, list) else data.get("data", [])
                        async with state_lock:
                            reset_counts_if_new_day()
                            changed = False
                            for item in records:
                                if not isinstance(item, dict):
                                    continue
                                num = normalize_num(item.get("number") or item.get("num") or "")
                                msg = str(item.get("message") or item.get("sms") or item.get("text") or "").strip()
                                sender = str(item.get("sender") or item.get("cli") or "Unknown").strip()
                                if not num or not msg:
                                    continue
                                sig = f"{num}|{sender}|{msg}"
                                if sig in seen_messages:
                                    continue
                                seen_messages.add(sig)
                                changed = True

                                country = detect_country(num)
                                country_otp_counts[country] = country_otp_counts.get(country, 0) + 1
                                country_lifetime_otp[country] = country_lifetime_otp.get(country, 0) + 1

                                owner_id = assigned_numbers.get(num)
                                if owner_id:
                                    user_otp_counts[owner_id] = user_otp_counts.get(owner_id, 0) + 1
                                    new_life_otp = user_lifetime_otp.get(owner_id, 0) + 1
                                    user_lifetime_otp[owner_id] = new_life_otp
                                    work_balances[owner_id] = work_balances.get(owner_id, 0.0) + OTP_REWARD

                                    ref_id = referred_by.get(owner_id)
                                    if (
                                        ref_id
                                        and owner_id not in rewarded_referrals
                                        and new_life_otp >= REFERRAL_OTP_REQUIREMENT
                                    ):
                                        rewarded_referrals.add(owner_id)
                                        user_referrals[ref_id] = user_referrals.get(ref_id, 0) + 1
                                        user_ref_earnings[ref_id] = user_ref_earnings.get(ref_id, 0.0) + REFERRAL_REWARD
                                        ref_balances[ref_id] = ref_balances.get(ref_id, 0.0) + REFERRAL_REWARD

                                    used_numbers.add(num)
                                    assigned_numbers.pop(num, None)

                                    code = extract_otp_code(msg)
                                    otp_line = f"<code>{html.escape(code)}</code>" if code else masked_otp(msg)
                                    flag = FLAGS.get(country, "🌍")
                                    text = (
                                        f"📩 <b>New OTP Received!</b> ({flag} {country})\n"
                                        f"📱 <b>Number:</b> <code>{mask_number(num)}</code>\n"
                                        f"👤 <b>Sender:</b> {html.escape(sender)}\n"
                                        f"🔑 <b>OTP:</b> {otp_line}\n"
                                        f"💬 <b>Message:</b> {html.escape(msg[:120])}"
                                    )
                                    try:
                                        await app.bot.send_message(
                                            chat_id=owner_id, text=text, parse_mode="HTML"
                                        )
                                    except Exception:
                                        pass
                                    try:
                                        await app.bot.send_message(
                                            chat_id=OTP_GROUP_ID, text=text, parse_mode="HTML"
                                        )
                                    except Exception:
                                        pass
                            if changed:
                                save_state()
            except Exception as e:
                logging.warning(f"API poll error: {e}")
            await asyncio.sleep(5)


async def post_init(app):
    commands = [
        BotCommand("start", "Start Bot"),
        BotCommand("livetraffic", "Check Live Traffic"),
        BotCommand("balance", "Check Balance"),
        BotCommand("top", "Daily Leaderboard"),
        BotCommand("support", "Contact Admin"),
    ]
    await app.bot.set_my_commands(commands)
    app.create_task(poll_sms_api(app))


def main():
    load_state()
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("livetraffic", handle_livetraffic_command))
    app.add_handler(CommandHandler("balance", handle_balance_command))
    app.add_handler(CommandHandler("top", handle_top_command))
    app.add_handler(CommandHandler("support", handle_support_command))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.run_polling()


if __name__ == "__main__":
    main()
