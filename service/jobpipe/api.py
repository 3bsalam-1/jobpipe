import hmac
import json
import sqlite3
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

from jobpipe.health import Health
from jobpipe.alerts import (JobCard, card_note, card_text, classify_card, dup_key, looks_relevant, parse_alert,
                            rescue_candidate, should_list_jobs, source_label)
from jobpipe.approvals import CATEGORY_LABELS, find_links, manual_apply_text, request_approval, send_again_button, tg_len
from jobpipe.config import Settings, get_settings, require_secrets
from jobpipe.email_draft import build_email, check_address, clean_subject, needs_cover_letter, other_requests
from jobpipe.extract import ExtractionError, addresses_in, extract_job
from jobpipe.judge import JudgeUnavailable, has_description, judge_card, judge_post
from jobpipe.llm import LLMClient
from jobpipe.policy import get_policy
from jobpipe.profile import load_profile
from jobpipe.render import CVTooLongError, job_headline, render_cover_letter, render_cv
from jobpipe.writer import write_application
from jobpipe.schemas import JobPost, JobRole
from jobpipe.score import Decision, score_job
from jobpipe.store import DUPLICATE_DAYS, MAX_ATTEMPTS, Store
from jobpipe.telegram_api import TelegramBot, TelegramRejected


MAX_TEXT_CHARS = 20_000  # far above any real post


class ProcessRequest(BaseModel):
    text: str
    source: str

    @field_validator("source")
    @classmethod
    def _not_a_board(cls, v: str) -> str:
        if v.lower().startswith("board:"):  # board rows are matched by id, not by text; SQLite ignores the case here too
            raise ValueError("board jobs come in through /cards or /alerts")
        return v

    @field_validator("text")
    @classmethod
    def _bounded(cls, v: str) -> str:
        return v[:MAX_TEXT_CHARS]


class Attachment(BaseModel):
    filename: str
    url: str = Field(pattern=r"^/files/")  # n8n fetches it with the API key, so it must stay on this service


class DraftOut(BaseModel):
    to: str
    subject: str
    body: str
    attachments: list[Attachment]

    @field_validator("to")
    @classmethod
    def _one_address(cls, v: str) -> str:
        return check_address(v)

    @field_validator("subject")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return clean_subject(v)


class ProcessResponse(BaseModel):
    status: Literal["draft", "skip", "manual", "duplicate", "capped", "llm_error", "failed"]
    job_id: int | None = None
    reasons: list[str] = []
    draft: DraftOut | None = None


class NotifyRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


class AlertEmail(BaseModel):
    sender: str
    subject: str = ""
    html: str = ""
    text: str = ""
    message_id: str = ""


class AlertIds(BaseModel):
    ids: list[str]


class CardIn(BaseModel):
    source: str
    job_id: str
    title: str
    company: str | None = None
    location: str | None = None
    url: str
    snippet: str = ""
    age: str | None = None


class CardBatch(BaseModel):
    cards: list[CardIn]


class StatusUpdate(BaseModel):
    status: Literal["sent", "failed"]  # what n8n reports; approving is only possible with a tap in Telegram


class RedoRequest(BaseModel):
    notes: str = Field(default="", max_length=600)  # empty means: use the notes saved by the last try


POST_EXCERPT = 1200
DRAFTS_PER_SEND = 2  # at most this many times the daily send limit in new drafts per day
STUCK_SEND_MINUTES = 30
STUCK_APPROVAL_MINUTES = 10  # n8n fetches the draft within seconds of the tap; longer means it never will
ALERT_LIST_MAX = 500  # what the n8n alerts workflow asks Gmail for; a full list may hide older emails
MAX_JUDGED_PER_RUN = 30  # one run is one email or one Wuzzuf poll; Groq allows 100 requests a day per model


def _is_key(given: str | None, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest((given or "").encode(), expected.encode())


def _own_fault(exc: Exception) -> bool:
    """The card itself cannot be sent, so trying it again cannot help. Anything else is an outage."""
    return isinstance(exc, (TelegramRejected, ValueError, TypeError))


def _brief(exc: Exception) -> str:
    """For the log. Some errors carry the text they failed on, which can be a whole card with your phone and email."""
    return type(exc).__name__ if isinstance(exc, (ValueError, TypeError)) else repr(exc)


def create_app(settings: Settings | None = None, llm=None, store: Store | None = None, bot=None) -> FastAPI:
    if settings is None:
        settings = get_settings()
        if settings.reader_api_key and settings.reader_api_key == settings.service_api_key:
            raise SystemExit("READER_API_KEY and SERVICE_API_KEY in .env must be different.")
        require_secrets(settings, "SERVICE_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")  # no bot: drafts nobody sees
    if bot is None and settings.telegram_bot_token and settings.telegram_chat_id:
        bot = TelegramBot(settings.telegram_bot_token)
    llm = llm or LLMClient(settings)
    store = store or Store(settings.data_dir / "jobs.db")
    profile = load_profile()
    get_policy()  # a missing or broken policy.yaml must stop the start, not lose the first post
    if cut_off := store.fail_interrupted():
        print(f"{cut_off} post(s) were cut off by a restart and will be tried again", flush=True)
    out_dir = settings.data_dir / "out"
    app = FastAPI(title="jobpipe")

    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        if not _is_key(x_api_key, settings.service_api_key):
            raise HTTPException(status_code=401, detail="invalid api key")

    def require_reader(x_api_key: str | None = Header(default=None)) -> None:
        """A reader handles pages from strangers, so its key hands over cards and warnings and opens nothing else."""
        if not _is_key(x_api_key, settings.reader_api_key):
            require_key(x_api_key)

    def render_files(role, job=None, with_letter=False, post_text="", custom=None) -> dict[str, bytes]:
        base = profile.name.replace(" ", "_")
        headline = job_headline(role.title, role.category)
        try:
            cv = render_cv(profile, role.category, post_text, custom, headline)
        except CVTooLongError:  # the job-specific summary made the page overflow: use the fixed summary instead
            cv = render_cv(profile, role.category, post_text, headline=headline)
        files = {f"{base}_CV.pdf": cv}
        if with_letter:
            files[f"{base}_Cover_Letter.pdf"] = render_cover_letter(profile, job, role, post_text, custom)
        return files

    def next_version(job_id: int) -> int:
        """Never reuse a number, even one whose card failed to post: Telegram may have delivered that card after all."""
        root = out_dir / str(job_id)
        used = [1] if (root / "draft.json").exists() else []
        used += [int(p.name[1:]) for p in root.glob("v*") if p.is_dir() and p.name[1:].isdigit()]
        return max(used, default=0) + 1

    def write_draft(job_id: int, version: int, job: JobPost, role: JobRole, text: str, custom):
        """Build the email, CV and letter for a job and save them (and what a redo needs) in this version's own folder."""
        email = build_email(profile, job, role, post_text=text, custom=custom)
        folder = store.folder(job_id, version)
        folder.mkdir(parents=True, exist_ok=True)
        files = render_files(role, job, with_letter=needs_cover_letter(job, role), post_text=text, custom=custom)
        for name, data in files.items():
            (folder / name).write_bytes(data)
        attachments = [Attachment(filename=n, url=f"/files/{job_id}/{n}") for n in files]
        draft = DraftOut(to=email.to, subject=email.subject, body=email.body, attachments=attachments)
        (folder / "meta.json").write_text(json.dumps({"job": job.model_dump(), "role": role.model_dump()}), encoding="utf8")
        (folder / "draft.json").write_text(draft.model_dump_json(), encoding="utf8")
        return email, files, draft

    def tell_owner(text: str, buttons: list | None = None) -> bool:
        """False when the message did not arrive; whoever closes a job because of it must then try again later."""
        if bot is None:
            return True
        try:
            bot.send_message(settings.telegram_chat_id, text, **({"buttons": buttons} if buttons else {}))
            return True
        except Exception as exc:  # noqa: BLE001 - a warning must never break the work it is about
            print(f"could not tell the owner: {_brief(exc)}", flush=True)
            return False

    def room_for_drafts() -> bool:
        """The second limit is for a noisy channel: unanswered drafts must not use up the AI quota or flood the chat."""
        return store.sent_last_24h() < settings.daily_send_cap and store.drafts_last_24h() < DRAFTS_PER_SEND * settings.daily_send_cap

    def broke_again(job_id: int, source: str, text: str, why: str) -> None:
        """This post itself is the problem (not an outage): count it, and hand it to the owner when it is given up."""
        tries = store.count_attempt(job_id)
        if tries >= MAX_ATTEMPTS and tell_owner(
                f"⚠️ I could not process a post from {source} after {tries} tries ({why}). Please read it yourself:\n\n{text[:700]}"):
            store.give_up(job_id)

    def origin(source: str, text: str, address: str | None = None) -> str:
        """Shown on the card, so a misread role, company or address can be spotted before Send."""
        text = text.strip()
        shown = f"From: {source}\nThe post:\n{text[:POST_EXCERPT]}"
        at = text.lower().find(address) if address else -1
        if at + len(address or "") > POST_EXCERPT:
            shown += f"…\n\nWhere the address is:\n…{text[max(at - 200, POST_EXCERPT):at + len(address) + 100]}…"
        return shown

    def fit_note(role: JobRole, text: str) -> str:
        """The AI's opinion on a channel post, for the card. It only warns: a wrong opinion must never hide a job."""
        try:
            verdict = judge_post(llm, role.title, text)
        except Exception as exc:  # noqa: BLE001 - an opinion must never lose the post
            print(f"fit check failed: {_brief(exc)}", flush=True)
            verdict = None
        if verdict is None:
            return "AI check unavailable: read the requirements carefully."
        reason = " ".join(verdict.reason.split()) or "no reason given"
        return f"AI check: {reason}" if verdict.fit else f"⚠️ AI check: this may not fit you: {reason}"

    def saved_note(job_id: int) -> str:
        """What the first card warned about (other addresses, an earlier email, missing documents): every later card says it again."""
        path = out_dir / str(job_id) / "note.txt"
        return path.read_text(encoding="utf8") if path.is_file() else ""

    def saved_fit_note(job_id: int) -> str:
        """Every card of a job repeats the opinion, also after a redo or a failed send."""
        path = out_dir / str(job_id) / "fit.txt"
        return path.read_text(encoding="utf8") if path.is_file() else ""

    handling = threading.Lock()
    redoing: set[int] = set()

    def handle(text: str, source: str, key: str | None = None, note: str | None = None, dup: str | None = None,
               job: JobPost | None = None, max_chars: int = 1500, payload: str | None = None, retry_id: int | None = None) -> ProcessResponse:
        """One job post (or board card) through extract, score, dedupe and notify. `key` dedupes cards by id. Once a row is
        stored this never raises: what went wrong is in the row, and the retry sweep picks it up."""
        with handling:  # check-then-insert must not interleave: two requests for one post would make two drafts
            try:
                return _handle(text, source, key, note, dup, job, max_chars, payload, retry_id)
            except sqlite3.Error:  # the database is the problem, not this post: the sender keeps it and asks again
                raise
            except Exception as exc:  # noqa: BLE001 - one odd post must not block the ones behind it
                print(f"unexpected error for a post from {source}: {_brief(exc)}", flush=True)
                row = retry_id or store.waiting_retry(key or text, key is not None) or store.unfinished(key or text, key is not None)
                nothing, skip = JobPost(is_job=False), Decision(action="skip")
                if row is None:
                    row = store.add_job(text, source, nothing, skip, "failed", key=key, dup_key=dup, payload=payload)
                store.set_status(row, "failed", only_from="processing")
                store.restart(row, nothing, skip, "failed")
                broke_again(row, source, text, type(exc).__name__)
                return ProcessResponse(status="failed", job_id=row, reasons=[type(exc).__name__])

    def _handle(text: str, source: str, key: str | None, note: str | None, dup: str | None, job: JobPost | None,
                max_chars: int, payload: str | None, retry_id: int | None) -> ProcessResponse:
        retry_id = retry_id or store.waiting_retry(key or text, key is not None)

        def add(job: JobPost, decision: Decision, status, broke: bool = False) -> int:
            if retry_id is None:
                return store.add_job(text, source, job, decision, status, key=key, dup_key=dup, payload=payload, attempts=int(broke))
            store.restart(retry_id, job, decision, status, broke)
            return retry_id

        if store.seen(key or text, key is not None):
            if retry_id is not None:
                store.restart(retry_id, JobPost(is_job=False), Decision(action="skip"), "skipped")
            return ProcessResponse(status="duplicate", reasons=["same_post"])
        if dup and store.seen_dup(dup):  # the same company and title already came from another board
            job_id = add(job or JobPost(is_job=True), Decision(action="skip", reasons=["same_job_on_another_board"]), "skipped")
            return ProcessResponse(status="duplicate", job_id=job_id, reasons=["same_job_on_another_board"])

        channel_post = job is None
        if job is None:  # board cards arrive already classified; only free-text posts need the LLM
            try:
                job = extract_job(text, llm)
            except ExtractionError as exc:
                job_id = add(JobPost(is_job=False), Decision(action="skip"), "failed")
                if exc.outage:
                    return ProcessResponse(status="llm_error", job_id=job_id, reasons=[str(exc)[:200]])
                broke_again(job_id, source, text, "the AI's reply was unreadable")
                return ProcessResponse(status="failed", job_id=job_id, reasons=[str(exc)[:200]])
            if job.apply_email and job.apply_email not in addresses_in(text):  # misread or made up: never write to it
                note = (f"{note}\n" if note else "") + f"The AI read the address as {job.apply_email}, but the post does not contain exactly that. Check the post."
                job.apply_email = None
        decision = score_job(job)
        if decision.action == "skip" and decision.role is not None:  # matches you, but there is no email to send to
            if store.manual_last_24h() >= settings.daily_card_cap:
                return ProcessResponse(status="capped", job_id=add(job, decision, "capped"), reasons=["daily_cap_reached"])
            first_of_category = store.manual_last_24h(decision.role.category) == 0  # one CV per role type per day
            job_id = add(job, decision, "processing")
            if bot is not None:
                if channel_post:
                    note = fit_note(decision.role, text) + (f"\n{note}" if note else "")
                try:
                    if first_of_category:
                        for name, data in render_files(decision.role, post_text=text).items():
                            (out_dir / str(job_id)).mkdir(parents=True, exist_ok=True)
                            (out_dir / str(job_id) / name).write_bytes(data)
                            bot.send_document(settings.telegram_chat_id, name, data)
                    else:
                        label = CATEGORY_LABELS.get(decision.role.category, "matching")
                        note = f"{note + chr(10) if note else ''}CV: use the {label} CV sent above."
                    bot.send_message(settings.telegram_chat_id,
                                     manual_apply_text(decision.role.title, job.company, job.location, text, note, max_chars,
                                                       link=json.loads(payload)["url"] if payload else None))
                except Exception as exc:  # noqa: BLE001
                    store.set_status(job_id, "failed")
                    print(f"manual card failed for job {job_id}: {_brief(exc)}", flush=True)
                    if _own_fault(exc):
                        broke_again(job_id, source, text, "its card could not be sent")
                    return ProcessResponse(status="failed", job_id=job_id, reasons=["telegram_failed"])
            store.set_status(job_id, "manual")
            store.mark_card(job_id)
            return ProcessResponse(status="manual", job_id=job_id, reasons=decision.reasons)
        if decision.action == "skip":
            return ProcessResponse(status="skip", job_id=add(job, decision, "skipped"), reasons=decision.reasons)
        role = decision.role
        earlier = store.titles_at(job.apply_email)
        same_title = role.title.strip().lower() in store.titles_at(job.apply_email, DUPLICATE_DAYS)  # whatever category the AI gave it
        if same_title or store.already_applied(job.apply_email, role.category):
            if not same_title:
                if not tell_owner(f"ℹ️ Not drafted, because there is already a draft or an email to {job.apply_email} for a similar role. "
                           f"This one has another title: {role.title}. Write to them yourself if it is a different job.\n\n{origin(source, text)}"):
                    return ProcessResponse(status="failed", job_id=add(job, decision, "failed"), reasons=["telegram_failed"])
            return ProcessResponse(status="duplicate", job_id=add(job, decision.model_copy(update={"reasons": ["already_applied"]}), "skipped"),
                                   reasons=["already_applied"])
        if not room_for_drafts():
            return ProcessResponse(status="capped", job_id=add(job, decision, "capped"), reasons=["daily_cap_reached"])
        if earlier:
            note = (f"{note}\n" if note else "") + f"You already have a draft or an email to this address ({', '.join(sorted(filter(None, earlier))) or 'another role'})."
        if len(found := addresses_in(text)) > 1:
            note = (f"{note}\n" if note else "") + f"The post has several addresses: {', '.join(sorted(found)[:10])}. Check that this is the right one."
        if extra_wishes := other_requests(job):
            note = (f"{note}\n" if note else "") + f"The post also asks for: {', '.join(extra_wishes)}. It is not attached."
        job_id = add(job, decision, "processing")
        try:
            custom = None
            try:
                custom = write_application(profile, job, role, text, llm)
            except Exception as exc:  # noqa: BLE001 - the fixed wording is the safe fallback
                print(f"writer failed for job {job_id}: {_brief(exc)}", flush=True)
            version = next_version(job_id)
            email, files, draft = write_draft(job_id, version, job, role, text, custom)
            seal = store.seal_of(job_id, version)
            store.set_version(job_id, version, seal)
            (out_dir / str(job_id) / "note.txt").write_text(note or "", encoding="utf8")
            if channel_post:
                (out_dir / str(job_id) / "fit.txt").write_text(fit_note(role, text), encoding="utf8")
        except Exception as exc:  # noqa: BLE001
            print(f"draft failed for job {job_id}: {_brief(exc)}", flush=True)
            store.set_status(job_id, "failed")
            broke_again(job_id, source, text, "the draft could not be built")
            return ProcessResponse(status="failed", job_id=job_id, reasons=["render_failed"])
        store.set_status(job_id, "drafted")  # before the card goes out, so a quick tap on it already counts
        if bot is not None:
            try:
                request_approval(bot, settings.telegram_chat_id, job_id, email.to, email.subject, email.body, files,
                                 extra="\n\n".join(x for x in (note, custom and f"CV summary for this job:\n{custom.summary}",
                                                            origin(source, text, job.apply_email)) if x), version=version,
                                 top=saved_fit_note(job_id), seal=seal)
            except Exception as exc:  # noqa: BLE001
                print(f"telegram failed for job {job_id}: {_brief(exc)}", flush=True)
                # the card may have arrived although Telegram's answer did not: if you already tapped it, your tap stands
                if store.set_status(job_id, "failed", only_from="drafted"):
                    if _own_fault(exc):
                        broke_again(job_id, source, text, "its card could not be sent")
                    return ProcessResponse(status="failed", job_id=job_id, reasons=["telegram_failed"])
        store.mark_card(job_id)
        return ProcessResponse(status="draft", job_id=job_id, reasons=decision.reasons, draft=draft)

    @app.post("/process", response_model=ProcessResponse, dependencies=[Depends(require_key)])
    def process(req: ProcessRequest) -> ProcessResponse:
        return handle(req.text, req.source)

    def run_cards(cards: list[JobCard], retry_id: int | None = None) -> dict:
        """Every new card ends up as a row. Failed and capped ones keep the card itself, and the sweep tries them again."""
        counts: dict = {"parsed": len(cards), "new": 0, "filtered": 0, "duplicate": 0, "manual": 0, "drafted": 0, "capped": 0,
                        "failed": 0, "judged_out": 0, "rescued": 0}
        judged, judge_down = 0, False

        def one(card: JobCard) -> None:
            nonlocal judged, judge_down
            key, source = f"{card.source}:{card.job_id}", f"board:{card.source}"
            if store.seen(key, True):
                if retry_id is not None:  # handled through another row in the meantime: close this one
                    store.restart(retry_id, JobPost(is_job=True), Decision(action="skip"), "skipped")
                return
            counts["new"] += 1
            dup, payload = dup_key(card), json.dumps(asdict(card), ensure_ascii=False)

            def keep(status, job: JobPost | None = None, reasons: list[str] | None = None) -> int:
                row = retry_id or store.waiting_retry(key, True)
                job, decision = job or JobPost(is_job=True), Decision(action="skip", reasons=reasons or [])
                if row is None:
                    return store.add_job(card_text(card), source, job, decision, status, key=key, dup_key=dup, payload=payload)
                store.restart(row, job, decision, status)
                return row

            if dup and store.seen_dup(dup):  # same company and title already came from another board
                keep("skipped", reasons=["same_job_on_another_board"])
                counts["duplicate"] += 1
                return
            if not looks_relevant(card):
                keep("skipped", reasons=["title_not_relevant"])
                counts["filtered"] += 1
                return
            job, note = classify_card(card), card_note(card)
            if has_description(card.snippet):  # the rules read the title; the LLM reads the description
                decision = score_job(job)
                rescue = decision.role is None and rescue_candidate(card)
                if decision.role is not None or rescue:
                    verdict = None
                    if not judge_down:
                        if judged >= MAX_JUDGED_PER_RUN:
                            keep("capped", job)
                            counts["capped"] += 1
                            return
                        judged += 1
                        try:
                            verdict = judge_card(llm, card.title, card.snippet)
                        except JudgeUnavailable:
                            judge_down = True
                    if verdict is None and rescue:  # only the AI check can let this one through: ask again later
                        waiting = keep("failed", job)
                        if not judge_down:  # it answered, but nobody can read the answer
                            broke_again(waiting, source, card_text(card), "the AI check was unreadable")
                        counts["failed"] += 1
                        return
                    if verdict is None:
                        note += "\nAI check unavailable: read the requirements carefully."
                    elif not verdict.fit or (rescue and verdict.category == "other"):
                        keep("skipped", job, [f"ai_judge: {verdict.reason}"])
                        counts["judged_out"] += 1
                        return
                    else:
                        note += f"\nAI check: {verdict.reason}"
                        if rescue:
                            job.roles[0].category = verdict.category
                            counts["rescued"] += 1
            result = handle(card_text(card), source, key=key, note=note, dup=dup, job=job, max_chars=700, payload=payload, retry_id=retry_id)
            name = {"draft": "drafted", "llm_error": "failed"}.get(result.status, result.status)
            if name in counts:
                counts[name] += 1

        for card in cards:
            try:
                one(card)
            except sqlite3.Error:
                raise
            except Exception as exc:  # noqa: BLE001 - one odd card must not cost the others in its email
                key, source = f"{card.source}:{card.job_id}", f"board:{card.source}"
                print(f"unexpected error for {key}: {_brief(exc)}", flush=True)
                nothing, skip = JobPost(is_job=True), Decision(action="skip")
                row = retry_id or store.waiting_retry(key, True)
                if row is None:
                    row = store.add_job(card_text(card), source, nothing, skip, "failed", key=key, payload=json.dumps(asdict(card)))
                store.restart(row, nothing, skip, "failed")
                broke_again(row, source, card_text(card), type(exc).__name__)
                counts["failed"] += 1
        return counts

    SEND_FAILED = ("⚠️ Sending to {to} ended with an error (job {job_id}). Check your Gmail Sent folder. If the email is not there, "
                   "you can send it again.")

    def report_failed_send(job_id: int) -> None:
        """Kept as "not told yet" until Telegram takes it; the sweep tries again."""
        try:
            draft = load_draft(job_id)
        except (OSError, ValueError):
            draft = None
        text = SEND_FAILED.format(to=draft.to if draft else "the employer", job_id=job_id)
        if tell_owner(text, send_again_button(job_id, store.get_version(job_id), store.get_seal(job_id))):
            store.told(job_id)

    def report_stuck_sends() -> None:
        """Two ways a send can hang. n8n took the draft but never reported back: the email may have gone out, so say so.
        n8n never fetched it: nothing was sent, so give the card back."""
        for job_id in store.older_than("sending", STUCK_SEND_MINUTES):
            store.set_status(job_id, "failed")
        for job_id in store.older_than("approved", STUCK_APPROVAL_MINUTES):
            if store.set_status(job_id, "failed", only_from="approved"):  # this was a Send again; the first send may have gone out
                continue
            try:
                draft = load_draft(job_id)
            except (OSError, ValueError):
                draft = None
            if not store.set_status(job_id, "drafted", only_from="approved"):
                continue
            store.card_not_out(job_id)  # until the new card is posted
            if draft is None:
                store.set_status(job_id, "skipped")
                tell_owner(f"⚠️ The files of job {job_id} are missing, so it cannot be sent. Nothing was sent.")
                continue
            version, shown = store.get_version(job_id), store.get_seal(job_id)
            seal = store.seal_of(job_id, version)
            why = ("⚠️ The saved draft changed after you tapped Send, so nothing was sent. Read it again." if shown not in (None, seal) else
                   "⚠️ You tapped Send on this, but n8n never picked it up, so nothing was sent. "
                   "Check that the n8n send workflow is active, then tap again.")
            try:
                if bot is not None:
                    folder, row = store.folder(job_id, version), store.get_job(job_id)
                    request_approval(bot, settings.telegram_chat_id, job_id, draft.to, draft.subject, draft.body,
                                     {a.filename: (folder / a.filename).read_bytes() for a in draft.attachments},
                                     extra="\n\n".join(x for x in (why, saved_note(job_id), origin(row["source"], row["text"], draft.to)) if x),
                                     version=version, top=saved_fit_note(job_id), seal=seal)
                store.set_version(job_id, version, seal)  # only now: a draft that changed counts once its card is out
                store.mark_card(job_id)
            except Exception as exc:  # noqa: BLE001 - back to approved: the next sweep offers it again
                print(f"could not return job {job_id}: {_brief(exc)}", flush=True)
                store.set_status(job_id, "approved", version, only_from="drafted")

        for job_id in store.untold_sends():
            report_failed_send(job_id)

    def report_used_up() -> None:
        """Nothing may vanish without a word: name the posts that will not be tried again, once."""
        part: list[tuple[int, str]] = []

        def send() -> bool:
            if part and not tell_owner("⌛ I could not process these posts in time, and will not try them again:\n\n" + "\n\n".join(l for _, l in part)):
                return False  # the next sweep names them
            for job_id, _ in part:
                store.give_up(job_id)
            part.clear()
            return True

        for job_id, source, text in store.used_up():
            line = f"• {source}: {' '.join(text.split())[:200]}" + "".join(f"\n{link[:200]}" for link in find_links(text)[-1:])
            if (len(part) == 8 or sum(tg_len(l) + 2 for _, l in part) + tg_len(line) > 3900) and not send():
                return
            part.append((job_id, line))
        send()

    @app.post("/retry-failed", dependencies=[Depends(require_key)])
    def retry_failed() -> dict:
        report_stuck_sends()
        tried = recovered = 0
        stopped = None
        rows = store.for_retry("failed", limit=10)
        if store.manual_last_24h() < settings.daily_card_cap:
            rows += store.for_retry("capped", limit=10, drafts=False)  # there is room again
        if room_for_drafts():
            rows += store.for_retry("capped", limit=10, drafts=True)
        refused: list[tuple[int, str, str]] = []  # posts no AI provider answered for, in a row
        for job_id, source, text, payload in rows:
            tried += 1
            if payload:
                counts = run_cards([JobCard(**json.loads(payload))], retry_id=job_id)
            else:
                result = handle(text, source, retry_id=job_id)
                if result.status == "llm_error":
                    refused.append((job_id, source, text))
                    if len(refused) == 2:  # quota or outage: stop hammering the provider
                        break
                    continue
                for bad in refused:  # the AI does answer for others, so that post is the problem
                    broke_again(*bad, "no AI provider could read it")
                refused = []
            status = store.get_status(job_id)
            if status == "capped" and (not payload or counts["capped"]):
                stopped = "capped"  # full again: the rest waits
                break
            recovered += status not in ("failed", "capped")
        report_used_up()  # after the tries: a backlog from a long shutdown gets its chance first
        return {"tried": tried, "recovered": recovered, "stopped": "llm_error" if refused else stopped}

    alert_health = Health(threshold=1)  # an alert email is a single event: warn on the first one nobody can read

    @app.post("/alerts", dependencies=[Depends(require_key)])
    def alerts(req: AlertEmail) -> dict:
        try:
            counts = read_alert(req)
        except Exception:
            # n8n brings this email again in 15 minutes; one that keeps breaking the service goes to the owner instead
            if req.message_id and store.mail_broke(req.message_id) >= MAX_ATTEMPTS and tell_owner(
                    f"⚠️ I could not read a job alert email after {MAX_ATTEMPTS} tries. Please open it in Gmail: {req.subject[:200]}"):
                store.mail_done(req.message_id)
            raise
        if req.message_id:
            store.mail_done(req.message_id)
        return counts

    @app.post("/alerts/pending", dependencies=[Depends(require_key)])
    def pending_alerts(req: AlertIds) -> list[dict]:
        """n8n shows every alert email of the last week; the answer is the ones not handled yet, whatever the outage was."""
        problem = f"the list of alert emails is full ({ALERT_LIST_MAX} in a week), so older ones may be missed" if len(req.ids) >= ALERT_LIST_MAX else None
        if (message := alert_health.record("Job alert mailbox", problem)) and not tell_owner(message):
            alert_health.not_delivered("Job alert mailbox")
        return [{"id": i} for i in store.pending_mails(req.ids)]

    def read_alert(req: AlertEmail) -> dict:
        cards = parse_alert(req.sender, req.html, req.text)
        if (label := source_label(req.sender)) and (cards or should_list_jobs(req.sender, req.text)):
            problem = None if cards else "an alert email had no jobs I could read, so its format may have changed (the parser needs a fix)"
            if (message := alert_health.record(f"{label} alerts", problem)) and not tell_owner(message):
                alert_health.not_delivered(f"{label} alerts")
        return run_cards(cards)

    @app.post("/notify", dependencies=[Depends(require_reader)])
    def notify(req: NotifyRequest) -> dict:
        if bot is None:
            raise HTTPException(status_code=503, detail="no Telegram bot configured")
        bot.send_message(settings.telegram_chat_id, req.text)
        return {"ok": True}

    @app.post("/cards", dependencies=[Depends(require_reader)])
    def cards(req: CardBatch, x_api_key: str | None = Header(default=None)) -> dict:
        if not _is_key(x_api_key, settings.service_api_key) and not all(
                c.source == "wuzzuf" and c.url.startswith(("https://wuzzuf.net/", "https://www.wuzzuf.net/")) for c in req.cards):
            raise HTTPException(status_code=403, detail="this key hands over Wuzzuf jobs only")  # or it could hide another board's job
        return run_cards([JobCard(**c.model_dump()) for c in req.cards])

    def load_draft(job_id: int) -> DraftOut | None:
        path = store.folder(job_id, store.get_version(job_id)) / "draft.json"
        return DraftOut.model_validate(json.loads(path.read_text(encoding="utf8"))) if path.is_file() else None

    @app.get("/jobs/{job_id}/draft", response_model=DraftOut, dependencies=[Depends(require_key)])
    def get_draft(job_id: int) -> DraftOut:
        draft = load_draft(job_id)
        if draft is None:
            raise HTTPException(status_code=404)
        # Fetching the draft is what starts a send: only a job you tapped Send on, and only the first fetch gets it,
        # so a replayed or doubled webhook can never email it twice.
        # What was approved is what the card showed: a file changed since then is offered again on a new card, never sent.
        if (seal := store.get_seal(job_id)) and seal != store.seal_of(job_id, store.get_version(job_id)):
            raise HTTPException(status_code=409, detail="the saved draft changed after its card was posted")
        if not store.set_status(job_id, "sending"):
            raise HTTPException(status_code=409, detail=f"job is {store.get_status(job_id)}, not approved")
        return load_draft(job_id)  # read again: approving fixed the version, so this is the text on the card you tapped

    def load_meta(job_id: int, text: str) -> tuple[JobPost, JobRole]:
        """The extracted job and role for a draft; drafts made before redo existed are extracted again from the stored post."""
        path = store.folder(job_id, store.get_version(job_id)) / "meta.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf8"))
            return JobPost.model_validate(data["job"]), JobRole.model_validate(data["role"])
        try:
            job = extract_job(text, llm)
        except ExtractionError as exc:
            raise HTTPException(status_code=503, detail=f"could not read the post again: {exc}") from exc
        role = score_job(job).role
        if role is None:
            raise HTTPException(status_code=422, detail="the post no longer matches a role")
        return job, role

    @app.post("/jobs/{job_id}/redo", response_model=DraftOut, dependencies=[Depends(require_key)])
    def redo(job_id: int, req: RedoRequest) -> DraftOut:
        """Write this job's draft again with the owner's notes, trying a few times, and post a fresh card."""
        row = store.get_job(job_id)
        if row is None:
            raise HTTPException(status_code=404)
        if row["status"] != "drafted":
            raise HTTPException(status_code=409, detail=f"job is {row['status']}, not waiting for your tap")
        folder = out_dir / str(job_id)
        saved = folder / "notes.txt"
        notes = req.notes.strip() or (saved.read_text(encoding="utf8").strip() if saved.is_file() else "")
        if not notes:
            raise HTTPException(status_code=400, detail="no notes to use")
        with handling:
            if job_id in redoing:
                raise HTTPException(status_code=409, detail="this job is already being redone")
            redoing.add(job_id)
        try:
            job, role = load_meta(job_id, row["text"])
            folder.mkdir(parents=True, exist_ok=True)
            saved.write_text(notes, encoding="utf8")
            custom = None
            for attempt in range(max(settings.redo_attempts, 1)):
                try:
                    custom = write_application(profile, job, role, row["text"], llm, notes)
                except Exception as exc:  # noqa: BLE001 - counts as a failed try
                    print(f"redo writer failed for job {job_id}: {_brief(exc)}", flush=True)
                if custom is not None:
                    break
                if attempt < settings.redo_attempts - 1:
                    time.sleep(settings.redo_wait_seconds)
            if custom is None:
                raise HTTPException(status_code=503, detail="the writer could not make a clean draft (the AI service may be down)")
            version = next_version(job_id)
            email, files, draft = write_draft(job_id, version, job, role, row["text"], custom)
            if store.get_status(job_id) != "drafted":  # you tapped Send or Skip on the old card while it was working
                raise HTTPException(status_code=409, detail=f"job is {store.get_status(job_id)}, not waiting for your tap")
            if bot is not None:
                try:
                    seal = store.seal_of(job_id, version)
                    request_approval(bot, settings.telegram_chat_id, job_id, email.to, email.subject, email.body, files,
                                     extra=(f"{warned}\n\n" if (warned := saved_note(job_id)) else "")
                                           + f"Redone with your notes:\n{notes}\n\nCV summary for this job:\n{custom.summary}\n\n"
                                           + origin(row["source"], row["text"], job.apply_email), version=version,
                                     top=saved_fit_note(job_id), seal=seal)
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(status_code=502, detail="Telegram did not take the new card") from exc
            # Only now does the new draft replace the old one. Until here the old card sends exactly the text it shows.
            if not store.set_version(job_id, version, store.seal_of(job_id, version)):
                raise HTTPException(status_code=409, detail=f"job is {store.get_status(job_id)}: you already answered the old card")
            return draft
        finally:
            redoing.discard(job_id)

    @app.get("/files/{job_id}/{filename}", dependencies=[Depends(require_key)])
    def get_file(job_id: int, filename: str) -> FileResponse:
        folder = store.folder(job_id, store.get_version(job_id)).resolve()
        path = (folder / filename).resolve()
        if path.parent != folder or path.suffix != ".pdf" or not path.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(path, media_type="application/pdf", filename=filename)

    @app.post("/jobs/{job_id}/status", dependencies=[Depends(require_key)])
    def set_status(job_id: int, update: StatusUpdate) -> dict:
        if store.get_status(job_id) is None:
            raise HTTPException(status_code=404)
        if not store.set_status(job_id, update.status):
            raise HTTPException(status_code=409, detail=f"cannot move a {store.get_status(job_id)} job to {update.status}")
        if update.status == "failed":
            report_failed_send(job_id)
        else:
            draft = load_draft(job_id)
            tell_owner(f"✅ Sent to {draft.to if draft else f'job {job_id}'}")
        return {"ok": True}

    return app
