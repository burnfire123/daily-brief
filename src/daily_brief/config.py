import os
import tomllib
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
    first_run_days: int = 1
    body_chars: int = 300
    data_dir: Path = Path("data")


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
    accounts = [
        MailAccount(
            name=a["name"],
            host=a["host"],
            user=a["user"],
            password=_secret(a, "password"),
            port=int(a.get("port", 993)),
            folder=a.get("folder", "INBOX"),
            trash_folder=a.get("trash_folder"),
        )
        for a in raw.get("mail", [])
    ]
    llm = LlmConfig(**raw.get("llm", {}))
    digest = raw.get("digest", {})
    return Config(
        telegram_token=_secret(tg, "token"),
        telegram_chat_id=int(_secret(tg, "chat_id")),
        accounts=accounts,
        llm=llm,
        digest_times=list(digest.get("times", [])),
        timezone=digest.get("timezone", "Europe/Berlin"),
        first_run_days=int(digest.get("first_run_days", 1)),
        body_chars=int(digest.get("body_chars", 300)),
        data_dir=Path(raw.get("data_dir", "data")),
    )
