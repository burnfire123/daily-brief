import argparse
import html
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import config as config_mod
from . import digest, llm
from .sources.mail import Mail, MailSource
from .store import Store
from .telegram import Telegram

log = logging.getLogger("daily_brief")


def next_run(times: list[str], tz: ZoneInfo, now: datetime) -> datetime | None:
    candidates = []
    for t in times:
        hour, minute = map(int, t.split(":"))
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        candidates.append(at)
    return min(candidates, default=None)


class Bot:
    def __init__(self, cfg: config_mod.Config):
        self.cfg = cfg
        self.store = Store(cfg.data_dir / "daily-brief.sqlite")
        self.tg = Telegram(cfg.telegram_token, cfg.telegram_chat_id)
        self.accounts = {a.name: a for a in cfg.accounts}

    def digest(self) -> None:
        try:
            digest.run(self.cfg, self.store, self.tg)
        except Exception as e:
            log.exception("digest failed")
            self.tg.send(f"⚠️ Eroare la digest: {e}"[:500])

    def trash(self, rows) -> tuple[int, list[str]]:
        by_account = defaultdict(list)
        for row in rows:
            if row["status"] == "pending":
                by_account[row["account"]].append(row)
        moved, errors = 0, []
        for name, items in by_account.items():
            account = self.accounts.get(name)
            if account is None:
                errors.append(f"{name}: contul nu mai e în config")
                continue
            try:
                with MailSource(account) as src:
                    for row in items:
                        src.move_to_trash(row["uidvalidity"], row["uid"])
                        self.store.set_status(row["id"], "deleted")
                        moved += 1
            except Exception as e:
                log.exception("moving to trash on %s failed", name)
                errors.append(f"{name}: {e}")
        return moved, errors

    def on_callback(self, cq: dict) -> None:
        msg = cq.get("message") or {}
        if msg.get("chat", {}).get("id") != self.cfg.telegram_chat_id:
            return
        action, _, arg = (cq.get("data") or "").partition(":")
        message_id = msg["message_id"]

        if action in ("d", "k"):
            row = self.store.item(int(arg))
            if row is None:
                self.tg.answer_callback(cq["id"], "Nu mai găsesc mailul.")
                return
            text = digest.format_item(row["importance"], row["category"], row["summary"],
                                      row["sender"], row["account"], row["subject"])
            if action == "d":
                moved, errors = self.trash([row])
                if errors:
                    self.tg.answer_callback(cq["id"], errors[0][:190])
                    return
                self.tg.edit(message_id, text + "\n\n🗑 <i>Mutat în Trash</i>")
            else:
                self.store.set_status(row["id"], "kept")
                self.tg.edit(message_id, text + "\n\n✓ <i>Păstrat</i>")
            self.tg.answer_callback(cq["id"])

        elif action in ("dg", "kg"):
            rows = self.store.group_items(arg)
            if action == "dg":
                moved, errors = self.trash(rows)
                text = f"🗑 {moved} mailuri neimportante mutate în Trash"
                if errors:
                    text += "\n⚠️ " + "\n⚠️ ".join(errors)
                    self.tg.edit(message_id, text[:4000], [[("🗑 Încearcă din nou", f"dg:{arg}")]])
                else:
                    self.tg.edit(message_id, text)
            else:
                for row in rows:
                    if row["status"] == "pending":
                        self.store.set_status(row["id"], "kept")
                self.tg.edit(message_id, f"✓ {len(rows)} mailuri neimportante păstrate")
            self.tg.answer_callback(cq["id"])

    def on_message(self, message: dict) -> None:
        if message.get("chat", {}).get("id") != self.cfg.telegram_chat_id:
            return
        text = (message.get("text") or "").strip()
        if text.startswith("/digest"):
            self.digest()
        elif text.startswith("/start") or text.startswith("/help"):
            self.tg.send("Scrie /digest pentru un rezumat al mailurilor noi.")

    def run_forever(self) -> None:
        tz = ZoneInfo(self.cfg.timezone)
        offset = None
        due = next_run(self.cfg.digest_times, tz, datetime.now(tz))
        log.info("bot started; next scheduled digest: %s", due)
        while True:
            now = datetime.now(tz)
            if due and now >= due:
                self.safely(self.digest, "scheduled digest")
                due = next_run(self.cfg.digest_times, tz, datetime.now(tz))
                log.info("next scheduled digest: %s", due)
                continue
            wait = 50 if due is None else max(1, min(50, int((due - now).total_seconds())))
            try:
                updates = self.tg.updates(offset, timeout=wait)
            except Exception:
                log.exception("getUpdates failed")
                time.sleep(10)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                if "callback_query" in u:
                    self.safely(lambda: self.on_callback(u["callback_query"]), f"update {u['update_id']}")
                elif "message" in u:
                    self.safely(lambda: self.on_message(u["message"]), f"update {u['update_id']}")

    def safely(self, action, what: str) -> None:
        try:
            action()
        except Exception as e:
            log.exception("%s failed", what)
            try:
                self.tg.send(f"⚠️ Eroare: {html.escape(type(e).__name__)}: {html.escape(str(e))[:300]}")
            except Exception:
                log.exception("could not report the error")


def cmd_chat_id(args) -> None:
    """Print the chat ids of recent messages to the bot, to fill telegram.chat_id."""
    tg = Telegram(args.token, 0)
    for u in tg.updates(None, timeout=0):
        msg = u.get("message") or {}
        chat = msg.get("chat", {})
        print(chat.get("id"), chat.get("username") or chat.get("title"), repr(msg.get("text")))


def cmd_preview(args) -> None:
    """Summarize mails from a JSON file and print the digest, without IMAP or Telegram."""
    raw = json.load(open(args.mails))
    mails = [Mail("preview", 0, i, "", m["from"], m["subject"], m["body"][:300]) for i, m in enumerate(raw)]
    cfg = llm.LlmConfig(model=args.model)
    t = time.time()
    summaries = llm.summarize(mails, cfg)
    entries = [digest.Entry(i, m, s) for i, (m, s) in enumerate(zip(mails, summaries))]
    for text, buttons, _, _ in digest.render(entries, [], datetime.now()):
        print(text)
        if buttons:
            print("  " + " | ".join(label for row in buttons for label, _ in row))
        print()
    print(f"({len(mails)} mails, {time.time() - t:.1f} s)")


def main() -> None:
    p = argparse.ArgumentParser(prog="daily-brief")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the Telegram bot and the scheduled digests")
    r.add_argument("--config", default="config.toml")
    d = sub.add_parser("digest", help="send one digest now and exit")
    d.add_argument("--config", default="config.toml")
    c = sub.add_parser("chat-id", help="show chat ids that wrote to the bot")
    c.add_argument("token")
    v = sub.add_parser("preview", help="summarize a JSON file of mails and print the digest")
    v.add_argument("mails")
    v.add_argument("--model", default="haiku")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.cmd == "chat-id":
        cmd_chat_id(args)
    elif args.cmd == "preview":
        cmd_preview(args)
    else:
        bot = Bot(config_mod.load(args.config))
        if args.cmd == "digest":
            bot.digest()
        else:
            bot.run_forever()


if __name__ == "__main__":
    main()
