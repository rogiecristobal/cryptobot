"""
TTR inside the existing bot: reconcile() orphan guard and /ttr_* handler registration.
No network: dummy keys, fake exchange.
"""
import os
import tempfile
import types
import unittest
from unittest import mock

for k, v in {"BITUNIX_API_KEY": "test", "BITUNIX_API_SECRET": "test", "TELEGRAM_BOT_TOKEN": "1:test",
             "TELEGRAM_CHAT_ID": "1"}.items():
    os.environ.setdefault(k, v)

from state_db import StateDB          # noqa: E402
from trade_manager import TradeManager  # noqa: E402
from ttr.store import Store           # noqa: E402


class FakeBotExchange:
    def __init__(self, positions):
        self.positions = positions

    def get_all_open_positions(self):
        return self.positions


def pos(sym):
    return {"symbol": sym, "position_id": "x", "side": "LONG", "size": 1.0, "avg_price": 10.0,
            "stop_loss": 9.0, "sl_prices": [9.0], "take_profit": 0.0, "tp_prices": []}


class ReconcileGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ttr_db = os.path.join(self.tmp.name, "ttr_state.db")
        store = Store(self.ttr_db)
        store.insert_trade(client_id="ttrZECUSDT1", symbol="ZECUSDT", direction=1, status="open",
                           candle_time=1, risk_dist=1.0, stop=9.0)
        store.close()
        self.db = StateDB(os.path.join(self.tmp.name, "trades.db"))

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_ttr_position_not_adopted_but_real_orphan_is(self):
        tm = TradeManager(FakeBotExchange([pos("ZECUSDT"), pos("BTCUSDT")]), self.db, lambda m: None)
        with mock.patch("ttr.config.STATE_DB_PATH", self.ttr_db):
            msgs = tm.reconcile()
        self.assertIsNone(self.db.get("ZECUSDT"))
        self.assertIsNotNone(self.db.get("BTCUSDT"))
        self.assertTrue(any("BTCUSDT" in m for m in msgs))
        self.assertFalse(any("ZECUSDT" in m for m in msgs))

    def test_unreadable_ttr_state_protects_ttr_coins_when_enabled(self):
        tm = TradeManager(FakeBotExchange([pos("ZECUSDT")]), self.db, lambda m: None)
        bad = os.path.join(self.tmp.name, "not_a_db.db")
        with open(bad, "w") as f:
            f.write("garbage")
        with mock.patch("ttr.config.STATE_DB_PATH", bad), \
                mock.patch.dict(os.environ, {"TTR_ENABLED": "true", "TTR_SYMBOLS": "ZEC"}):
            tm.reconcile()
        self.assertIsNone(self.db.get("ZECUSDT"))


class TelegramRegistrationTests(unittest.TestCase):
    def test_handlers_registered_before_bot_handlers(self):
        from telegram.ext import Application
        from ttr import telegram_cmds
        app = Application.builder().token("1:test").build()
        telegram_cmds.register(app, worker=object())
        names = {c for h in app.handlers[telegram_cmds.GROUP] for c in getattr(h, "commands", ())}
        self.assertEqual(names, {"ttr_status", "ttr_trades", "ttr_pause", "ttr_resume", "ttr_close", "ttr_help"})
        self.assertEqual(telegram_cmds.GROUP, -1)

    def test_menu_lists_bot_and_ttr_commands_in_owner_chat(self):
        import asyncio
        import telegram_bot
        from telegram import MenuButtonCommands
        from ttr import telegram_cmds
        app = telegram_bot.build_app(manager_ref=object())
        telegram_cmds.register(app, worker=object())
        with mock.patch("telegram.ext.ExtBot.set_my_commands", new_callable=mock.AsyncMock) as cmds, \
                mock.patch("telegram.ext.ExtBot.set_chat_menu_button", new_callable=mock.AsyncMock) as menu,                 mock.patch("telegram.ext.ExtBot.send_message", new_callable=mock.AsyncMock) as send:
            asyncio.run(telegram_bot.setup_menu(app))
        names = [c.command for c in cmds.call_args.args[0]]
        self.assertEqual(names[:3], ["place", "status", "close"])
        self.assertIn("help", names)
        self.assertIn("ttr_status", names)
        self.assertEqual(cmds.call_args.kwargs["scope"].chat_id, 1)
        self.assertIsInstance(menu.call_args.kwargs["menu_button"], MenuButtonCommands)
        # The keyboard: bot rows with the TTR rows above Help, sent silently to the owner.
        kb = send.call_args.kwargs["reply_markup"]
        labels = [[b.text for b in row] for row in kb.keyboard]
        self.assertEqual(labels, [["📊 Status", "❌ Close all"], ["📈 TTR status", "🧾 TTR trades"],
                                  ["⏸️ Pause TTR", "▶️ Resume TTR"], ["❓ Help"]])
        self.assertTrue(kb.is_persistent and kb.resize_keyboard)
        self.assertEqual(send.call_args.kwargs["chat_id"], 1)
        self.assertTrue(send.call_args.kwargs["disable_notification"])
        # Every menu entry is a registered command.
        registered = {c for handlers in app.handlers.values() for h in handlers for c in getattr(h, "commands", ())}
        self.assertTrue(set(names) <= registered)

    def test_menu_failure_does_not_raise(self):
        import asyncio
        import telegram_bot
        app = telegram_bot.build_app(manager_ref=object())
        with mock.patch("telegram.ext.ExtBot.set_my_commands", side_effect=RuntimeError("no network")),                 mock.patch("telegram.ext.ExtBot.send_message", side_effect=RuntimeError("no network")):
            asyncio.run(telegram_bot.setup_menu(app))



class KeyboardButtonTests(unittest.TestCase):
    """A button tap is a text message with the label; run it through the real handlers."""

    def setUp(self):
        import telegram_bot
        from ttr import telegram_cmds

        class TM:
            db = types.SimpleNamespace(all_active=lambda: ["BTCUSDT"])
            def get_status(self, symbol):
                return f"status for {symbol}"

        class Worker:
            paused = None
            def set_paused(self, p):
                Worker.paused = p
                return f"paused={p}"

        self.worker = Worker
        self.app = telegram_bot.build_app(types.SimpleNamespace(tm=TM()))
        telegram_cmds.register(self.app, Worker())

    def tap(self, label, chat_id=1):
        import asyncio
        import datetime
        from telegram import Chat, Message, Update, User
        from telegram.ext import ApplicationHandlerStop, CallbackContext
        msg = Message(1, datetime.datetime.now(datetime.timezone.utc), Chat(chat_id, "private"),
                      from_user=User(chat_id, "u", False), text=label)
        msg.set_bot(self.app.bot)
        update = Update(1, message=msg)
        replies = []

        async def run():
            for group in sorted(self.app.handlers):
                for h in self.app.handlers[group]:
                    check = h.check_update(update)
                    if check is None or check is False:
                        continue
                    ctx = CallbackContext.from_update(update, self.app)
                    try:
                        await h.callback(update, ctx)
                    except ApplicationHandlerStop:
                        return
                    break

        async def fake_reply(self_msg, text, *a, **k):
            replies.append((text, k.get("reply_markup")))

        with mock.patch("telegram.Message.reply_text", fake_reply):
            asyncio.run(run())
        return replies

    def test_status_button(self):
        self.assertEqual(self.tap("📊 Status")[0][0], "status for None")

    def test_close_all_button_asks_for_confirm(self):
        text, markup = self.tap("❌ Close all")[0]
        self.assertIn("Close ALL 1 active positions?", text)
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "close_all:all")

    def test_help_button_shows_keyboard(self):
        text, markup = self.tap("❓ Help")[0]
        self.assertIn("/menu", text)
        self.assertEqual(markup.keyboard[0][0].text, "📊 Status")

    def test_ttr_buttons(self):
        self.assertEqual(self.tap("⏸️ Pause TTR")[0][0], "[TTR] paused=True")
        self.assertTrue(self.worker.paused)
        self.tap("▶️ Resume TTR")
        self.assertFalse(self.worker.paused)

    def test_other_chats_ignored(self):
        self.assertEqual(self.tap("📊 Status", chat_id=999), [])
        self.assertEqual(self.tap("⏸️ Pause TTR", chat_id=999), [])
        self.assertIsNone(self.worker.paused)

    def test_plain_text_not_a_button(self):
        self.assertEqual(self.tap("hello"), [])


if __name__ == "__main__":
    unittest.main()
