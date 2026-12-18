import argparse
import dataclasses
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
    rows = [{"id": i, "account": m.account, "sender": m.sender, "subject": m.subject, "status": "pending",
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


def _report_config_error(path: str, error: Exception, last_good: config_mod.Config | None) -> None:
    """Tell the chat named in the broken file or, if it cannot be read, in the last good one."""
    try:
        try:
            tg = json.loads(open(path, encoding="utf-8").read())["telegram"]
            token, chat_id = tg["token"], int(tg["chat_id"])
        except Exception:
            if last_good is None:
                raise
            token, chat_id = last_good.telegram_token, last_good.telegram_chat_id
        Telegram(token, chat_id).send(
            f"⚠️ Config greșit, botul așteaptă să-l repari:\n<pre>{html.escape(str(error))[:3000]}</pre>")
    except Exception:
        log.warning("could not report the config error on Telegram")


def serve(path: str) -> None:
    """Run the bot, and start it again with the new config whenever the file changes."""
    offset, last_error, last_good = None, None, None
    while True:
        stamp = _mtime(path)
        try:
            cfg = config_mod.load(path)
        except config_mod.ConfigError as e:
            log.error("config error: %s", e)
            if str(e) != last_error:
                _report_config_error(path, e, last_good)
            last_error = str(e)
            while _mtime(path) == stamp:
                time.sleep(5)
            continue
        last_good = cfg
        bot = Bot(cfg)
        if last_error:
            bot.safely(lambda: bot.tg.send("✅ Config reparat, botul merge din nou."), "config notice")
            last_error = None
        offset = bot.run_forever(lambda: _mtime(path) != stamp, offset)
        log.info("%s changed, loading it again", path)


def cmd_digest(cfg: config_mod.Config, days: int | None, account: str | None) -> None:
    if account:
        cfg = dataclasses.replace(cfg, accounts=[a for a in cfg.accounts if a.name == account])
        if not cfg.accounts:
            raise SystemExit(f"no enabled account named {account!r}")
    bot = Bot(dataclasses.replace(cfg, first_run_days=days) if days is not None else cfg)
    if days is not None:
        for a in bot.cfg.accounts:
            bot.store.forget_mailbox(a.name)
    bot.digest(manual=True)


def cmd_accounts(cfg: config_mod.Config, days: int) -> None:
    store = Store(cfg.data_dir / "daily-brief.sqlite")
    for a in cfg.accounts:
        _, last_uid = store.mailbox_state(a.name)
        try:
            with MailSource(a) as src:
                status = f"login OK, {src.count_since(days)} mails in {a.folder} in the last {days} days"
        except Exception as e:
            status = f"FAILED: {e}"
        print(f"{a.name} ({a.user}): {status}; last UID seen: {last_uid}")


def main() -> None:
    p = argparse.ArgumentParser(prog="daily-brief")
    sub = p.add_subparsers(dest="cmd", required=True)
    default_config = os.environ.get("DAILY_BRIEF_CONFIG", "config.json")

    def command(name, help):
        c = sub.add_parser(name, help=help)
        c.add_argument("--config", default=default_config)
        return c

    command("run", "run the Telegram bot and the scheduled digests")
    d = command("digest", "send one digest now and exit")
    d.add_argument("--days", type=int, help="look back this many days instead of from the last digest; "
                                            "mails already in a digest are left out")
    d.add_argument("--account", help="only this account")
    a = command("accounts", "log in to every account and count its recent mail")
    a.add_argument("--days", type=int, default=1)
    n = command("notify", "send one message to the chat and exit")
    n.add_argument("text")
    c = sub.add_parser("chat-id", help="show chat ids that wrote to the bot")
    c.add_argument("token")
    v = sub.add_parser("preview", help="summarize a JSON file of mails and print the digest")
    v.add_argument("mails")
    v.add_argument("--model", default="haiku")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.cmd == "chat-id":
        cmd_chat_id(args)
        return
    if args.cmd == "preview":
        cmd_preview(args)
        return
    if args.cmd == "run":
        serve(args.config)
        return
    try:
        cfg = config_mod.load(args.config)
    except config_mod.ConfigError as e:
        raise SystemExit(f"config error: {e}")
    if args.cmd == "notify":
        Telegram(cfg.telegram_token, cfg.telegram_chat_id).send(html.escape(args.text))
    elif args.cmd == "digest":
        cmd_digest(cfg, args.days, args.account)
    elif args.cmd == "accounts":
        cmd_accounts(cfg, args.days)


if __name__ == "__main__":
    main()
