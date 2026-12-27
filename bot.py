"""Telegram bot entry point for the Running Coach.

Usage:
    # First time setup, for Strava only (Garmin just needs GARMIN_API_KEY in .env):
    python auth.py

    # Run the bot:
    python bot.py
"""
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env")

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from anthropic import APIError, RateLimitError

from config import MODEL_NAMES, SOURCE_NAMES, SOURCE_SETUP_HELP, get_config
from coach.agent import CoachSession
import db

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    level=logging.INFO,
    stream=sys.stdout,
)
# Request URLs contain the Telegram bot token, so keep the HTTP clients' INFO logs out
for _name in ("httpx", "httpx2"):
    logging.getLogger(_name).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# Single shared session — one MCP subprocess per data source for the whole bot lifetime
_coach: CoachSession | None = None

# Telegram max message length
_MAX_LEN = 4096

_ALLOWED_USER_ID = int(os.environ.get("TELEGRAM_ALLOWED_USER_ID", 0))


def _split(text: str) -> list[str]:
    """Split a long response into ≤4096-char chunks on newline boundaries."""
    if len(text) <= _MAX_LEN:
        return [text]
    chunks, current = [], []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if current_len + len(line) > _MAX_LEN and current:
            chunks.append("".join(current))
            current, current_len = [], 0
        current.append(line)
        current_len += len(line)
    if current:
        chunks.append("".join(current))
    return chunks


def _is_allowed(update: Update) -> bool:
    return update.effective_user.id == _ALLOWED_USER_ID


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    await update.message.reply_text(
        "Running Coach is ready! Ask me anything about your training.\n\n"
        "/source — switch between Strava and Garmin\n"
        "/model — switch between Claude and Qwen\n"
        "/reset — clear conversation history\n"
        "/memory — view what I remember about you\n"
        "/clearmemory — wipe my memory"
    )


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    await _coach.clear_history(update.effective_chat.id)
    await update.message.reply_text("Conversation history cleared. Fresh start!")


async def cmd_memory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    facts = await _coach.get_memory(update.effective_chat.id)
    if not facts:
        await update.message.reply_text(
            "No memory yet. Chat with me and I'll start remembering things about your training."
        )
    else:
        lines = "\n".join(f"• {f}" for f in facts)
        await update.message.reply_text(f"What I remember about you:\n\n{lines}")


async def cmd_clearmemory(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    await _coach.clear_memory(update.effective_chat.id)
    await update.message.reply_text("Memory cleared. I've forgotten everything I knew about you.")


async def cmd_source(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    current = await _coach.get_source(update.effective_chat.id)
    sources = _coach.available_sources()
    if len(sources) == 1:
        await update.message.reply_text(
            f"I'm using {SOURCE_NAMES[current]}, the only data source available right now."
        )
        return
    buttons = [
        InlineKeyboardButton(
            f"✓ {SOURCE_NAMES[s]}" if s == current else SOURCE_NAMES[s],
            callback_data=f"source:{s}",
        )
        for s in sources
    ]
    await update.message.reply_text(
        f"I'm using {SOURCE_NAMES[current]}. Which source should I use?\n\n"
        "Switching clears our conversation, but I'll keep what I remember about you.",
        reply_markup=InlineKeyboardMarkup([buttons]),
    )


async def handle_source_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    query = update.callback_query
    await query.answer()  # stops the button's loading animation
    source = query.data.split(":", 1)[1]
    try:
        changed = await _coach.set_source(update.effective_chat.id, source)
    except ValueError:
        # An old button for a source that has since been removed
        await query.edit_message_text("That source isn't available any more. Try /source again.")
        return
    name = SOURCE_NAMES[source]
    await query.edit_message_text(
        f"Switched to {name}. Fresh conversation, same memory of you."
        if changed
        else f"Still using {name}. Nothing changed."
    )


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    current = await _coach.get_model(update.effective_chat.id)
    models = _coach.available_models()
    if len(models) == 1:
        await update.message.reply_text(
            f"I'm using {MODEL_NAMES[current]}, the only model available right now."
        )
        return
    buttons = [
        InlineKeyboardButton(
            f"✓ {MODEL_NAMES[m]}" if m == current else MODEL_NAMES[m],
            callback_data=f"model:{m}",
        )
        for m in models
    ]
    await update.message.reply_text(
        f"I'm using {MODEL_NAMES[current]}. Which model should I use?\n\n"
        "Our recent conversation carries over to the new model, including any training "
        "data in it. To avoid that, send /reset before your next message.",
        reply_markup=InlineKeyboardMarkup([buttons]),
    )


async def handle_model_choice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    query = update.callback_query
    await query.answer()  # stops the button's loading animation
    model = query.data.split(":", 1)[1]
    try:
        changed = await _coach.set_model(update.effective_chat.id, model)
    except ValueError:
        # An old button for a model that has since been removed
        await query.edit_message_text("That model isn't available any more. Try /model again.")
        return
    name = MODEL_NAMES[model]
    await query.edit_message_text(
        f"Switched to {name}. We can carry on where we left off."
        if changed
        else f"Still using {name}. Nothing changed."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed(update):
        return
    chat_id = update.effective_chat.id
    user_message = update.message.text

    source = await _coach.get_source(chat_id)
    model = await _coach.get_model(chat_id)
    status = await update.message.reply_text(f"Checking your {SOURCE_NAMES[source]} data...")

    try:
        reply = await _coach.chat(chat_id, user_message)
        await status.delete()
        if reply:
            for chunk in _split(reply):
                await update.message.reply_text(chunk)
        else:
            await update.message.reply_text("I didn't get a response. Please try again.")
    except RateLimitError:
        await status.delete()
        await update.message.reply_text(
            "I'm being rate limited by the API. Please wait a minute and try again."
        )
    except Exception as e:
        logger.exception("Error processing message from chat %s", chat_id)
        await status.delete()
        if model == "qwen" and isinstance(e, APIError):
            text = "Qwen couldn't answer. Please try again, or use /model to switch to Claude."
        else:
            text = "Something went wrong on my end. Please try again."
        await update.message.reply_text(text)


async def post_init(application: Application):
    global _coach
    await db.init_pool()
    logger.info("Starting coach session...")
    _coach = CoachSession()
    await _coach.start()
    logger.info("Coach session ready.")


async def post_shutdown(application: Application):
    if _coach:
        logger.info("Shutting down coach session...")
        await _coach.stop()
    await db.close_pool()


def check_setup():
    try:
        config = get_config()
    except KeyError as e:
        print(f"Missing environment variable: {e}")
        print("Copy .env.example to .env and fill in your credentials.")
        sys.exit(1)

    if not config.available_sources():
        print(SOURCE_SETUP_HELP)
        sys.exit(1)

    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        print("Missing TELEGRAM_BOT_TOKEN in .env")
        sys.exit(1)

    if not os.environ.get("TELEGRAM_ALLOWED_USER_ID"):
        print("Missing TELEGRAM_ALLOWED_USER_ID in .env")
        sys.exit(1)


def main():
    check_setup()

    app = (
        Application.builder()
        .token(os.environ["TELEGRAM_BOT_TOKEN"])
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CommandHandler("memory", cmd_memory))
    app.add_handler(CommandHandler("clearmemory", cmd_clearmemory))
    app.add_handler(CommandHandler("source", cmd_source))
    app.add_handler(CallbackQueryHandler(handle_source_choice, pattern=r"^source:"))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CallbackQueryHandler(handle_model_choice, pattern=r"^model:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
