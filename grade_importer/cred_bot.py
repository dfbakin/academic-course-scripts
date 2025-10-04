# cred_bot.py
import os
import csv
import io
import asyncio
import logging
from datetime import datetime
from typing import Optional

import aiosqlite
from telegram import Update, InputFile
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ---- Configuration (via env) ----
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("Set BOT_TOKEN environment variable")

ADMIN_IDS = set()
_raw_admins = os.getenv("ADMIN_IDS", "")
for p in [s.strip() for s in _raw_admins.split(",") if s.strip()]:
    try:
        ADMIN_IDS.add(int(p))
    except ValueError:
        continue


DB_PATH = os.getenv("DB_PATH", "credentials.db")
CSV_TMP_DIR = os.getenv("CSV_TMP_DIR", "/tmp")

# ---- Logging ----
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---- SQL (schema) ----
CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS credentials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    login TEXT UNIQUE,
    password TEXT,
    access_code TEXT,         -- optional: teacher can include a per-student secret
    telegram_id INTEGER,      -- optional: teacher can include real Telegram user id
    claimed_by INTEGER,       -- Telegram user id who claimed
    claimed_username TEXT,    -- Telegram username/display name who claimed
    claimed_at TEXT,
    revealed INTEGER DEFAULT 0,
    uploaded_at TEXT
);
"""

# ---- Helpers ----

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def csv_has_header(sample_bytes: bytes) -> bool:
    # crude check: if first line contains non-numeric and commas -> header likely present
    try:
        s = sample_bytes.decode("utf-8", errors="ignore")
    except Exception:
        return False
    first = s.splitlines()[0] if s.splitlines() else ""
    return any(h in first.lower() for h in ("name", "login", "password"))

# Normalize name for matching (we will use SQL lower() but keep this helper)
def norm_name(s: str) -> str:
    return s.strip()

# ---- Bot handlers ----

async def on_startup(app):
    """Called by ApplicationBuilder.post_init - open DB connection and ensure schema exists."""
    logger.info("Starting bot, opening DB %s", DB_PATH)
    conn = await aiosqlite.connect(DB_PATH, timeout=30)
    # PRAGMA for foreign keys / journaling if desired could be added here
    await conn.execute(CREATE_TABLE_SQL)
    await conn.commit()
    app.bot_data['db'] = conn
    app.bot_data['db_lock'] = asyncio.Lock()
    logger.info("DB ready")

async def on_shutdown(app):
    """Close DB connection cleanly."""
    logger.info("Shutting down bot, closing DB")
    conn: Optional[aiosqlite.Connection] = app.bot_data.get('db')
    if conn:
        await conn.close()
        logger.info("DB closed")

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "Hi — this bot distributes credentials.\n\n"
        "Students: DM me and run\n"
        "  /claim <Full Name>        - to claim your credential\n"
        "or\n"
        "  /claim_login <login>      - to claim by login if you already know it\n\n"
        "Admins: upload a CSV (name,login,password[,access_code,telegram_id]) to this bot.\n"
        "Use /status and /export_claims to monitor/export.\n"
    )
    await update.message.reply_text(text)

# Admin: accept CSV file (Document). Only admins may upload.
async def handle_csv_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Only admins can upload CSVs.")
        return

    document = update.message.document
    if not document:
        await update.message.reply_text("No document found.")
        return

    fname = document.file_name or "upload.csv"
    if not fname.lower().endswith(".csv"):
        # still allow but warn
        await update.message.reply_text("Please upload a CSV file (file name ending with .csv recommended). Proceeding to try parsing...")

    await update.message.reply_text("CSV received — downloading... (this may take a second)")

    # download file to memory (if small) or to temp file
    file_obj = await document.get_file()
    tmp_buffer = io.BytesIO()
    await file_obj.download_to_memory(out=tmp_buffer)
    tmp_buffer.seek(0)

    sample = tmp_buffer.read(1024)
    tmp_buffer.seek(0)
    has_header = csv_has_header(sample)

    # Accept both headered CSV and positional CSV: try DictReader if header present, else fallback
    reader = None
    text_stream = io.TextIOWrapper(tmp_buffer, encoding='utf-8', newline='')
    if has_header:
        reader = csv.DictReader(text_stream)
    else:
        # fallback: assume name,login,password[,access_code,telegram_id]
        reader = csv.reader(text_stream)
    added = 0
    updated = 0
    skipped = 0
    conn: aiosqlite.Connection = context.application.bot_data['db']
    async with context.application.bot_data['db_lock']:
        # no long locks here — but we lock to serialize upload transactions
        async with conn.execute("BEGIN IMMEDIATE"):
            for row in reader:
                try:
                    if isinstance(row, dict):
                        name = row.get('name') or row.get('student') or row.get('full_name') or ""
                        login = row.get('login') or row.get('username') or row.get('user') or ""
                        password = row.get('password') or row.get('pass') or ""
                        access_code = row.get('access_code') or row.get('code') or None
                        tel_id = row.get('telegram_id') or None
                        if tel_id:
                            try:
                                tel_id = int(tel_id)
                            except Exception:
                                tel_id = None
                    else:
                        # positional
                        cols = [c.strip() for c in row]
                        if len(cols) < 3:
                            continue
                        name, login, password = cols[0], cols[1], cols[2]
                        access_code = cols[3] if len(cols) >= 4 and cols[3] else None
                        tel_id = None
                        if len(cols) >= 5 and cols[4]:
                            try:
                                tel_id = int(cols[4])
                            except Exception:
                                tel_id = None

                    name = name.strip()
                    login = login.strip()
                    password = password.strip()
                    if not login:
                        continue

                    # check existing
                    cur = await conn.execute("SELECT id, claimed_by FROM credentials WHERE login = ?", (login,))
                    existing = await cur.fetchone()
                    if existing is None:
                        await conn.execute(
                            "INSERT INTO credentials (name, login, password, access_code, telegram_id, uploaded_at) VALUES (?, ?, ?, ?, ?, datetime('now'))",
                            (name, login, password, access_code, tel_id),
                        )
                        added += 1
                    else:
                        cid, claimed = existing
                        if claimed:
                            skipped += 1  # don't overwrite claimed credentials
                        else:
                            await conn.execute(
                                "UPDATE credentials SET name=?, password=?, access_code=?, telegram_id=?, uploaded_at=datetime('now') WHERE id=?",
                                (name, password, access_code, tel_id, cid),
                            )
                            updated += 1
                except Exception as e:
                    logger.exception("Error processing row: %s", e)
                    continue
            await conn.commit()

    await update.message.reply_text(f"CSV import completed. Added: {added}, Updated: {updated}, Skipped (claimed): {skipped}")

# Student command: claim by name
async def claim_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("For security, please DM me privately to claim your credential.")
        return

    user = update.effective_user
    args = context.args
    if not args:
        await update.message.reply_text("Usage: /claim <Your Full Name> (exact as in the CSV).")
        return
    name = " ".join(args).strip()
    await _attempt_claim(update, context, by="name", key=name)

# Student: claim by login (if the student knows login but hasn't got it yet)
# async def claim_by_login_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
#     if update.effective_chat.type != "private":
#         await update.message.reply_text("For security, please DM me privately to claim your credential.")
#         return
#     args = context.args
#     if not args:
#         await update.message.reply_text("Usage: /claim_login <login>")
#         return
#     login = args[0].strip()
#     await _attempt_claim(update, context, by="login", key=login)

async def _attempt_claim(update: Update, context: ContextTypes.DEFAULT_TYPE, by: str, key: str):
    """
    Attempt an atomic claim.
      - by == "name" : match by lower(name) == lower(key)
      - by == "login": match by login == key
    Atomicity: use BEGIN IMMEDIATE + UPDATE ... WHERE ... AND claimed_by IS NULL; then check changes()
    """
    user = update.effective_user
    conn: aiosqlite.Connection = context.application.bot_data['db']
    lock: asyncio.Lock = context.application.bot_data['db_lock']

    async with lock:
        # Try to update atomically
        if by == "name":
            # case-insensitive name match
            sql_update = """
                UPDATE credentials
                SET claimed_by = ?, claimed_username = ?, claimed_at = datetime('now'), revealed = 1
                WHERE lower(name) = lower(?) AND claimed_by IS NULL
                LIMIT 1
            """
            params = (user.id, f"{user.full_name or user.username or user.id}", key)
        else:  # by == "login"
            sql_update = """
                UPDATE credentials
                SET claimed_by = ?, claimed_username = ?, claimed_at = datetime('now'), revealed = 1
                WHERE login = ? AND claimed_by IS NULL
                LIMIT 1
            """
            params = (user.id, f"{user.full_name or user.username or user.id}", key)

        try:
            await conn.execute("BEGIN IMMEDIATE")
            # Note: sqlite's UPDATE ... LIMIT is not standard in older versions; if your sqlite doesn't support LIMIT on UPDATE,
            # you can match by ROWID trick. Many modern SQLite support RETURNING which is nicer, but we use this approach for compatibility.
            # We'll attempt the UPDATE; if the executing SQLite doesn't accept LIMIT on UPDATE, it will raise — fallback handled below.
            try:
                cur = await conn.execute(sql_update, params)
            except aiosqlite.OperationalError:
                # fallback: do UPDATE without LIMIT (assumes unique login or unique name)
                if by == "name":
                    cur = await conn.execute(
                        """
                        UPDATE credentials
                        SET claimed_by = ?, claimed_username = ?, claimed_at = datetime('now'), revealed = 1
                        WHERE lower(name) = lower(?) AND claimed_by IS NULL
                        """,
                        (user.id, f"{user.full_name or user.username or user.id}", key),
                    )
                else:
                    cur = await conn.execute(
                        """
                        UPDATE credentials
                        SET claimed_by = ?, claimed_username = ?, claimed_at = datetime('now'), revealed = 1
                        WHERE login = ? AND claimed_by IS NULL
                        """,
                        (user.id, f"{user.full_name or user.username or user.id}", key),
                    )

            await conn.commit()
            # check how many rows changed by the last statement
            rc_cur = await conn.execute("SELECT changes()")
            rc_row = await rc_cur.fetchone()
            changed = rc_row[0] if rc_row else 0

            if changed == 0:
                # nothing updated -> either doesn't exist or already claimed
                # Check if credential exists
                if by == "name":
                    check = await conn.execute("SELECT claimed_by, login FROM credentials WHERE lower(name)=lower(?)", (key,))
                else:
                    check = await conn.execute("SELECT claimed_by, login FROM credentials WHERE login=?", (key,))
                chk = await check.fetchone()
                if chk is None:
                    await update.message.reply_text("No credential found for that identifier.")
                    return
                else:
                    claimed_by = chk[0]
                    login_shown = chk[1] if len(chk) > 1 else None
                    if claimed_by:
                        await update.message.reply_text("That credential has already been claimed.")
                    else:
                        await update.message.reply_text("Couldn't claim (unknown reason). Please contact admin.")
                    return
            else:
                # success -> fetch the credential that was just claimed by this user
                rowq = await conn.execute(
                    "SELECT login, password FROM credentials WHERE claimed_by = ? ORDER BY claimed_at DESC LIMIT 1", (user.id,)
                )
                row = await rowq.fetchone()
                if not row:
                    await update.message.reply_text("Claim recorded, but couldn't find the credential to send. Contact admin.")
                    return
                login, password = row[0], row[1]
                # send credential privately
                await update.message.reply_text("✅ Credential successfully claimed — sending you the login/password privately.")
                # send details as private message (we're already in private chat)
                message_text = (
                    "Here are your credentials (keep them safe):\n\n"
                    f"Login: `{login}`\n"
                    f"Password: `{password}`\n\n"
                    "If you have trouble, contact your teacher."
                )
                await update.message.reply_markdown(message_text)
                return
        except Exception as e:
            logger.exception("DB claim error: %s", e)
            await update.message.reply_text("An internal error occurred while trying to claim. Try again or contact admin.")
            # ensure transaction is rolled back if something bad
            try:
                await conn.rollback()
            except Exception:
                pass

# Admin: status
async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Only admins can use this command.")
        return
    conn: aiosqlite.Connection = context.application.bot_data['db']
    async with conn.execute("SELECT COUNT(*) FROM credentials") as c:
        total = (await c.fetchone())[0]
    async with conn.execute("SELECT COUNT(*) FROM credentials WHERE claimed_by IS NOT NULL") as c:
        claimed = (await c.fetchone())[0]
    unclaimed = total - claimed
    await update.message.reply_text(f"Total credentials: {total}\nClaimed: {claimed}\nUnclaimed: {unclaimed}")

# Admin: export claims CSV
async def export_claims_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Only admins can use this command.")
        return
    conn: aiosqlite.Connection = context.application.bot_data['db']
    cur = await conn.execute("SELECT name, login, password, access_code, telegram_id, claimed_by, claimed_username, claimed_at FROM credentials ORDER BY name")
    rows = await cur.fetchall()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["name", "login", "password", "access_code", "telegram_id", "claimed_by", "claimed_username", "claimed_at"])
    for r in rows:
        writer.writerow([r[0] or "", r[1] or "", r[2] or "", r[3] or "", r[4] or "", r[5] or "", r[6] or "", r[7] or ""])
    out.seek(0)
    bio = io.BytesIO(out.read().encode("utf-8"))
    bio.seek(0)
    await update.message.reply_document(document=InputFile(bio, filename="claims_export.csv"), caption="Exported claims (CSV)")

# Small help
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Commands:\n"
        "/start - intro\n"
        "/claim <Full Name>  - claim your credential (private chat only)\n"
        "/claim_login <login> - claim by login (private)\n"
        "(Admins) Send CSV file to this bot to upload credentials, or use /status and /export_claims"
    )

# ---- Wiring and main ----

def main():
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .build()
    )

    # student commands
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("claim", claim_cmd))

    # admin commands
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("export_claims", export_claims_cmd))
    # Document handler for CSV upload (admins only checked in handler)
    app.add_handler(MessageHandler(filters.Document.ALL & (~filters.COMMAND), handle_csv_document))

    logger.info("Bot starting (polling)...")
    app.run_polling()

if __name__ == "__main__":
    main()
