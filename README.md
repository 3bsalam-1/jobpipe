# Jobpipe

Watches the job channels you follow, drafts a tailored email and one-page CV for the posts that fit, asks you to approve each one with a tap on Telegram, and then sends it from your Gmail. Nothing is emailed without your tap.

Sources: Telegram channels, WhatsApp channels (optional), LinkedIn / Indeed / Glassdoor alert emails, and the Wuzzuf job sitemap.

```mermaid
flowchart TD
    tg(["📢 Telegram<br/>channels"])
    wa(["💬 WhatsApp<br/>channels"])
    mail(["📧 LinkedIn, Indeed,<br/>Glassdoor alerts"])
    wz(["🌐 Wuzzuf<br/>job pages"])

    subgraph match["<b>1. Does it fit?</b>"]
        direction LR
        extract["🤖 <b>Extract</b><br/>role, company, email"] --> rules["📏 <b>Rules</b><br/>title, years, location"] --> fit["🤖 <b>Fit check</b><br/>decides for job boards,<br/>only warns for channels"]
    end

    subgraph draft["<b>2. Write the application</b>"]
        direction LR
        writer["🤖 <b>Writer</b><br/>facts from your profile"] --> checker["🛡️ <b>Checker</b><br/>rejects invented claims"] --> files["📄 <b>Email</b> and<br/>one-page <b>CV</b>"]
    end

    card{{"📱 <b>3. You decide</b><br/>on a Telegram card"}}
    manual["🔗 <b>Card with the link</b><br/>you apply yourself"]
    gmail(["✅ <b>Sent</b> from your Gmail"])
    skip(["❌ Skipped"])

    tg & wa & mail & wz --> match
    match -->|"has an email address"| draft
    match -->|"link only"| manual
    match -->|"does not fit"| skip
    draft --> card
    card ==>|"Send"| gmail
    card -.->|"Redo with notes"| draft
    card -->|"Skip"| skip

    classDef source fill:#dbeafe,stroke:#2563eb,color:#0f172a
    classDef ai fill:#ede9fe,stroke:#7c3aed,color:#0f172a
    classDef code fill:#f1f5f9,stroke:#64748b,color:#0f172a
    classDef you fill:#fef3c7,stroke:#d97706,color:#0f172a,stroke-width:2px
    classDef sent fill:#dcfce7,stroke:#16a34a,color:#0f172a,stroke-width:2px
    class tg,wa,mail,wz source
    class extract,fit,writer ai
    class rules,checker,files,skip code
    class card,manual you
    class gmail sent
    style match fill:transparent,stroke:#94a3b8,stroke-dasharray:4 4
    style draft fill:transparent,stroke:#94a3b8,stroke-dasharray:4 4
```

🤖 marks the steps done by an LLM; the rest is plain code. n8n connects the steps and sends the email through Gmail.

<img src="docs/images/approval-card.png" width="480" alt="Approval card in Telegram: the CV file, the whole email, the original job post, and the Send, Redo with notes and Skip buttons">

*What you approve, drawn from the real card text. The person, company and job are made up.*

Every claim in a draft comes from `profile/profile.yaml`. The writer may only pick and phrase facts from it; a code checker rejects invented numbers, tools, years and banned words, and falls back to fixed text if the model fails three times. The checker cannot catch every overstatement, so read the card before you tap Send.

## What you need

- Docker with Compose.
- A free [Groq](https://console.groq.com) API key. OpenRouter and Cloudflare Workers AI keys are optional fallbacks.
- A Telegram bot from @BotFather (the approval chat) and a Telegram API id/hash from my.telegram.org (to read channels).
- A Google Cloud OAuth client with Gmail access, for n8n.
- Python 3.12 only if you want to run the tests.

## Setup

1. **Profile and rules.** `cp profile/profile.example.yaml profile/profile.yaml` and replace every fact with your own. `cp profile/policy.example.yaml profile/policy.yaml` and edit your matching rules: the most years a job may ask for, which places count as home, which title words mean too senior, and how the AI fit check describes you. Your own files are gitignored. For each job, fill in `email_name` and a plain `email` line per fact: application emails are built from these, and mark a study project `student: true` to keep it out of ordinary applications. List places or projects you never want mentioned in `avoid_terms`; the checker rejects any AI-written text containing them, and `hide_in_cv` removes a place name from the CV only.
2. **Secrets.** `cp .env.example .env` and fill it in. On Linux, `chmod 600 .env`. `SERVICE_API_KEY`, `READER_API_KEY`, `WEBHOOK_SECRET`, `SEND_WEBHOOK_SECRET` and `N8N_ENCRYPTION_KEY` must each be a different long random string (`python -c "import secrets; print(secrets.token_urlsafe(32))"`). Each Python part and the WhatsApp reader refuse to start while a secret they use is empty or shorter than 16 characters. Then set `TELEGRAM_BOT_TOKEN`, send your bot any message, read your chat id from `https://api.telegram.org/bot<token>/getUpdates` and put it in `TELEGRAM_CHAT_ID`. Check that the message there is yours: anyone can write to a bot, and this id decides who may approve emails.
3. **Start the core.** On Linux, first `mkdir -p data/listener data/whatsapp data/wuzzuf && sudo chown -R 1000:1000 data && sudo chmod 700 data`. Then `docker compose up -d --build service n8n approver`, then open http://localhost:5678 and create the n8n owner account.
4. **Workflows.** Import them:

   ```
   docker compose cp n8n/workflows n8n:/tmp/workflows
   docker compose exec n8n n8n import:workflow --separate --input=/tmp/workflows
   ```

   In the n8n UI add a **Gmail OAuth2** credential and attach it to the *Send Gmail* node (and to *Recent alert emails* and *Read email* in the alerts workflow, which also need read access). Then publish all three (the last two are refused until the Gmail credential is attached and saved) and restart n8n:

   ```
   docker compose exec n8n n8n publish:workflow --id=jobpipe-ingest
   docker compose exec n8n n8n publish:workflow --id=jobpipe-send
   docker compose exec n8n n8n publish:workflow --id=jobpipe-alerts
   docker compose restart n8n
   ```
5. **Telegram channels.** Set `TELEGRAM_CHANNELS` (comma-separated usernames), run `docker compose run --rm listener` once to log in with your phone and code. Then `docker compose --profile ingest up -d`. That also starts the WhatsApp reader: scan the QR code in `docker compose logs whatsapp`, or leave it out with `docker compose --profile ingest up -d listener wuzzuf`.

`docker compose --profile ingest up -d` is the normal start from then on. A daily summary arrives at `SUMMARY_HOUR` in `SUMMARY_TIMEZONE`.

## Daily use

A card arrives with the draft and attachments. Tap **Send**, **Skip**, or **Redo with notes** (type what to change; your notes may add facts and count as true). At most `DAILY_SEND_CAP` emails go out per day. Posts without one clear email address, which includes most board alerts, arrive as "apply manually" cards with the link; the first card of each role type per day comes with the CV.

- Health: `docker compose ps` shows each container as healthy or unhealthy. You get a Telegram warning if the Wuzzuf watcher keeps failing or an alert email format changes, and the daily summary names sources that went quiet.
- Logs: `docker compose logs -f service` (or `approver`, `listener`, `whatsapp`, `wuzzuf`, `n8n`).
- History: `data/jobs.db` (SQLite, table `jobs`).
- Matching rules: `profile/policy.yaml`. The title keyword lists in `service/jobpipe/alerts.py` (which words mean AI, vision, teaching or a non-tech role, and which languages and stacks are rejected) are still in code.
- Tests: `cd service && python -m pytest -q` (they use `profile/profile.example.yaml`; set `JOBPIPE_PROFILE` to test your own). WhatsApp: `cd whatsapp && npm test`.

## Checks on every commit

- **On GitHub** (`.github/workflows/checks.yml`): every push and pull request runs all tests, searches the whole history for secrets, checks the Compose and workflow files, and builds and starts both Docker images. It uses made-up keys and publishes nothing. `main` takes a commit only after these checks passed on it, so push a branch first:
  ```
  git switch -c my-change && git push -u origin my-change   # wait until the checks are green
  git switch main && git merge --ff-only my-change && git push
  ```
- **On your PC:** `git config core.hooksPath .githooks` turns on a check that stops a commit holding a private file, or a value from your own `.env` or profile. GitHub cannot check that, because it never sees them. If those files are in another folder, also run `git config jobpipe.privatedir <that folder>`.

## Versions and ready-made images

Each version is on the *Releases* page, with Docker images for Intel/AMD and ARM: `ghcr.io/3bsalam-1/jobpipe-service` and `ghcr.io/3bsalam-1/jobpipe-whatsapp`. To use them instead of building, add the second file to every command:

```
docker compose -f docker-compose.yml -f docker-compose.images.yml --profile ingest up -d
```

To publish a version, raise `version` in `service/pyproject.toml`, bring that commit into `main` as above, then `git tag v0.2.0 && git push origin v0.2.0`. GitHub runs all checks first and publishes only when they pass.

## Job boards

- **Alerts:** create saved searches on LinkedIn, Indeed and Glassdoor with email alerts to the Gmail the pipeline reads. The *board alerts* workflow polls every 15 minutes and posts each email to the service, which parses it into cards, skips ones it has seen, and sends an "apply manually" card, or a draft when the description gives one clear address.
- **Wuzzuf:** the `wuzzuf` container reads only the job sitemap and single job pages that Wuzzuf's robots.txt allows, never search pages, about one page every 4 seconds.
- Keep sample alert emails in `emails/` (gitignored); they contain personal links.

## Read this before you rely on it

- **WhatsApp is unofficial.** The forwarder drives WhatsApp Web through `whatsapp-web.js`, which WhatsApp does not allow. It is read-only, but it can still get the number banned. Use a number you can lose, or do not start the `whatsapp` container. The forwarder logs every channel you follow that is not in `WHATSAPP_CHANNELS`, so `docker compose logs whatsapp` shows the id of a new one.
- **Telegram login** uses your own account (read-only). Keep the session file in `data/listener/` private; anyone holding it can read your Telegram.
- **Where your data goes.** Job post text and the profile facts you put in `profile.yaml` are sent to the LLM providers you configure (Groq, OpenRouter, Cloudflare), and so are your redo notes and the candidate description in `policy.yaml`. Your first name goes to the models too; your phone number, email and links are added to the email and CV by code and are not. Emails go from your own Gmail through n8n.
- **Job-board sites.** Check each site's terms before using the alert emails and the Wuzzuf reader for anything beyond personal use.
- **Keep approval on.** The tool is built around a tap on every email. This version has no auto-send, and adding one is a bad idea without a trial: mass applications annoy employers and get your address blocked.
- **Do not expose the ports.** Compose binds the service and n8n to `127.0.0.1`. If you put this on a server, keep it that way and reach n8n through an SSH tunnel.

## Moving to a server

The same Compose stack runs on any small Linux VM. Stop the old copy first (`docker compose --profile ingest down`) and never run two at once: both would answer the same bot. Copy the folder, the `.env`, your `profile/` files and `data/`, make `data/` writable by uid 1000 (`sudo chown -R 1000:1000 data`), then repeat steps 3 to 5: the n8n account, workflows and Gmail login live in the Docker volume `n8n_data`, not in the folder, and the Telegram and WhatsApp logins are per machine. If you use a free-tier VM, check its idle-reclaim rules.

## Design notes

`docs/design.md` describes the system as built.

## License

MIT, see `LICENSE`.
