import email
import email.policy
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parseaddr
from html.parser import HTMLParser

from ..config import MailAccount

PARTIAL_FETCH_BYTES = 200_000


@dataclass
class Mail:
    account: str
    uidvalidity: int
    uid: int
    message_id: str
    sender: str
    subject: str
    body: str

    @property
    def key(self) -> str:
        return f"{self.account}:{self.uidvalidity}:{self.uid}"


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    return " ".join(parser.parts)


def body_text(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, ValueError):
        payload = part.get_payload(decode=True) or b""
        text = payload.decode("utf-8", errors="replace")
    if part.get_content_subtype() == "html":
        text = html_to_text(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_message(raw: bytes, account: str, uidvalidity: int, uid: int, body_chars: int) -> Mail:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    sender = f"{name} <{addr}>" if name else addr
    return Mail(
        account=account,
        uidvalidity=uidvalidity,
        uid=uid,
        message_id=str(msg.get("Message-ID", "")).strip(),
        sender=sender,
        subject=str(msg.get("Subject", "")).strip(),
        body=body_text(msg)[:body_chars],
    )


def _check(result: tuple, what: str):
    status, data = result
    if status != "OK":
        raise imaplib.IMAP4.error(f"{what} failed: {data!r}")
    return data


class MailSource:
    def __init__(self, account: MailAccount):
        self.account = account
        self.imap: imaplib.IMAP4_SSL | None = None

    def __enter__(self):
        self.imap = imaplib.IMAP4_SSL(self.account.host, self.account.port, timeout=60)
        self.imap.login(self.account.user, self.account.password)
        return self

    def __exit__(self, *exc):
        try:
            self.imap.logout()
        except Exception:
            pass

    def _select(self, folder: str, readonly: bool) -> tuple[int, int | None]:
        _check(self.imap.select(_quote(folder), readonly=readonly), f"SELECT {folder}")
        uidvalidity = int(self.imap.response("UIDVALIDITY")[1][0])
        uidnext = self.imap.response("UIDNEXT")[1][0]
        return uidvalidity, int(uidnext) if uidnext else None

    def fetch_new(self, last_uidvalidity: int | None, last_uid: int | None,
                  first_run_days: int, body_chars: int) -> tuple[int, int, list[Mail]]:
        """Return (uidvalidity, highest uid seen, new mails) without marking anything as read."""
        uidvalidity, uidnext = self._select(self.account.folder, readonly=True)
        incremental = last_uidvalidity == uidvalidity and last_uid is not None
        if incremental:
            data = _check(self.imap.uid("SEARCH", None, f"UID {last_uid + 1}:*"), "SEARCH")
            # "UID n:*" always matches the highest UID, even when it is below n.
            uids = sorted(u for u in map(int, data[0].split()) if u > last_uid)
            highest = max(uids, default=last_uid)
        else:
            since = (datetime.now(timezone.utc) - timedelta(days=first_run_days)).strftime("%d-%b-%Y")
            data = _check(self.imap.uid("SEARCH", None, f"SINCE {since}"), "SEARCH")
            uids = sorted(map(int, data[0].split()))
            # Older mail outside the first-run window must never come back as "new".
            highest = max(uids + [uidnext - 1 if uidnext else 0])

        mails = []
        for uid in uids:
            data = _check(self.imap.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{PARTIAL_FETCH_BYTES}>)"),
                          f"FETCH {uid}")
            raw = next((part[1] for part in data if isinstance(part, tuple)), None)
            if raw:
                mails.append(parse_message(raw, self.account.name, uidvalidity, uid, body_chars))
        return uidvalidity, highest, mails

    def count_since(self, days: int) -> int:
        self._select(self.account.folder, readonly=True)
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        return len(_check(self.imap.uid("SEARCH", None, f"SINCE {since}"), "SEARCH")[0].split())

    def trash_folder(self) -> str:
        if self.account.trash_folder:
            return self.account.trash_folder
        data = _check(self.imap.list(), "LIST")
        for line in data:
            text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else str(line)
            if "\\Trash" in text:
                return _mailbox_name(text)
        raise RuntimeError(f"no \\Trash folder on {self.account.name}; set trash_folder in config")

    def move_to_trash(self, uidvalidity: int, uid: int) -> None:
        current, _ = self._select(self.account.folder, readonly=False)
        if current != uidvalidity:
            raise RuntimeError("mailbox UIDVALIDITY changed; the message can no longer be addressed")
        target = _quote(self.trash_folder())
        if "MOVE" in self.imap.capabilities:
            _check(self.imap.uid("MOVE", str(uid), target), "MOVE")
        else:
            _check(self.imap.uid("COPY", str(uid), target), "COPY")
            _check(self.imap.uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Deleted)"), "STORE")
            # A plain EXPUNGE would also remove other mails already flagged \Deleted.
            if "UIDPLUS" in self.imap.capabilities:
                _check(self.imap.uid("EXPUNGE", str(uid)), "UID EXPUNGE")


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mailbox_name(list_line: str) -> str:
    # (\HasNoChildren \Trash) "/" "[Gmail]/Trash"  or  ... "/" Trash
    m = re.match(r'\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$', list_line.strip())
    if not m:
        raise RuntimeError(f"cannot parse LIST line: {list_line}")
    name = m.group("name").strip()
    if name.startswith('"') and name.endswith('"'):
        name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    # Stays in IMAP modified UTF-7, the form commands expect.
    return name

