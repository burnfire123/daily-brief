import html
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from . import llm
from .config import Config
from .sources.mail import Mail, MailSource
from .store import Store
from .telegram import Telegram

log = logging.getLogger(__name__)

CATEGORY_LABELS = {
    "personal": "Personal", "financiar": "Financiar", "facturi": "Facturi",
    "cumparaturi": "Cumpărături", "autoritati": "Autorități", "sanatate": "Sănătate",
    "tehnic": "Tehnic", "social": "Social", "reclama": "Reclamă", "spam_phishing": "Spam/phishing",
}
LOW_IMPORTANCE = 1


@dataclass
class Entry:
    item_id: int
    mail: Mail
    summary: llm.Summary | None

    @property
    def importance(self) -> int:
        return self.summary.importance if self.summary else 3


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


def run(cfg: Config, store: Store, tg: Telegram) -> None:
    found, errors = collect(cfg, store)
    mails = [m for _, _, _, fresh in found for m in fresh]
    try:
        summaries = llm.summarize(mails, cfg.llm) if mails else []
    except Exception as e:
        # Mailbox state is not advanced, so the same mails come back next time.
        log.exception("summarizing failed")
        tg.send(f"⚠️ Digestul nu s-a putut face: {html.escape(str(e))[:500]}")
        return

    entries = [Entry(store.add_item(m, s), m, s) for m, s in zip(mails, summaries)]
    for account, validity, highest, _ in found:
        store.set_mailbox_state(account, validity, highest)
    send(cfg, store, tg, entries, errors)


def send(cfg: Config, store: Store, tg: Telegram, entries: list[Entry], errors: list[str]) -> None:
    now = datetime.now(ZoneInfo(cfg.timezone))
    for text, buttons, group, ids in render(entries, errors, now):
        tg.send(text, buttons)
        if group:
            store.set_group(ids, group)


def render(entries: list[Entry], errors: list[str], now: datetime):
    """Yield (text, buttons, group id, item ids) for each Telegram message of one digest."""
    important = sorted((e for e in entries if e.importance > LOW_IMPORTANCE),
                       key=lambda e: -e.importance)
    low = [e for e in entries if e.importance <= LOW_IMPORTANCE]

    header = f"📬 <b>Digest {now:%d.%m %H:%M}</b>: "
    if entries:
        header += f"{len(entries)} mailuri noi, {len(important)} de citit"
    else:
        header += "niciun mail nou"
    for err in errors:
        header += f"\n⚠️ {html.escape(err)[:300]}"
    yield header, None, None, []

    for e in important:
        yield item_text(e), item_buttons(e.item_id), None, [e.item_id]

    if low:
        group = uuid.uuid4().hex[:12]
        lines = [f"<b>Neimportante ({len(low)})</b>"]
        for e in low:
            label = CATEGORY_LABELS.get(e.summary.category, "") if e.summary else ""
            lines.append(f"• {html.escape(e.mail.sender)}: {html.escape(e.mail.subject)}"
                         + (f" <i>({label})</i>" if label else ""))
        buttons = [[(f"🗑 Șterge toate ({len(low)})", f"dg:{group}"), ("✓ Păstrează", f"kg:{group}")]]
        yield "\n".join(lines)[:4000], buttons, group, [e.item_id for e in low]


def item_text(e: Entry) -> str:
    s = e.summary
    return format_item(s.importance if s else None, s.category if s else None, s.text if s else None,
                       e.mail.sender, e.mail.account, e.mail.subject)


def format_item(importance, category, summary, sender, account, subject) -> str:
    if summary:
        head = f"<b>{importance}/5 · {CATEGORY_LABELS.get(category, category)}</b>"
    else:
        head = "<b>Fără rezumat</b>"
    meta = f"<i>{html.escape(sender)}</i> · {html.escape(account)}\n{html.escape(subject)}"
    return "\n".join(p for p in (head, meta, html.escape(summary or "")) if p)[:4000]


def item_buttons(item_id: int):
    return [[("🗑 Șterge", f"d:{item_id}"), ("✓ Păstrează", f"k:{item_id}")]]
