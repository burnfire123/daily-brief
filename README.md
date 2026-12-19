# daily-brief

A personal daily brief on Telegram. It reads new mail from several IMAP accounts, has Claude summarize each mail in a few words, and sends the digest to a Telegram bot as one message: one numbered line per mail, a 🗑 button per number, one button that lists the unimportant mail (spam, ads) on demand, one to delete all of it and one to keep the rest. Pressing a button edits the same message. A scheduled digest with no new mail sends nothing. Delete moves the mail to the account's Trash over IMAP, never deletes it for good.

![A digest made from the 14 test mails in examples/sample-mails.json](docs/digest-preview.png)

The picture is `preview --html` on the test mails, a real Haiku run laid out as Telegram shows it.

Under the mail, the digest lists the open to-dos of a Notion to-do database (Notion's "To-do list" template: Task name, Status, Due date), each linking to its page, those in progress first, then by due date. Notion is reached through its hosted MCP server with OAuth, since the work workspace allows no integration token: `/notion` in the chat signs in, and `notion.todo` in the config names the database's data source (`collection://...`). Without either, the digest has no to-do part. `daily-brief notion-tools` and `notion-call` try the server's tools. The tokens live in `data/notion-oauth.json`.

Planned next sources: calendars (secret iCal URLs), absences from absence.io.

## Flow

1. **Trigger.** A digest starts at the times in `digest.times` (changeable from the chat with `/ore`), on `/digest`, or on `/digest N` for the last N days.
2. **Collect.** For every enabled account the bot logs in over IMAP and asks for the UIDs above the last one it saw (the first time: the last `first_run_days` days). Each mail is read with `BODY.PEEK`, so it stays unread, and cut to sender, subject and the first `body_chars` characters. Mails already stored are skipped. `/digest N` instead takes every mail of the last N days still in the inbox and reuses the stored summaries.
3. **Summarize.** All new mails go to Claude Haiku in batches of `batch_size`, through `claude -p` on the subscription, with no tools, no thinking and a JSON schema: per mail a category, an importance from 1 to 5 and a summary of at most 8 words. If this fails, the saved positions are not advanced and the next digest tries the same mails again.
4. **Store.** Mails and summaries go into SQLite (`data/daily-brief.sqlite`) with status `pending`, and the positions per account move forward. The digest gets an id, and a table records which mails it shows.
5. **Send.** One Telegram message: important mails numbered by importance and grouped by account, unimportant ones (importance 1, mostly spam and ads) as one counted line, then the open Notion to-dos (read at sending time and kept with the digest, so button presses do not read Notion again). Then a second message with the model's tokens, time and API-equivalent price.
6. **Buttons.** 🗑 n moves mail n to the account's Trash over IMAP and marks it `deleted`; 🗑 Neimportante does that for all unimportant ones; 👀 lists them; ✓ marks the rest `kept`. After each press the message is rebuilt from the database and edited in place.
7. **Config.** `config/config.json` is checked when the bot starts and whenever the file changes; the bot then restarts its loop with the new settings, or reports the errors in the chat and waits for a fixed file.
8. **Deploy.** A push to `main` runs the tests and the image build; when they pass, CI pushes the image to a private registry (Amazon ECR), and the server pulls it within 5 minutes and restarts the container.

## How it works

- **Mail:** IMAP over TLS with app passwords. Mail is fetched with `BODY.PEEK`, so nothing is marked as read. The last seen UID per account is kept in SQLite; the first run looks back `first_run_days`.
- **Model:** one `claude -p --model haiku` call per digest, with no tools, a short system prompt instead of Claude Code's default one, and a JSON schema for the output. The model only sees sender, subject and the first 300 characters of each mail. It cannot act on the mailboxes; only the buttons can.
- **Auth for the model:** the Claude subscription, through a long-lived token from `claude setup-token` in `llm.oauth_token`. No API key, no extra cost.
- **Telegram:** long polling, so no public port is needed. The bot answers only the chat in `telegram.chat_id`.
- **Schedule:** digests at the times in `digest.times`, plus `/digest` in the chat at any time.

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
4. Copy `config/config.example.json` to `config/config.json` (git ignores it), fill it in, then `chmod 600 config/config.json` and `mkdir data` (so the folder belongs to you, not to root). `config/config.json` is the only configuration, secrets included. The container mounts the `config` folder writable, because `/ore` in the chat writes the digest times into it.
   Every entry in `mail` is one account, so a second Gmail is one more line. `provider` fills in the IMAP host; for another server, set `host` (and `port`, if not 993). `"enabled": false` skips an account. Names must stay the same once set, because they key the saved mailbox state.

   `src/daily_brief/config.schema.json` describes every key, and editors that read `$schema` (VS Code, JetBrains) check the file as you type. The bot checks it at startup too. It also watches the file: a change takes effect within a minute, without a restart. If the new file is wrong, the bot sends the errors to the chat, each with its place (for example `config.mail[1].provider: must be one of ...`), and waits until the file is fixed.
5. Start it:
   ```sh
   docker build --network host -t daily-brief:deployed .
   docker compose -f deploy/compose.yaml --project-directory . up -d
   docker compose -f deploy/compose.yaml --project-directory . logs -f
   ```
   The home server runs the image CI builds instead (see CI/CD).

The image pins Claude Code 2.1.112, the last release that runs on Node. Later releases are native binaries that need a CPU with AVX. On a CPU with AVX, pass a newer version with `--build-arg CLAUDE_CODE_VERSION=...`. The container uses the host network, because Docker's bridge DNS failed on the home server.

## Helper commands

The image has a `daily-brief` command; run it in the running container:

```sh
docker compose exec daily-brief daily-brief accounts --days 14   # log in to every account, count recent mail
docker compose exec daily-brief daily-brief digest --days 14     # every mail of the last 14 days, also those already shown
docker compose exec daily-brief daily-brief monitor              # version, account logins, consumption
docker compose exec daily-brief daily-brief digest --account "Gmail muncă" --days 3
docker compose exec daily-brief daily-brief notify "test"
```

On the old home server the command is `docker-compose`, run in `~/daily-brief`.

In the chat: `/digest`, `/digest 7` (the last 7 days, also mail already shown), `/ore 07:30 19:00` (the digest times; `/ore off` stops them), `/monitor` and `/help`. After a digest that called the model, a second message shows its tokens, time and API-equivalent price with the month's and all-time totals; the subscription covers it, nothing is billed.

## Try the model without mail or Telegram

```sh
PYTHONPATH=src python3 -m daily_brief preview examples/sample-mails.json
```

This uses the `claude` login of the current machine and prints the digest as it would appear in Telegram; `--html page.html` also writes it as a page, for a screenshot. The test mails are made up.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
```

## CI/CD

`.github/workflows/ci.yml` runs the tests (on Python 3.11, as in the image) and builds the image on every pull request and push. On `main`, once both pass, it pushes the image to Amazon ECR as `release` and as the commit's hash. It signs in to AWS with GitHub's OIDC token and a role that may only push to that repository; no AWS key is stored in GitHub. The registry keeps the last 5 images. Layers come from the GitHub Actions cache, so a version that only changes the code adds a few KB, and the registry costs about 2 cents a month.

The server pulls; GitHub never connects to it, and there is no clone of the repository there. `~/daily-brief` holds `update.sh`, `compose.yaml`, `image` (the registry URL), `config/` and `data/`. Cron runs `update.sh` every 5 minutes. It runs `docker pull`, which only compares the manifest's hash when nothing changed. When there is a new image, the script copies the next `compose.yaml` and `update.sh` out of it, restarts the container on it and reports the result in the chat. If the new container does not stay up for 20 seconds, the old image runs again and the new one is skipped until CI pushes another. The server signs in to ECR with an access key of an IAM user that may only pull from that repository, through Docker's ECR credential helper.

`infra/` is the Terraform for the registry, the CI role and the server's user, with its state in its own S3 bucket. `infra/terraform.tfvars` (git-ignored) sets `account_id`, so no account ID is in this repository; CI gets it from the `AWS_ACCOUNT_ID` secret.

```sh
# infra, from a machine with the AWS profile `personal`
cd infra && eval "$(aws configure export-credentials --profile personal --format env)"
terraform init && terraform apply

# the server's key, written straight to the server, never shown
aws iam create-access-key --user-name daily-brief-server --profile personal \
  --query '[AccessKey.AccessKeyId,AccessKey.SecretAccessKey]' --output text \
  | ssh server 'read id secret; mkdir -p ~/.aws; umask 077; printf "[default]\naws_access_key_id = %s\naws_secret_access_key = %s\n" "$id" "$secret" > ~/.aws/credentials'

# on the server, once: the credential helper without root, from the Debian package
cd /tmp && apt-get download amazon-ecr-credential-helper && dpkg-deb -x amazon-ecr-credential-helper_*.deb ecr \
  && mkdir -p ~/.local/bin && cp ecr/usr/bin/docker-credential-ecr-login ~/.local/bin/
# ~/.docker/config.json: {"credHelpers": {"<registry host>": "ecr-login"}}
mkdir -p ~/daily-brief && cd ~/daily-brief && echo "<terraform output image>" > image
# first run: copy deploy/update.sh here, then it keeps itself current
(crontab -l; echo '*/5 * * * * $HOME/daily-brief/update.sh >>$HOME/daily-brief/data/cron.log 2>&1') | crontab -
```

## For AI agents

`AGENTS.md` holds the rules and commands; `CLAUDE.md` points to it.
