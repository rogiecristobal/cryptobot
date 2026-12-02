"""
/ttr_* commands, registered on the EXISTING Telegram Application (no second
polling loop: Telegram allows only one per token).

They are added in handler group -1, which runs before the existing bot's
handlers in group 0, and they raise ApplicationHandlerStop so the existing
catch-all button handler never sees a TTR button. Only TELEGRAM_CHAT_ID
(the owner) can use them, the same check as the existing commands.
"""
import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import config

log = logging.getLogger("ttr.telegram")
GROUP = -1
P = "[TTR] "
BTN_STATUS = "📈 TTR status"
BTN_TRADES = "🧾 TTR trades"
BTN_PAUSE = "⏸️ Pause TTR"
BTN_RESUME = "▶️ Resume TTR"

HELP = (P + "Trend Target Ribbon commands\n\n"
        "/ttr_status — account equity, each coin's trend and TTR position\n"
        "/ttr_trades [n] — last n closed TTR trades (default 10), P&L in $ and R\n"
        "/ttr_pause — stop new entries (open trades keep their SL; flips still close them)\n"
        "/ttr_resume — allow new entries again\n"
        "/ttr_close <COIN|all> — close TTR position(s) at market, after a confirm\n"
        "/ttr_help — this message\n\n"
        "TTR trades each coin on 4H candles: it enters on a trend flip with a fixed SL and exits on the "
        "opposite flip or the SL. A closed coin re-enters only on its next flip.")


def register(app, worker):
    def authorized(update: Update) -> bool:
        return bool(update.effective_chat) and update.effective_chat.id == config.TELEGRAM_CHAT_ID

    def command(fn):
        async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
            if authorized(update):
                try:
                    await fn(update, context)
                except Exception as e:
                    log.exception("TTR command failed")
                    await update.effective_message.reply_text(f"{P}⚠️ Error: {e}")
            raise ApplicationHandlerStop
        return handler

    async def reply(update: Update, text: str, markup=None):
        await update.effective_message.reply_text(text if text.startswith(P) else P + text, reply_markup=markup)

    @command
    async def ttr_status(update, context):
        await reply(update, await asyncio.to_thread(worker.status_text))

    @command
    async def ttr_trades(update, context):
        n = 10
        if context.args:
            try:
                n = max(1, min(50, int(context.args[0])))
            except ValueError:
                await reply(update, "Usage: /ttr_trades [n]")
                return
        await reply(update, await asyncio.to_thread(worker.trades_text, n))

    @command
    async def ttr_pause(update, context):
        await reply(update, worker.set_paused(True))

    @command
    async def ttr_resume(update, context):
        await reply(update, worker.set_paused(False))

    @command
    async def ttr_close(update, context):
        if not context.args:
            await reply(update, "Usage: /ttr_close <COIN|all>   e.g. /ttr_close ZEC")
            return
        arg = context.args[0].upper()
        targets = await asyncio.to_thread(worker.close_targets, arg)
        if not targets:
            await reply(update, f"No open TTR position for {arg}.")
            return
        names = ", ".join(f"{t['symbol']} {'LONG' if t['direction'] == 1 else 'SHORT'}" for t in targets)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("⚠️ Close at market", callback_data=f"ttr:close:{arg}"),
                                    InlineKeyboardButton("Cancel", callback_data="ttr:cancel")]])
        await reply(update, f"Close {names} at market? TTR re-enters only on the next trend flip.", kb)

    @command
    async def ttr_help(update, context):
        await reply(update, HELP)

    async def ttr_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if authorized(update):
            query = update.callback_query
            try:
                await query.answer()
                _, action, *rest = query.data.split(":")
                if action == "close":
                    text = await asyncio.to_thread(worker.close_trades, rest[0])
                else:
                    text = "Cancelled."
                await query.edit_message_text(P + text)
            except Exception as e:
                log.exception("TTR button failed")
                try:
                    await query.edit_message_text(f"{P}⚠️ Error: {e}")
                except Exception:
                    pass
        raise ApplicationHandlerStop

    # Keyboard buttons: each tap arrives as its label and runs the matching command.
    buttons = {BTN_STATUS: ttr_status, BTN_TRADES: ttr_trades, BTN_PAUSE: ttr_pause, BTN_RESUME: ttr_resume}

    async def ttr_keyboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
        context.args = []
        await buttons[update.effective_message.text](update, context)   # raises ApplicationHandlerStop

    app.add_handler(MessageHandler(filters.Text(list(buttons)), ttr_keyboard), group=GROUP)
    app.bot_data.setdefault("keyboard_extra_rows", []).extend([[BTN_STATUS, BTN_TRADES], [BTN_PAUSE, BTN_RESUME]])

    # Listed in the Telegram Menu button (telegram_bot.setup_menu runs at startup, after this).
    app.bot_data.setdefault("menu_commands_extra", []).extend([
        ("ttr_status", "TTR strategy: trends, positions, equity"),
        ("ttr_trades", "TTR: last closed trades [n]"),
        ("ttr_pause", "TTR: stop new entries"),
        ("ttr_resume", "TTR: allow new entries"),
        ("ttr_close", "TTR: close position <COIN|all>"),
        ("ttr_help", "TTR commands"),
    ])

    for name, fn in (("ttr_status", ttr_status), ("ttr_trades", ttr_trades), ("ttr_pause", ttr_pause),
                     ("ttr_resume", ttr_resume), ("ttr_close", ttr_close), ("ttr_help", ttr_help)):
        app.add_handler(CommandHandler(name, fn), group=GROUP)
    app.add_handler(CallbackQueryHandler(ttr_button, pattern=r"^ttr:"), group=GROUP)
