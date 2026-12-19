import argparse
import dataclasses
import html
import json
import logging
import os
import re
import time
from collections import defaultdict
from pathlib import Path
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config as config_mod
from . import digest, llm
from .sources.mail import Mail, MailSource
from .sources.notion import NotionAuth, NotionMcp
from .store import Store
from .telegram import Telegram

log = logging.getLogger("daily_brief")


MAX_LOOKBACK_DAYS = 60
# The menu Telegram shows next to the input field.
COMMANDS = [
    {"command": "digest", "description": "Mailurile noi; cu un număr, ultimele N zile"},
    {"command": "ore", "description": "Orele digestului automat"},
    {"command": "monitor", "description": "Versiune, conturi, consum"},
    {"command": "notion", "description": "Conectează Notion"},
    {"command": "help", "description": "Comenzi și butoane"},
]


def _clock(text: str) -> str | None:
    m = re.fullmatch(r"([01]?[0-9]|2[0-3])[:.]([0-5][0-9])", text)
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else None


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
        self.started = datetime.now(ZoneInfo(cfg.timezone))
        self.notion = NotionAuth(cfg.data_dir / "notion-oauth.json")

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
            # d:<group>:<item>; buttons sent before mails could be in several digests carry only the item.
            group, _, item = arg.rpartition(":")
            row = self.store.item(int(item))
            group, rows = (group or (row and row["grp"]), [row] if row else [])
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
                                      bool(entry["show_low"]), entry["footer"])
        self.tg.edit(msg["message_id"], text, buttons)
        self.tg.answer_callback(cq["id"], errors[0][:190] if errors else "")

    def on_message(self, message: dict) -> None:
        if message.get("chat", {}).get("id") != self.cfg.telegram_chat_id:
            return
        command, _, rest = (message.get("text") or "").strip().partition(" ")
        command = command.split("@")[0]
        if command == "/digest":
            if not rest.strip():
                self.digest(manual=True)
            elif rest.strip().isdigit() and 1 <= int(rest) <= MAX_LOOKBACK_DAYS:
                self.tg.send(f"⏳ Adun mailurile din ultimele {int(rest)} zile…")
                digest.lookback(self.cfg, self.store, self.tg, int(rest))
            else:
                self.tg.send(f"Scrie /digest sau /digest 7, cu un număr de zile între 1 și {MAX_LOOKBACK_DAYS}.")
        elif command == "/ore":
            self.tg.send(self.change_times(rest.split()))
        elif command == "/notion":
            self.tg.send(self.notion_login(rest.strip()))
        elif command == "/monitor":
            self.tg.send(self.monitor_text())
        elif command in ("/help", "/start"):
            self.tg.send(self.help_text())

    def change_times(self, args: list[str]) -> str:
        if not args:
            current = ", ".join(self.cfg.digest_times) or "niciuna, doar la /digest"
            return f"Ore digest: {current}.\nSchimbă cu /ore 07:30 19:00, sau /ore off ca să le oprești."
        times = [] if args == ["off"] else sorted({_clock(a) for a in args})
        if None in times:
            return "Orele se scriu ca 7:30 sau 07:30, separate prin spațiu; /ore off le oprește."
        try:
            config_mod.set_digest_times(self.cfg.path, times)
        except Exception as e:
            log.exception("writing digest times failed")
            return f"⚠️ Nu am putut schimba orele: {html.escape(str(e))[:300]}"
        return (f"✅ Ore noi: {', '.join(times)}." if times else "✅ Digestul automat e oprit.") + \
            " Se aplică în cel mult un minut."

    def notion_login(self, redirected_url: str) -> str:
        if redirected_url:
            self.notion.finish(redirected_url)
            with NotionMcp(self.notion) as mcp:
                count = len(mcp.tools())
            return f"✅ Conectat la Notion ({count} unelte disponibile)."
        if self.notion.signed_in and not redirected_url:
            return "Notion e conectat. Ca să te conectezi din nou, deschide linkul de mai jos.\n\n" + \
                self._notion_link()
        return self._notion_link()

    def _notion_link(self) -> str:
        url = html.escape(self.notion.start())
        return ("1. Deschide <a href=\"" + url + "\">linkul ăsta</a> și dă acces la workspace.\n"
                "2. La final browserul arată o pagină de eroare (localhost). E normal.\n"
                "3. Copiază adresa paginii aceleia și trimite-o aici: /notion &lt;adresa&gt;")

    def help_text(self) -> str:
        times = " și ".join(self.cfg.digest_times)
        return "\n".join([
            "<b>Comenzi</b>",
            "/digest: mailurile noi de la ultimul digest",
            f"/digest 7: toate mailurile din ultimele 7 zile, și cele deja arătate (cel mult {MAX_LOOKBACK_DAYS})",
            "/ore 07:30 19:00: schimbă orele digestului automat (/ore off îl oprește)",
            "/monitor: versiune, conturi, consum",
            "/notion: conectează contul Notion",
            "/help: mesajul ăsta",
            "",
            "<b>Butoane</b>",
            "🗑 3: mută mailul 3 în coșul de gunoi",
            "👀 Arată-le: lista mailurilor neimportante",
            "🗑 Neimportante: le mută pe toate în coș",
            "✓ Păstrează restul: închide digestul fără să șteargă nimic",
            "",
            f"Digest automat la {times}." if times else "Digest automat: oprit, doar la /digest.",
        ])

    def monitor_text(self) -> str:
        tz = ZoneInfo(self.cfg.timezone)
        now = datetime.now(tz)
        version_file = self.cfg.data_dir / "version"
        version = version_file.read_text().strip() if version_file.exists() else "necunoscută"
        due = next_run(self.cfg.digest_times, tz, now)
        lines = ["🩺 <b>Stare</b>",
                 f"Versiune: {html.escape(version)}",
                 f"Rulează din {self.started:%d.%m %H:%M}",
                 f"Următorul digest: {due:%d.%m %H:%M}" if due else "Digest automat: oprit",
                 "", "<b>Conturi</b> (mailuri în ultimele 24 h)"]
        for a in self.cfg.accounts:
            try:
                with MailSource(a) as src:
                    lines.append(f"✓ {html.escape(a.name)}: {src.count_since(1)}")
            except Exception as e:
                lines.append(f"✗ {html.escape(a.name)}: {html.escape(str(e))[:150]}")
        if self.cfg.notion_todo:
            todos, error = digest.read_todos(self.cfg)
            lines.append(f"✗ {html.escape(error)[:150]}" if error
                         else "– Notion: neconectat, trimite /notion" if todos is None
                         else f"✓ Notion: {len(todos)} to-do deschise")
        today = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        lines += ["", "<b>Consum</b> (preț API, inclus în abonament)"]
        for label, since in (("Azi", f"{today:%Y-%m-%d %H:%M:%S}"),
                             ("Luna asta", digest.month_start(now)), ("De la început", None)):
            u = self.store.usage_total(since)
            lines.append(f"{label}: {digest.usd(u['cost_usd'])}, {u['digests']} digesturi, {u['mails']} mailuri rezumate")
        stats = self.store.stats()
        size = (self.cfg.data_dir / "daily-brief.sqlite").stat().st_size / 1e6
        lines += ["", f"Bază de date: {stats['items']} mailuri ({stats['deleted']} șterse), "
                      f"{size:.1f} MB".replace(".", ",")]
        return "\n".join(lines)

    def run_forever(self, stop=lambda: False, offset: int | None = None) -> int | None:
        """Serve until stop() is true; returns the Telegram offset so a restart skips handled updates."""
        tz = ZoneInfo(self.cfg.timezone)
        due = next_run(self.cfg.digest_times, tz, datetime.now(tz))
        log.info("bot started; next scheduled digest: %s", due)
        self.safely(lambda: self.tg.call("setMyCommands", commands=COMMANDS), "setMyCommands")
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
    mails = [Mail(m.get("account", "preview"), 0, i, "", m["from"], m["subject"], m["body"][:300])
             for i, m in enumerate(raw)]
    cfg = llm.LlmConfig(model=args.model)
    t = time.time()
    summaries, usage = llm.summarize(mails, cfg)
    rows = [{"id": i, "account": m.account, "sender": m.sender, "subject": m.subject, "status": "pending",
             "summary": s.text if s else None, "importance": s.importance if s else None,
             "category": s.category if s else None} for i, (m, s) in enumerate(zip(mails, summaries))]
    text, buttons = digest.render("preview", f"📬 <b>{datetime.now():%d.%m %H:%M}</b>", rows)
    print(text)
    for row in buttons:
        print("  [" + "] [".join(label for label, _ in row) + "]")
    print(f"({len(mails)} mails, {time.time() - t:.1f} s)")
    one = {"cost_usd": usage.cost_usd, "digests": 1}
    usage_message = digest.usage_text(len(mails), usage, one, one)
    print(usage_message)
    if args.html:
        Path(args.html).write_text(preview_page(text, buttons, usage_message), encoding="utf-8")


def preview_page(text: str, buttons: list, usage_message: str) -> str:
    """The two messages laid out roughly as Telegram shows them, for a screenshot."""
    keyboard = "".join('<div class="row">' + "".join(f"<span>{html.escape(label)}</span>" for label, _ in row)
                       + "</div>" for row in buttons)
    return f"""<!DOCTYPE html><meta charset="utf-8"><style>
body{{margin:0;padding:16px;background:#0e1621;font:15px/1.35 system-ui,sans-serif;color:#f5f5f5;width:420px}}
.msg{{background:#182533;border-radius:12px;padding:8px 12px;white-space:pre-wrap;margin-bottom:6px}}
.row{{display:flex;gap:4px;margin-bottom:4px}}
.row span{{flex:1;text-align:center;background:#2b5278;border-radius:8px;padding:7px 4px;font-size:14px}}
s{{color:#8899a6}} .kb{{margin-bottom:14px}}
</style><div class="msg">{text}</div><div class="kb">{keyboard}</div>
<div class="msg">{html.escape(usage_message)}</div>"""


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
    bot = Bot(cfg)
    if days is None:
        bot.digest(manual=True)
    else:
        digest.lookback(cfg, bot.store, bot.tg, days)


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
    d.add_argument("--days", type=int, help="every mail of the last N days, also those already in a digest "
                                            "(as /digest N in the chat)")
    d.add_argument("--account", help="only this account")
    a = command("accounts", "log in to every account and count its recent mail")
    a.add_argument("--days", type=int, default=1)
    command("monitor", "print what /monitor shows in the chat")
    nt = command("notion-tools", "list the tools of the Notion MCP server (after /notion)")
    nt.add_argument("tool", nargs="?", help="print this tool's whole description and input schema")
    nc = command("notion-call", "call one Notion MCP tool and print its answer")
    nc.add_argument("tool")
    nc.add_argument("arguments", help="JSON object")
    n = command("notify", "send one message to the chat and exit")
    n.add_argument("text")
    c = sub.add_parser("chat-id", help="show chat ids that wrote to the bot")
    c.add_argument("token")
    v = sub.add_parser("preview", help="summarize a JSON file of mails and print the digest")
    v.add_argument("mails")
    v.add_argument("--model", default="haiku")
    v.add_argument("--html", help="also write the messages as an HTML page, for a screenshot")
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
    elif args.cmd == "monitor":
        print(re.sub(r"</?[a-z]+>", "", html.unescape(Bot(cfg).monitor_text())))
    elif args.cmd in ("notion-tools", "notion-call"):
        with NotionMcp(NotionAuth(cfg.data_dir / "notion-oauth.json")) as mcp:
            if args.cmd == "notion-call":
                print(mcp.call(args.tool, json.loads(args.arguments)))
            elif args.tool:
                t = next((t for t in mcp.tools() if t["name"] == args.tool), None)
                if t is None:
                    raise SystemExit(f"no tool {args.tool}")
                print(t.get("description", ""))
                print(json.dumps(t.get("inputSchema", {}), indent=2, ensure_ascii=False))
            else:
                for t in mcp.tools():
                    print(f"{t['name']}: {t.get('description', '').splitlines()[0][:150]}")
    elif args.cmd == "accounts":
        cmd_accounts(cfg, args.days)


if __name__ == "__main__":
    main()
