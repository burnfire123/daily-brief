import json
import os
import re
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


SCHEMA = json.loads((Path(__file__).parent / "config.schema.json").read_text())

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
        raise ConfigError(f"mail account {name}: set host, or provider to one of {', '.join(PROVIDERS)}")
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
            raise ConfigError(f"environment variable {env_name} is not set")
        return value
    if key in table:
        return str(table[key])
    raise ConfigError(f"missing {key} or {key}_env")


class ConfigError(ValueError):
    pass


def validate(value, schema: dict = SCHEMA, where: str = "config") -> list[str]:
    """Check against config.schema.json, using only the keywords that file uses."""
    types = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}
    t = schema.get("type")
    if t and (not isinstance(value, types[t]) or (t == "integer" and isinstance(value, bool))):
        return [f"{where}: must be {t}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{where}: must be one of {', '.join(map(str, schema['enum']))}"]
    errors = []
    if isinstance(value, str) and "pattern" in schema and not re.search(schema["pattern"], value):
        errors.append(f"{where}: {value!r} does not match {schema['pattern']}")
    if isinstance(value, int):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            errors.append(f"{where}: {value} is out of range")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{where}: {key} is missing")
        if "anyOf" in schema and not any(all(k in value for k in alt["required"]) for alt in schema["anyOf"]):
            errors.append(f"{where}: needs " + " or ".join(alt["required"][0] for alt in schema["anyOf"]))
        props = schema.get("properties", {})
        for key, item in value.items():
            if key in props:
                errors += validate(item, props[key], f"{where}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{where}: unknown key {key}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errors += validate(item, schema["items"], f"{where}[{i}]")
    return errors


def load(path: str | Path) -> Config:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: not valid JSON, line {e.lineno} column {e.colno}: {e.msg}") from None
    errors = validate(raw)
    if errors:
        raise ConfigError(f"{path}:\n  " + "\n  ".join(errors))

    tg = raw.get("telegram", {})
    accounts = [_mail_account(a) for a in raw.get("mail", []) if a.get("enabled", True)]
    names = [a.name for a in accounts]
    if len(set(names)) != len(names):
        raise ConfigError("every mail account needs its own name: it keys the saved mailbox state")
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
