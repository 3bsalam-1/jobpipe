import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from jobpipe.store import Store

_TITLES = {"ai_engineer": "AI Engineer", "cv_engineer": "Computer Vision Engineer", "ai_instructor": "AI Instructor"}


def day_bounds_utc(local_date: date, tz: ZoneInfo) -> tuple[str, str]:
    start = datetime.combine(local_date, time.min, tzinfo=tz)
    end = datetime.combine(local_date + timedelta(days=1), time.min, tzinfo=tz)
    return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()


def _whatsapp_gaps(data_dir: Path, since: str) -> list[str]:
    """Channels where the WhatsApp reader could not read back far enough, as it noted them (whatsapp/lib.js, noteGap)."""
    try:
        noted = json.loads((data_dir / "whatsapp" / "gaps.json").read_text(encoding="utf8"))
        return sorted({str(g["channel"])[:60] for g in noted if isinstance(g, dict) and datetime.fromisoformat(g["at"]) >= datetime.fromisoformat(since)})
    except (OSError, ValueError, KeyError, TypeError):
        return []


def build_summary(store: Store, local_date: date, tz: ZoneInfo, since: datetime | None = None, until: datetime | None = None) -> str:
    """The calendar day, or the time from `since` to `until` when both are given."""
    bounds = (since.astimezone(timezone.utc).isoformat(), until.astimezone(timezone.utc).isoformat()) if since and until else day_bounds_utc(local_date, tz)
    stats = store.day_stats(*bounds)
    by = stats["by_status"]
    seen = sum(by.values())
    manual = by.get("manual", 0)
    waiting_for_room = by.get("capped", 0)
    drafts = seen - manual - sum(by.get(s, 0) for s in ("skipped", "failed", "capped", "processing"))
    lines = [
        f"Daily summary, {local_date:%a %d %b}",
        f"Posts seen: {seen}",
        f"Drafts made: {drafts}",
        f"Sent: {len(stats['sent'])}",
        f"Skipped: {by.get('skipped', 0)}",
        f"Failed: {by.get('failed', 0)}",
    ]
    if manual:
        lines.insert(3, f"Apply manually: {manual}")
    if waiting_for_room:
        lines.append(f"Over today's limit, will be tried again: {waiting_for_room}")
    if stats["boards"]:
        lines.append("Job boards: " + ", ".join(f"{name} {n}" for name, n in stats["boards"]))
    for category, email in stats["sent"]:
        lines.append(f"  • {_TITLES.get(category, category or 'Job')} → {email}")
    if quiet := store.quiet_sources():
        lines.append("Quiet for a day (check them if that is unusual): " + ", ".join(
            f"{source.removeprefix('board:')} (last {datetime.fromisoformat(last).astimezone(tz):%d %b %H:%M})" for source, last in quiet))
    if gaps := _whatsapp_gaps(store.data_dir, bounds[0]):
        lines.append("WhatsApp: older posts may be missing after a break in " + ", ".join(gaps) + ". Scroll back there if you want to be sure.")
    if stats["waiting"]:
        lines.append(f"Waiting for your tap: {stats['waiting']}")
    return "\n".join(lines)


def maybe_send_summary(store: Store, bot, chat_id: int, now_utc: datetime, tz: ZoneInfo, hour: int, state_path: Path) -> bool:
    """Send today's summary once, after `hour` local time. The date is recorded only after Telegram accepts it."""
    local = now_utc.astimezone(tz)
    today = local.date().isoformat()
    if local.hour < hour:
        return False
    state_path = Path(state_path)
    last = state_path.read_text(encoding="utf8").split() if state_path.exists() else []  # the day, then the exact time
    if last and last[0] == today:
        return False
    since = datetime.combine(local.date() - timedelta(days=1), time(hour), tzinfo=tz)
    if last:  # everything since the last summary, so the late evening is not left out
        since = datetime.fromisoformat(last[1]) if len(last) > 1 else datetime.combine(date.fromisoformat(last[0]), time(hour), tzinfo=tz)
    bot.send_message(chat_id, build_summary(store, local.date(), tz, since, now_utc))
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(f"{today}\n{now_utc.isoformat()}", encoding="utf8")
    return True
