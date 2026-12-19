import html
import logging
import uuid
from collections import Counter
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from . import llm
from .config import Config
from .sources.mail import Mail, MailSource
from .sources.notion import NotionAuth, NotionMcp, Todo, open_todos
from .store import Store
from .telegram import Telegram

log = logging.getLogger(__name__)

CATEGORY_LABELS = {
    "personal": "Personal", "financiar": "Financiar", "facturi": "Facturi",
    "cumparaturi": "Cumpărături", "autoritati": "Autorități", "sanatate": "Sănătate",
    "tehnic": "Tehnic", "social": "Social", "reclama": "Reclamă", "spam_phishing": "Spam/phishing",
}
LOW_IMPORTANCE = 1
TODOS_SHOWN = 10


def collect(cfg: Config, store: Store) -> tuple[list[tuple[str, int, int, list[Mail]]], list[str]]:
    """New mails per account, with the mailbox state to save once they are stored."""
    found, errors = [], []
    for account in cfg.accounts:
        last_validity, last_uid = store.mailbox_state(account.name)
        try:
            with MailSource(account) as src:
                validity, highest, mails = src.fetch_new(last_validity, last_uid,
                                                         cfg.first_run_days, cfg.body_chars)
        except Exception as e:
            log.exception("fetching %s failed", account.name)
            errors.append(f"{account.name}: {e}")
            continue
        fresh = [m for m in mails if not store.known(m.key)]
        found.append((account.name, validity, highest, fresh))
    return found, errors


def run(cfg: Config, store: Store, tg: Telegram, manual: bool = False) -> None:
    found, errors = collect(cfg, store)
    mails = [m for _, _, _, fresh in found for m in fresh]
    try:
        summaries, usage = llm.summarize(mails, cfg.llm) if mails else ([], None)
    except Exception as e:
        # Mailbox state is not advanced, so the same mails come back next time.
        log.exception("summarizing failed")
        tg.send(f"⚠️ Digestul nu s-a putut face: {html.escape(str(e))[:500]}")
        return

    ids = [store.add_item(m, s) for m, s in zip(mails, summaries)]
    for account, validity, highest, _ in found:
        store.set_mailbox_state(account, validity, highest)
    if not ids and not errors and not manual:
        return
    _send(cfg, store, tg, ids, errors, usage, len(mails))


def lookback(cfg: Config, store: Store, tg: Telegram, days: int) -> None:
    """Every mail still in the inboxes from the last `days` days, also those an earlier digest
    showed. Only mails never summarized go to the model; the saved positions stay as they are."""
    mails, errors = [], []
    for account in cfg.accounts:
        try:
            with MailSource(account) as src:
                mails += src.fetch_new(None, None, days, cfg.body_chars)[2]
        except Exception as e:
            log.exception("fetching %s failed", account.name)
            errors.append(f"{account.name}: {e}")
    new = [m for m in mails if not store.known(m.key)]
    try:
        summaries, usage = llm.summarize(new, cfg.llm) if new else ([], None)
    except Exception as e:
        log.exception("summarizing failed")
        tg.send(f"⚠️ Digestul nu s-a putut face: {html.escape(str(e))[:500]}")
        return
    for m, s in zip(new, summaries):
        store.add_item(m, s)
    ids = []
    for m in mails:
        row = store.item_by_key(m.key)
        if row["status"] == "kept":
            # Kept in an earlier digest; here it gets its delete button again.
            store.set_status(row["id"], "pending")
        ids.append(row["id"])
    _send(cfg, store, tg, ids, errors, usage, len(new), f"ultimele {days} zile")


def _send(cfg, store, tg, ids, errors, usage, summarized: int, title: str = "") -> None:
    group = uuid.uuid4().hex[:12]
    store.set_group(ids, group)
    now = datetime.now(ZoneInfo(cfg.timezone))
    header = f"📬 <b>{now:%d.%m %H:%M}</b>" + (f" · {title}" if title else "")
    footer, notion_error = todos_block(cfg, now.date())
    for err in errors + ([notion_error] if notion_error else []):
        header += f"\n⚠️ {html.escape(err)[:300]}"
    store.add_digest(group, header, footer)
    tg.send(*render(group, header, store.group_items(group), footer=footer))
    if usage:
        store.add_usage(group, summarized, usage)
        tg.send(usage_text(summarized, usage, store.usage_total(month_start(now)), store.usage_total()))


def read_todos(cfg: Config) -> tuple[list[Todo] | None, str | None]:
    """The open Notion to-dos, or None without a to-do database in the config or a /notion
    sign-in; and an error if reading them failed."""
    auth = NotionAuth(cfg.data_dir / "notion-oauth.json")
    if not cfg.notion_todo or not auth.signed_in:
        return None, None
    try:
        with NotionMcp(auth) as mcp:
            return open_todos(mcp, cfg.notion_todo), None
    except Exception as e:
        log.exception("reading the Notion to-dos failed")
        return None, f"Notion: {e}"


def todos_block(cfg: Config, today: date) -> tuple[str, str | None]:
    """The open to-dos for the end of the digest, and an error to show in its header."""
    todos, error = read_todos(cfg)
    return render_todos(todos or [], today), error


def render_todos(todos: list[Todo], today: date) -> str:
    if not todos:
        return ""
    lines = [f"📝 <b>To-do</b> ({len(todos)})"]
    for t in todos[:TODOS_SHOWN]:
        name = t.name if len(t.name) <= 90 else t.name[:89] + "…"
        line = f'• <a href="{html.escape(t.url)}">{html.escape(name)}</a>'
        if t.status == "In progress":
            line += " · în lucru"
        if t.due:
            due = date.fromisoformat(t.due[:10])
            line += f" · {'❗' if due <= today else ''}{due:%d.%m}"
        lines.append(line)
    if len(todos) > TODOS_SHOWN:
        lines.append(f"+{len(todos) - TODOS_SHOWN} în Notion")
    return "\n".join(lines)


def month_start(now: datetime) -> str:
    """The first of now's month, in the UTC form the store's timestamps use."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return f"{start:%Y-%m-%d %H:%M:%S}"


def usage_text(mails: int, u: llm.Usage, month, total) -> str:
    """The model's consumption for one digest, sent after it. The price is what the API would
    charge for the same tokens; the subscription bills nothing extra."""
    minutes, seconds = divmod(round(u.seconds), 60)
    took = f"{minutes} min {seconds} s" if minutes else f"{seconds} s"
    return (f"📊 {mails} {'mail' if mails == 1 else 'mailuri'}, {u.calls} "
            f"{'apel' if u.calls == 1 else 'apeluri'} Haiku, {took}\n"
            f"Tokeni: {_k(u.input_tokens + u.cache_read_tokens + u.cache_write_tokens)} intrare "
            f"({_k(u.cache_read_tokens)} din cache), {_k(u.output_tokens)} ieșire\n"
            f"Preț API: {usd(u.cost_usd)}, inclus în abonament\n"
            f"Luna asta: {usd(month['cost_usd'])} în {_digests(month['digests'])} · "
            f"De la început: {usd(total['cost_usd'])} în {_digests(total['digests'])}")


def _digests(n: int) -> str:
    return "1 digest" if n == 1 else f"{n} digesturi"


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k".replace(".", ",") if n >= 1000 else str(n)


def usd(x: float) -> str:
    return f"{x:.3f} $".replace(".", ",")


def render(group: str, header: str, rows, show_low: bool = False, footer: str = "") -> tuple[str, list]:
    """The digest as one Telegram message, rebuilt from the store after every button press."""
    important = _by_account([r for r in rows if _importance(r) > LOW_IMPORTANCE])
    low = _by_account([r for r in rows if _importance(r) <= LOW_IMPORTANCE])
    # With mail from more than one account, each account's mails sit under its name.
    titled = len({r["account"] for r in rows}) > 1

    lines = [header]
    if not rows:
        lines.append("Niciun mail nou.")
    item_buttons = []
    for n, r in enumerate(important, 1):
        if titled and (n == 1 or important[n - 2]["account"] != r["account"]):
            lines.append(_account_title(r))
        mark = "❗" if _importance(r) >= 5 else ""
        line = f"{n}. {mark}{_line(r)}"
        if r["status"] == "deleted":
            line = f"<s>{line}</s>"
        elif r["status"] == "pending":
            item_buttons.append((f"🗑 {n}", f"d:{group}:{r['id']}"))
        lines.append(line)

    # Telegram allows 100 buttons per message; the rest of the keyboard needs at most 3.
    buttons = [item_buttons[i:i + 5] for i in range(0, min(len(item_buttons), 95), 5)]
    if low:
        counts = Counter(CATEGORY_LABELS.get(r["category"], "altele").lower() for r in low)
        line = html.escape(f"+{len(low)} neimportante: "
                           + ", ".join(f"{c} {k}" for k, c in counts.most_common()))
        lines.append(f"<s>{line}</s>" if all(r["status"] == "deleted" for r in low) else line)
        if show_low:
            for i, r in enumerate(low):
                if titled and (i == 0 or low[i - 1]["account"] != r["account"]):
                    lines.append(_account_title(r))
                line = f"· {_line(r)}"
                lines.append(f"<s>{line}</s>" if r["status"] == "deleted" else line)
        low_row = [("🙈 Ascunde" if show_low else "👀 Arată-le", f"sl:{group}")]
        pending_low = [r for r in low if r["status"] == "pending"]
        if pending_low:
            low_row.append((f"🗑 Neimportante ({len(pending_low)})", f"dl:{group}"))
        buttons.append(low_row)
    if any(r["status"] == "pending" for r in rows):
        buttons.append([("✓ Păstrează restul", f"ok:{group}")])

    text = "\n".join(lines)
    room = 4000 - (len(footer) + 2 if footer else 0)
    if len(text) > room:
        text = text[:room - 10] + "\n…"
    if footer:
        text += "\n\n" + footer
    return text, buttons


def _by_account(rows) -> list:
    """Most important first, keeping each account's mails together; the account with the most
    important mail comes first."""
    top = {}
    for r in rows:
        top[r["account"]] = min(top.get(r["account"], (0, 0)), (-_importance(r), r["id"]))
    return sorted(rows, key=lambda r: (top[r["account"]], -_importance(r), r["id"]))


def _account_title(r) -> str:
    return f"📥 <i>{html.escape(r['account'])}</i>"


def _line(r) -> str:
    name = short_sender(r["sender"])
    return f"<b>{html.escape(name)}</b>: {html.escape(drop_name(r['summary'] or r['subject'], name))}"


def short_sender(sender: str) -> str:
    name = sender.split(" <")[0].strip().strip('"')
    return name[:30] or sender


def drop_name(text: str, name: str) -> str:
    """The model sometimes starts the summary with the sender, which the line already shows."""
    for prefix in (name, name.split()[0] if name.split() else ""):
        if prefix and text.lower().startswith(prefix.lower()) and text[len(prefix):][:1] in (":", " "):
            rest = text[len(prefix):].lstrip(": ")
            return rest[:1].upper() + rest[1:] if rest else text
    return text


def _importance(row) -> int:
    return row["importance"] if row["importance"] is not None else 3
