import argparse
import html
import json
import logging
import os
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

    def digest(self, manual: bool = False) -> None:
        digest.run(self.cfg, self.store, self.tg, manual)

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
        if action == "d":
            row = self.store.item(int(arg))
            group, rows = (row["grp"], [row]) if row else (None, [])
        elif action in ("dl", "ok", "sl"):
            group = arg
            rows = [r for r in self.store.group_items(group)
                    if action == "ok" or (r["importance"] or 3) <= digest.LOW_IMPORTANCE]
        else:
            return
        entry = self.store.digest(group) if group else None
        if entry is None:
            self.tg.answer_callback(cq["id"], "Digestul ăsta nu mai există.")
            return

        errors = []
        if action == "sl":
            self.store.toggle_show_low(group)
            entry = self.store.digest(group)
        elif action == "ok":
            for r in rows:
                if r["status"] == "pending":
                    self.store.set_status(r["id"], "kept")
        else:
            _, errors = self.trash(rows)
        text, buttons = digest.render(group, entry["header"], self.store.group_items(group),
                                      bool(entry["show_low"]))
        self.tg.edit(msg["message_id"], text, buttons)
        self.tg.answer_callback(cq["id"], errors[0][:190] if errors else "")

    def on_message(self, message: dict) -> None:
        if message.get("chat", {}).get("id") != self.cfg.telegram_chat_id:
            return
        text = (message.get("text") or "").strip()
        if text.startswith("/digest"):
            self.digest(manual=True)
        elif text.startswith("/start") or text.startswith("/help"):
            self.tg.send("Scrie /digest pentru un rezumat al mailurilor noi.")

    def run_forever(self, stop=lambda: False, offset: int | None = None) -> int | None:
        """Serve until stop() is true; returns the Telegram offset so a restart skips handled updates."""
        tz = ZoneInfo(self.cfg.timezone)
        due = next_run(self.cfg.digest_times, tz, datetime.now(tz))
        log.info("bot started; next scheduled digest: %s", due)
        while not stop():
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
        return offset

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
    rows = [{"id": i, "sender": m.sender, "subject": m.subject, "status": "pending",
             "summary": s.text if s else None, "importance": s.importance if s else None,
             "category": s.category if s else None} for i, (m, s) in enumerate(zip(mails, summaries))]
    text, buttons = digest.render("preview", f"📬 <b>{datetime.now():%d.%m %H:%M}</b>", rows)
    print(text)
    for row in buttons:
        print("  [" + "] [".join(label for label, _ in row) + "]")
    print(f"({len(mails)} mails, {time.time() - t:.1f} s)")


def _mtime(path: str) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _report_config_error(path: str, error: Exception) -> None:
    """Tell the chat, if the broken file still names one."""
    try:
        tg = json.loads(open(path, encoding="utf-8").read())["telegram"]
        Telegram(tg["token"], int(tg["chat_id"])).send(
            f"⚠️ Config greșit, botul așteaptă să-l repari:\n<pre>{html.escape(str(error))[:3000]}</pre>")
    except Exception:
        log.warning("could not report the config error on Telegram")


def serve(path: str) -> None:
    """Run the bot, and start it again with the new config whenever the file changes."""
    offset, last_error = None, None
    while True:
        stamp = _mtime(path)
        try:
            cfg = config_mod.load(path)
        except config_mod.ConfigError as e:
            log.error("config error: %s", e)
            if str(e) != last_error:
                _report_config_error(path, e)
            last_error = str(e)
            while _mtime(path) == stamp:
                time.sleep(5)
            continue
        bot = Bot(cfg)
        if last_error:
            bot.safely(lambda: bot.tg.send("✅ Config reparat, botul merge din nou."), "config notice")
            last_error = None
        offset = bot.run_forever(lambda: _mtime(path) != stamp, offset)
        log.info("%s changed, loading it again", path)


def main() -> None:
    p = argparse.ArgumentParser(prog="daily-brief")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the Telegram bot and the scheduled digests")
    r.add_argument("--config", default="config.json")
    d = sub.add_parser("digest", help="send one digest now and exit")
    d.add_argument("--config", default="config.json")
    c = sub.add_parser("chat-id", help="show chat ids that wrote to the bot")
    c.add_argument("token")
    n = sub.add_parser("notify", help="send one message to the chat and exit")
    n.add_argument("text")
    n.add_argument("--config", default="config.json")
    v = sub.add_parser("preview", help="summarize a JSON file of mails and print the digest")
    v.add_argument("mails")
    v.add_argument("--model", default="haiku")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.cmd == "chat-id":
        cmd_chat_id(args)
    elif args.cmd == "preview":
        cmd_preview(args)
    elif args.cmd == "notify":
        cfg = config_mod.load(args.config)
        Telegram(cfg.telegram_token, cfg.telegram_chat_id).send(html.escape(args.text))
    elif args.cmd == "digest":
        try:
            Bot(config_mod.load(args.config)).digest(manual=True)
        except config_mod.ConfigError as e:
            raise SystemExit(f"config error: {e}")
    else:
        serve(args.config)


if __name__ == "__main__":
    main()
