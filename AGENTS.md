# Working on daily-brief

A personal digest bot: it reads new mail from several IMAP accounts, has Claude Haiku summarize each mail in a few words through the owner's Claude subscription (`claude -p`), and sends one Telegram message with delete buttons. It runs in Docker on a home server. README.md explains the setup; this file lists what to keep in mind when changing it.

## Commands

| What | Command |
| --- | --- |
| Tests (stdlib unittest, Python 3.11 like the image) | `PYTHONPATH=src python3 -m unittest discover -s tests` |
| Try the model on sample mails, no IMAP or Telegram | `PYTHONPATH=src python3 -m daily_brief preview examples/sample-mails.json` |
| Build the image | `docker build -t daily-brief .` |
| Helpers inside the running container (on the server, in `~/daily-brief`) | `docker-compose exec daily-brief daily-brief <command>` |

Container commands (`daily-brief --help`): `accounts [--days N]` logs in to every account and counts its recent mail; `digest [--days N] [--account NAME]` sends a digest now, with `--days` every mail of the last N days, also those already shown; `monitor` prints what `/monitor` shows; `notify TEXT` writes to the chat; `notion-tools [TOOL]` lists the Notion MCP tools or prints one's input schema, `notion-call TOOL JSON` calls one.

Chat commands: `/digest`, `/digest N` (the same look-back), `/ore HH:MM ...` or `/ore off` (writes `digest.times`), `/monitor` (version, account logins, model consumption, database size), `/help`. They are registered as the bot's menu with `setMyCommands` at startup; a new command goes into `COMMANDS`, `on_message` and `help_text` in `app.py`.

After each digest that called the model, a second message reports its tokens, time and API-equivalent price, plus the month and all-time totals (table `usage`). The price is not billed: the subscription covers it. `claude -p` runs with `MAX_THINKING_TOKENS=0`: thinking made each batch about five times slower and four times more expensive without better summaries. When a task needs something done in the container more than once, add a command here instead of running ad hoc Python in it.

## Deploying

Merging into `main` is deploying. CI (`.github/workflows/ci.yml`) runs the tests and builds the image, then pushes it to Amazon ECR as `release` (OIDC role, no stored AWS key). The server's cron runs `update.sh` every 5 minutes: `docker pull` compares the manifest's hash, and a new image is started, kept only if it stays up, and reported in the chat. Each image carries the server's next `deploy/compose.yaml` and `deploy/update.sh`, so changes to them deploy like code. Push to `main` only what may run on the server. Nothing connects from GitHub to the server, and the server has no clone of the repository. `infra/` is the Terraform (ECR, CI role, the server's pull-only IAM user; state in its own bucket); keep AWS account IDs out of the repository (`infra/terraform.tfvars` is git-ignored, CI reads the `AWS_ACCOUNT_ID` secret).

## Rules

- Python standard library only: no third-party packages, in the app or the tests.
- Code, comments, commit messages and docs in English. Texts the bot sends to Telegram are in Romanian with full diacritics.
- `config/config.json` is the only configuration, secrets included (mode 600, git-ignored). The bot writes into it only through `config.set_digest_times` (`/ore`), which changes the `times` text alone and keeps mode 600. Never commit it, never print secrets from it, never add a second source such as environment variables or a `.env` file. Every key is described in `src/daily_brief/config.schema.json`; a new key goes there, into `config/config.example.json` and into `config.py`, and the test that validates the example must keep passing. Provider presets in `config.py` and the schema's `provider` enum must match (a test checks it).
- The bot reloads `config/config.json` when it changes and reports errors to the chat; keep it that way, so the owner can fix the config from a phone.
- Mail is fetched with `BODY.PEEK`: nothing may be marked as read. Delete means MOVE to the account's Trash, never `\Deleted` plus a full EXPUNGE, which would remove other mail too.
- The model only gets sender, subject and the first `body_chars` characters of each mail, with no tools. Only the buttons act on mailboxes.
- Account names key the saved mailbox state and stored items; renaming an account makes it start over from `first_run_days`.
- Claude Code is pinned to 2.1.112 in the Dockerfile: later releases are native binaries that need AVX, which the server CPUs lack. Don't bump it unless the target hardware changed.
- The server's Docker bridge DNS is broken, so `deploy/compose.yaml` runs the container on the host network. Keep it.
- The digest is one compact message that is edited in place after each button press (`digest.render`); keep it short, the owner asked for that. Telegram limits: 4096 characters per message, callback data 64 bytes.

## Layout

- `src/daily_brief/app.py`: bot loop, button handling, config reload (`serve`), CLI commands.
- `src/daily_brief/digest.py`: collect, summarize, store and render one digest.
- `src/daily_brief/sources/mail.py`: IMAP (fetch new, count, move to trash).
- `src/daily_brief/llm.py`: the `claude -p` call, system prompt and output schema.
- `src/daily_brief/store.py`: SQLite in `data/` (mailbox positions, items, digests and which items each shows, usage).
- `src/daily_brief/config.py` + `config.schema.json`: loading and validation.
- `src/daily_brief/sources/notion.py`: OAuth sign-in, a minimal MCP client for Notion's hosted MCP server (tokens in `data/notion-oauth.json`, runtime state like the database, not config) and `open_todos`, the digest's to-do part (`digest.todos_block`, stored in `digests.footer`). A Notion failure only adds an error line; the mail part is always sent.
- `deploy/update.sh`, `deploy/compose.yaml`: the server side of CD, shipped inside the image.
- `infra/`: Terraform for the registry and the AWS access of CI and the server.
- Planned sources (not started): calendars, absences from absence.io; each would go into `src/daily_brief/sources/`.
