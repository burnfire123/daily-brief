import os
import re
import tomllib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class MailAccount:
    name: str
    host: str
    user: str
    password: str
    port: int = 993
    folder: str = "INBOX"
    trash_folder: str | None = None


@dataclass
class LlmConfig:
    provider: str = "claude-cli"
    model: str = "haiku"
    batch_size: int = 40
    timeout_s: int = 300


@dataclass
class Config:
    telegram_token: str
    telegram_chat_id: int
    accounts: list[MailAccount]
    llm: LlmConfig = field(default_factory=LlmConfig)
    digest_times: list[str] = field(default_factory=list)
    timezone: str = "Europe/Berlin"
    first_run_days: int = 3
    body_chars: int = 300
    data_dir: Path = Path("data")


# IMAP hosts for `provider`, so an account needs only name, provider and user.
PROVIDERS = {
    "gmail": "imap.gmail.com",  # also Google Workspace
    "yahoo": "imap.mail.yahoo.com",
    "mailbox.org": "imap.mailbox.org",
    "outlook": "outlook.office365.com",
    "icloud": "imap.mail.me.com",
}


def password_env_name(account_name: str) -> str:
    """Default variable for an account's password: "Gmail muncă" reads MAIL_PASSWORD_GMAIL_MUNCA."""
    ascii_name = unicodedata.normalize("NFKD", account_name).encode("ascii", "ignore").decode()
    return "MAIL_PASSWORD_" + re.sub(r"[^A-Z0-9]+", "_", ascii_name.upper()).strip("_")


def _mail_account(a: dict) -> MailAccount:
    name = a["name"]
    host = a.get("host") or PROVIDERS.get(a.get("provider", ""))
    if not host:
        raise ValueError(f"mail account {name}: set host, or provider to one of {', '.join(PROVIDERS)}")
    if "password_env" not in a and "password" not in a:
        a = {**a, "password_env": password_env_name(name)}
    return MailAccount(
        name=name,
        host=host,
        user=a["user"],
        password=_secret(a, "password"),
        port=int(a.get("port", 993)),
        folder=a.get("folder", "INBOX"),
        trash_folder=a.get("trash_folder"),
    )


def _secret(table: dict, key: str) -> str:
    env_name = table.get(f"{key}_env")
    if env_name:
        value = os.environ.get(env_name)
        if not value:
            raise ValueError(f"environment variable {env_name} is not set")
        return value
    if key in table:
        return str(table[key])
    raise ValueError(f"missing {key} or {key}_env")


def load(path: str | Path) -> Config:
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    tg = raw.get("telegram", {})
    accounts = [_mail_account(a) for a in raw.get("mail", [])]
    names = [a.name for a in accounts]
    if len(set(names)) != len(names):
        raise ValueError("every mail account needs its own name: it keys the saved mailbox state")
    llm = LlmConfig(**raw.get("llm", {}))
    digest = raw.get("digest", {})
    return Config(
        telegram_token=_secret(tg, "token"),
        telegram_chat_id=int(_secret(tg, "chat_id")),
        accounts=accounts,
        llm=llm,
        digest_times=list(digest.get("times", [])),
        timezone=digest.get("timezone", "Europe/Berlin"),
        first_run_days=int(digest.get("first_run_days", 3)),
        body_chars=int(digest.get("body_chars", 300)),
        data_dir=Path(raw.get("data_dir", "data")),
    )
