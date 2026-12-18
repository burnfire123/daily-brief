# daily-brief

A personal daily brief on Telegram. It reads new mail from several IMAP accounts, has Claude summarize each mail in a few words, and sends the digest to a Telegram bot as one message: one numbered line per mail, a 🗑 button per number, one button that lists the unimportant mail (spam, ads) on demand, one to delete all of it and one to keep the rest. Pressing a button edits the same message. A scheduled digest with no new mail sends nothing. Delete moves the mail to the account's Trash over IMAP, never deletes it for good.

Planned next sources: calendars (secret iCal URLs), open work to-dos from Notion, absences from absence.io.

## How it works

- **Mail:** IMAP over TLS with app passwords. Mail is fetched with `BODY.PEEK`, so nothing is marked as read. The last seen UID per account is kept in SQLite; the first run looks back `first_run_days`.
- **Model:** one `claude -p --model haiku` call per digest, with no tools, a short system prompt instead of Claude Code's default one, and a JSON schema for the output. The model only sees sender, subject and the first 300 characters of each mail. It cannot act on the mailboxes; only the buttons can.
- **Auth for the model:** the Claude subscription, through a long-lived token from `claude setup-token` in `CLAUDE_CODE_OAUTH_TOKEN`. No API key, no extra cost.
- **Telegram:** long polling, so no public port is needed. The bot answers only the chat in `TELEGRAM_CHAT_ID`.
- **Schedule:** digests at the times in `[digest].times`, plus `/digest` in the chat at any time.

If summarizing fails, the mailbox state is not advanced, so the same mail is picked up by the next digest.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and note its token. Write any message to the bot, then get your chat id:
   ```sh
   PYTHONPATH=src python3 -m daily_brief chat-id <bot token>
   ```
2. App passwords: Gmail (Google Account, Security, App passwords; needs 2FA; a Google Workspace admin may have turned IMAP or app passwords off) and Yahoo (Account security, External connections, Create app password). mailbox.org uses the normal password.
3. Subscription token, on any machine with a browser:
   ```sh
   claude setup-token
   ```
4. Copy `config.example.json` to `config.json` and `.env.example` to `.env`, fill both in, then `chmod 600 .env` and `mkdir data` (so the folder belongs to you, not to root).
   Every entry in `mail` is one account, so a second Gmail is one more line. `provider` fills in the IMAP host, and the password is read from `MAIL_PASSWORD_<NAME>` in `.env` (the name in capitals, anything but letters and digits as `_`: `Gmail muncă` reads `MAIL_PASSWORD_GMAIL_MUNCA`). `config.schema.json` describes every key; editors that read `$schema` (VS Code, JetBrains) check the file as you type. Before restarting, check it with `docker compose run --rm daily-brief python3 -m daily_brief check --config /config/config.json`, which reports each error with its path, for example `config.mail[1].provider: must be one of ...`, and needs no network. `"enabled": false` skips an account, for example while its password is missing. Restart the bot after changing either file. Names must stay the same afterwards, because they key the saved mailbox state.
5. Start it:
   ```sh
   docker compose up -d --build
   docker compose logs -f
   ```

The image pins Claude Code 2.1.112, the last release that runs on Node. Later releases are native binaries that need a CPU with AVX. On a CPU with AVX, pass a newer version with `--build-arg CLAUDE_CODE_VERSION=...`. The container uses the host network, because Docker's bridge DNS failed on the home server.

## Try the model without mail or Telegram

```sh
PYTHONPATH=src python3 -m daily_brief preview examples/sample-mails.json
```

This uses the `claude` login of the current machine and prints the digest as it would appear in Telegram.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
```
