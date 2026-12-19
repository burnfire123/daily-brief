import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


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
    oauth_token: str | None = None  # from `claude setup-token`; without it, the machine's own login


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
    notion_todo: str | None = None  # collection:// URL of the to-do database
    data_dir: Path = Path("data")
    path: Path | None = None  # the file it was loaded from


SCHEMA = json.loads((Path(__file__).parent / "config.schema.json").read_text())

# IMAP hosts for `provider`, so an account needs only name, provider and user.
PROVIDERS = {
    "gmail": "imap.gmail.com",  # also Google Workspace
    "yahoo": "imap.mail.yahoo.com",
    "mailbox.org": "imap.mailbox.org",
    "outlook": "outlook.office365.com",
    "icloud": "imap.mail.me.com",
}


def _mail_account(a: dict) -> MailAccount:
    return MailAccount(
        name=a["name"],
        host=a.get("host") or PROVIDERS[a["provider"]],
        user=a["user"],
        password=a["password"],
        port=a.get("port", 993),
        folder=a.get("folder", "INBOX"),
        trash_folder=a.get("trash_folder"),
    )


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
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from None
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: not valid JSON, line {e.lineno} column {e.colno}: {e.msg}") from None
    errors = validate(raw)
    if errors:
        raise ConfigError(f"{path}:\n  " + "\n  ".join(errors))

    tg = raw["telegram"]
    names = [a["name"] for a in raw["mail"]]
    if len(set(names)) != len(names):
        raise ConfigError(f"{path}: every mail account needs its own name, it keys the saved mailbox state")
    accounts = [_mail_account(a) for a in raw["mail"] if a.get("enabled", True)]
    digest = raw.get("digest", {})
    try:
        ZoneInfo(digest.get("timezone", "Europe/Berlin"))
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"{path}: config.digest.timezone: unknown time zone") from None
    llm = LlmConfig(**raw.get("llm", {}))
    return Config(
        telegram_token=tg["token"],
        telegram_chat_id=tg["chat_id"],
        accounts=accounts,
        llm=llm,
        digest_times=list(digest.get("times", [])),
        timezone=digest.get("timezone", "Europe/Berlin"),
        first_run_days=digest.get("first_run_days", 3),
        body_chars=digest.get("body_chars", 300),
        notion_todo=raw.get("notion", {}).get("todo"),
        data_dir=Path(raw.get("data_dir", "data")),
        path=Path(path),
    )


def set_digest_times(path: str | Path, times: list[str]) -> None:
    """Write new digest times into the config file, leaving the rest of its text as it is.
    The bot notices the change and loads the file again."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    raw = json.loads(text)
    raw.setdefault("digest", {})["times"] = times
    errors = validate(raw)
    if errors:
        raise ConfigError("\n".join(errors))
    new = re.sub(r'("times"\s*:\s*)\[[^\]]*\]', lambda m: m.group(1) + json.dumps(times), text, count=1)
    if json.loads(new) != raw:
        new = json.dumps(raw, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, path)
