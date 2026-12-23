# Jobpipe design (as built)

Status: current.

## Purpose and limits

Jobpipe turns the job posts a person already receives (channels, alert emails, one job site) into ready-to-send applications that the person approves one by one. It is a personal tool for one candidate and one Gmail account.

Three terms used below: the **target roles** are AI engineer, computer vision engineer and AI instructor. The **profile file** (`profile/profile.yaml`) holds every fact that may appear in an application. A **card** is a message in the approval chat; a job from a board is called a **board card** in the code even before it is shown.

**Goals:** catch every post (within the limits listed under Risks); send only fitting ones to the writer; produce a tailored email and one-page CV per job; never send without a tap; never apply twice to the same job; run at $0.

**Non-goals:** auto-apply (in this version), applying through web forms or DMs, scraping job-site search pages, multi-user hosting.

**Anti-goals** (a failure even if it works): invented experience, wrong role or address, mentioning a term in `avoid_terms`, a Gmail flagged as spam, a banned WhatsApp number.

## Components

| Part | Where | Job |
|---|---|---|
| Telegram listener | `jobpipe/telegram_listener.py` (container `listener`) | Reads channels with a user login, always from the last post it handled (`data/listener/telegram-last-ids.json`), so posts published while it was off are fetched too. Posts each message to the n8n ingest webhook; what n8n does not take is saved to `data/listener/telegram-pending.jsonl` and replayed. |
| WhatsApp forwarder | `whatsapp/` (container `whatsapp`) | Polls the newest 15 posts of each followed channel with `whatsapp-web.js`, and reads up to 200 back when none of them is known (the PC was off). A deeper read that fails is tried again for ten polls (about half an hour) before the older posts are given up; that, and a gap longer than 200, is named in the daily summary. Same webhook. Optional and unofficial. |
| Wuzzuf watcher | `jobpipe/wuzzuf.py` (container `wuzzuf`) | Reads Wuzzuf's job sitemap, fetches AI-looking pages, posts cards to `/cards`. |
| n8n | `n8n/workflows/` | *ingest* (webhook, secret check, calls `/process`), *board alerts* (Gmail poll, calls `/alerts`), *send approved* (secret check, draft, attachments, Gmail, mark sent). |
| Service | `jobpipe/api.py` (FastAPI, container `service`) | Extraction, rules, fit check, writer, rendering, storage, retries. All calls need `X-API-Key`, except the API description pages (`/docs`, used by the health check). |
| Approver | `jobpipe/approval_bot.py`, `approvals.py` (container `approver`) | Telegram cards with Send, Redo with notes, Skip; daily summary; sends the n8n send call. |
| Store | `jobpipe/store.py` | SQLite `data/jobs.db`: jobs, status, duplicates, daily caps. |

## Flow of one post

1. **Ingest.** The Telegram and WhatsApp readers post text to the n8n ingest webhook (header `X-Webhook-Secret` required), which calls `POST /process` and answers only when the service has stored the post (502 if not, 403 for a wrong secret). Board alerts go from n8n to `POST /alerts`, Wuzzuf cards from the watcher to `POST /cards`; both use rules on the title and description (`alerts.py`) instead of step 2. Posts under 40 characters are ignored, longer than 20,000 are cut, and a newly added channel starts from now. The service handles one post at a time, so a backlog is limited by the daily quota of the free AI models.
2. **Extract** (`extract.py`, LLM). JSON: is_job, roles with min years, location, apply email, subject rule, requested attachments. Output is validated by pydantic; a bad reply is a failure, not a guess. It counts as a try of the post, while an outage does not. An apply address that is not exactly in the post is not used; the post becomes a manual card with a note.
3. **Rules** (`score.py`, values from `profile/policy.yaml`). Role category, minimum years, location (remote or a home place), an email present. A post that names no place passes; the seniority words count only when no years are stated. Places and seniority words can be in English or Arabic; Arabic spelling variants and attached prefixes match too. Multi-role posts keep only the matching role.
4. **Fit check** (`judge.py`, LLM). For board and Wuzzuf cards with a description of at least 250 characters it decides: it can reject a card the rules accept, and let through a plain title whose description is clearly about machine learning. For channel posts it runs after the writer and only warns: a post the rules accept always becomes a card, with "AI check: this may not fit you" and the reason on top when the AI doubts it. When it is unavailable, the card says so.
5. **Writer** (`writer.py`, LLM). Receives the post (fenced as data) and numbered facts from the profile. Returns a CV summary, an email pitch and which bullets, projects and skills to put first.
6. **Checker** (`writer.py`, code). Rejects banned or claim words, numbers, tools, years and result words ("reducing", "ensuring") not in the profile, links, dashes, over-long sentences, and any `avoid_terms`. It is a word-level check: it cannot catch a paraphrase that stretches a real fact, and it accepts any tool named in the post's own job title or company, so the owner's reading of the card is the last check. Two retries with the complaint; then fixed text from the profile.
7. **Render** (`render.py`, `email_draft.py`, `tailor.py`). One-page CV (ReportLab, Carlito), cover letter when the post asks for one and for instructor roles, email body and subject, from the profile and the writer's picks (the subject follows the post's own rule when it gives one).
8. **Card.** `approvals.py` posts the attachments and the whole email (in several messages when it is long) to the approval chat, with the source and the start of the original post so that a misread role or address can be spotted. It also names other addresses in the post, an earlier email to the same address, and documents the post asks for that are not attached. The buttons name the draft's version. The job is `drafted`.
9. **Decision.** Send marks it `approved` and calls n8n; Skip marks it `skipped`; Redo with notes reruns steps 5–7 with the owner's notes (which count as true) into a new version and posts a new card with the same warnings. Redo never falls back to the fixed text: when the writer fails, the owner is told and the old card stays valid. The new version replaces the old one only after its card is posted, and an old card is then refused.
10. **Send.** The n8n send workflow checks the secret, fetches the draft and files, sends from Gmail, and marks the job `sent`. A failure after the draft was fetched marks it `failed` and tells the owner to check Gmail's Sent folder, with a Send again button.

Posts with no email, and board cards without one clear apply address in their description, take a shorter path: rules and fit check, then an "apply manually" card (`manual`) with the link. The first such card of each role type in 24 hours comes with the CV; later ones point to it.

## Job states

A job starts as `processing`, `failed`, `capped` or `skipped`.

| State | Meaning | Can become |
|---|---|---|
| `processing` | being written right now; after a restart it becomes `failed`, and so does a draft whose card was not posted yet | `drafted`, `manual`, `failed` |
| `drafted` | a card is waiting for a tap | `approved`, `skipped`, `failed` |
| `approved` | the owner tapped Send | `sending`; if n8n never took it: `drafted`, or `failed` when it was a Send again |
| `sending` | n8n fetched the draft | `sent`, `failed` |
| `failed` | not processed yet, or a send that ended with an error | tried again, or `skipped` when given up; after a send error: `sent`, `approved` (Send again) |
| `capped` | over a daily limit, or past the 30 AI fit checks of one alert email or `/cards` call | tried again when there is room; `skipped` when there is none for 4 days |
| `manual`, `skipped`, `sent` | finished | |

`Store.set_status` enforces the moves around approval and sending, so a send needs an approval first. A job n8n has taken counts as applied even when it ends as `failed`, because the email may have gone out. `sending` is set when n8n fetches the draft (`GET /jobs/{id}/draft`): only the first fetch after each approval succeeds, so a doubled or replayed webhook cannot email a job twice (a second send needs a new tap on Send again), and a job n8n has taken once can never go back to `drafted`.

## Safety properties

- **No send without a tap.** `approved` is only set by the owner's button press; the sweep may put it back when an approval could not be returned to the owner, but never creates one. Draft addresses must be one plain address and subjects one line, so a post cannot add a Bcc.
- **The card is the draft.** Every button carries the draft's version and a fingerprint of its files. A card from an earlier database, an older draft or a file changed since is refused, and the fingerprint is checked again when n8n fetches the draft.
- **Shared secrets.** The ingest and send webhooks ignore calls without `X-Webhook-Secret`, and each has its own: only the approver and n8n hold `SEND_WEBHOOK_SECRET`, so a channel reader cannot start a send; the service ignores calls without `X-API-Key`. The Wuzzuf watcher has a key of its own (`READER_API_KEY`) that opens only `/notify` and, for jobs on wuzzuf.net, `/cards`. Each Python process and the WhatsApp forwarder refuse to start while a secret they use is empty or shorter than 16 characters; the service and the approver also need the bot token and chat id. n8n starts without them, but its workflows then refuse every call.
- **Local only.** Compose binds the service and n8n to `127.0.0.1`. Each container gets only the variables it uses, drops all Linux capabilities and runs as a normal user. The listener, the Wuzzuf watcher and the WhatsApp forwarder each see only their own folder in `data/`.
- **No invented facts.** The profile and the owner's redo notes are the only sources. The checker catches most invented names, numbers and years (see step 6 for what passes); the owner reads the rest on the card.
- **Same post.** A channel post counts as a repeat when its words and every link and address in it are the same; spacing, case, emoji and tracking parameters are ignored. Links without `https://` count when they have a path or a common ending such as `.com`.
- **Limits.** `DAILY_SEND_CAP` sends and `DAILY_CARD_CAP` manual cards per rolling 24 hours, and at most twice `DAILY_SEND_CAP` new draft cards, counted when a card is posted. Reaching the send limit also stops new drafts. For 30 days, the same address with the same title is never drafted again (unless you skipped that draft), and neither is the same address with the same role category; if the title differs, the owner is told about it instead. After that it is drafted with a note that names the earlier application. A board card with the same company and title as another card of the last 30 days is dropped as a repeat, even when its city differs.
- **Untrusted text.** Posts and alert emails are fenced as data in every prompt, with the fence markers removed from the text itself. Card fields are one line and bounded, and a card's own link must lead to the board's site and is listed first. Links inside a description are shown as they are.

## LLM providers

One OpenAI-compatible client tries each configured model in turn: three Groq models (each with its own daily limit), then OpenRouter `openrouter/free`, then Cloudflare Workers AI, then an optional local server. Keys and models are settings. Free tiers can change; check each provider's current terms. The providers receive the post text, the profile facts, the redo notes, the owner's first name and the candidate description in `policy.yaml`; never the phone number, email address or links.

## Retries and recovery

- The listener keeps a post until the service has stored it. The WhatsApp forwarder keeps no text: it reads each channel back to the last post the service has, at most 200 posts, so only a longer gap loses posts (about 3 days in the busiest channel). An outage costs a post no tries; one that n8n itself rejects as invalid is dropped by the WhatsApp forwarder after three, and stays in the listener's file.
- Every 15 minutes n8n lists the alert emails of the last 7 days (LinkedIn's job suggestions too; its mail about your own applications is read as holding no jobs), and the service answers which it has not handled (`alert_mails`), so an outage of up to a week loses none. An email that breaks the service three times is handed to the owner, and the very first look counts what is already in the mailbox as handled. A list of 500 (the most n8n asks for) sends a warning that older ones may be missed. Two failing runs in a row send one warning.
- A 10-minute sweep (`POST /retry-failed`, called by the approver) re-runs up to 10 failed and 20 over-limit posts (10 cards, 10 drafts) in place, one per source in turn, those untouched longest first. A post that fails three times by its own fault is given up, and so is one that no AI provider answers for while others work; the owner gets its text. Posts that still fail after 48 hours, or that wait 4 days for room under a daily limit, are listed to the owner once, with their link. A post or a failed send is closed only when Telegram has taken the message about it; until then the sweep says it again.
- If the send call fails before n8n took the job, the approval resets to `drafted` and the owner taps again. If n8n already took it, the owner is told to check the Gmail Sent folder instead. A job still `approved` after 10 minutes was never taken: its card comes back (or, for a Send again, a warning to check the Sent folder). A job stuck in `sending` for 30 minutes is marked `failed` by the sweep with the same warning.
- One post, card or page that causes an unexpected error, or that Telegram refuses, costs only its own tries: the others go on, and the owner gets it after three (a Wuzzuf page after two).
- The Wuzzuf watcher ends a poll on 403, 408 or 429 and keeps its seen list on disk. Two polls in a row that find an empty sitemap, a block, job pages without job data (counted across polls), or a crash send a Telegram warning (through `POST /notify`), and a message when it recovers. An alert email from a known board that yields no jobs warns once per board (its format probably changed).
- After a parser is fixed, unreadable mail and pages can be read again: set `done=0` for those ids in `alert_mails` (do not empty the table, or the next look counts everything as handled), and, with the watcher stopped, delete the `unread:` entries from `data/wuzzuf/wuzzuf-seen.json`.
- Each container has a Docker health check: n8n and the service answer over HTTP; the approver, listener, Wuzzuf watcher and WhatsApp forwarder touch a heartbeat file in their data folder that the check reads. The listener stops touching it when a channel cannot be read, the forwarder when no channel can.
- The daily summary covers the time since the last one. It names every channel or board that delivered in the last 30 days but not in the last 24 hours.

## Risks

| Risk | What limits it |
|---|---|
| WhatsApp bans the number (unofficial client) | read-only, slow polling, optional |
| Gmail flags the account | a tap per email, `DAILY_SEND_CAP` |
| A draft overstates a real fact | the owner reads the full email before Send |
| A free AI tier changes or ends | several providers, posts are kept and retried for 48 hours |
| A fake post collects CVs and phone numbers | the card shows the post, its source and its address; the owner decides |
| `data/jobs.db` is lost | the duplicate protection and history go with it, so back up `data/`; buttons of old cards are then refused |
| The PC is off or asleep | everything catches up: Telegram and Wuzzuf fully, alert emails up to 7 days, WhatsApp up to 200 posts per channel |

## Email content

The email and cover letter lead with real work: up to three facts from `experience`, each under the job it comes from (`email_name`), in the plain `email` wording the owner approved. The writer's picks come first, then the facts that match the post. Teaching facts lead only an instructor application. A project adds two points at most, and one marked `student: true` appears only for internship and fresh-graduate posts, or when the owner's redo notes ask for it.

## Alternatives considered

- **n8n** instead of a hand-written scheduler and Gmail client: it holds the Gmail login, polls the alert emails and sends. The ingest step only checks a secret and passes the post on, so it could be removed later. It is free to self-host, and it was the one free automation tool the owner already knew.
- **`whatsapp-web.js`** instead of the official WhatsApp API: the official one cannot read channels a person follows. This project only reads and never sends, but WhatsApp does not allow the client, so the risk above stays.
- **Tap to send** instead of automatic sending: the owner does not want a wrong email or wrong facts to reach a company.

## Known gaps

- The AI's opinion on a channel post is only a warning, so the owner still reads some cards that do not fit.
- One AI reading decides the role, years and place of a channel post. A misread post is skipped without a message; the reason is kept in the `reasons` column of `jobs`.
- The service and the approver see all of `data/`, including the reader logins in its subfolders. n8n holds the Gmail login, the service key, both webhook secrets and the bot token: a break-in to it could send email without a tap.
- The WhatsApp container runs Chromium without its sandbox. A break-in there reaches the WhatsApp login and can post fake jobs, but not the database, the Telegram login or the send webhook.
- `whatsapp-web.js` pulls in packages with known security holes (`npm audit`); there is no newer version of it that fixes them.
- The title keyword lists that tell AI, vision, teaching and non-tech roles apart are still code in `alerts.py`, not configuration in `profile/policy.yaml`. So are the Wuzzuf address keywords (`wuzzuf.py`) and the rules that reject board cards asking for a foreign language, unpaid work, or C#, .NET, PHP, Java SE or Spring Boot without Python.
- Image-only posts are not read.
- A repost of a known text leaves no trace, so a channel that only reposts looks quiet in the summary.
- A Wuzzuf page without job data is dropped after three polls (two when other pages read fine), so jobs seen during a layout change stay lost.
- SQLite is shared by the service and the approver without WAL mode (needs a Linux disk).
- Images are pinned by digest and the Python services and the WhatsApp forwarder run as uid 1000, but dependencies below the pinned ones (`service/requirements.txt` is a full freeze; the WhatsApp lockfile) still need a manual refresh to get security fixes.
- Health checks show a stuck container as `unhealthy` in `docker compose ps`, but nothing restarts it automatically or messages the owner; the summary's quiet-source line (for 30 days) is the only push signal for a WhatsApp logout or an unpublished ingest workflow.

## Decisions that still belong to the owner

Whether to move from tap-to-send to auto-send for high-confidence matches (not implemented).
