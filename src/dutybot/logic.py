"""Duty rules: who is on duty, whom to ring, what to post. Pure functions, no I/O.

Inputs (State) are what people set: who is away and until when, who took duty
and until when. The output (Plan) is what the dialplan reads from AstDB.
All times are epoch seconds; calendar rules use the local time zone set by
configure() (from the config's [schedule]).
"""
from __future__ import annotations

import datetime as dt
import html
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

# Defaults; configure() overrides them from the config file.
TZ = ZoneInfo("Europe/Moscow")
WORK_START = dt.time(9, 30)   # start of a working day (Mon-Fri)
WEEK_START = dt.time(3, 0)    # the weekly rotation switches on Monday at this time
# Week numbering: weeks counted from Monday 1969-12-29, so the parity matches
# the formula (EPOCH + 3 days) / 1 week that older dialplans used for rotation.
WEEK_REF = dt.date(1969, 12, 29)
GRACE = 300                   # the plan stays valid this long past its next change
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


@dataclass(frozen=True)
class Person:
    slug: str
    name: str
    tg: str          # Telegram username without @
    channels: str    # Dial() string for this person

    @property
    def desk(self) -> list[str]:
        """Phone interfaces (not the Telegram leg): what sits in the daytime queues."""
        return [c for c in self.channels.split("&") if c.startswith("PJSIP/") and "#" not in c]


@dataclass(frozen=True)
class Config:
    people: dict[str, Person]        # insertion order = ring order
    rotation: tuple[str, ...]        # weekly alternation
    managers: frozenset[str]         # lowercase usernames allowed to manage, not on duty
    day_queues: tuple[str, ...] = () # daytime queues where people away are paused
    work_hours: str = ""             # human-readable working hours, for the help


@dataclass
class State:
    away: dict[str, dt.date | None] = field(default_factory=dict)  # slug -> return date, None = no end
    take: tuple[str, int] | None = None                             # (slug, until)


@dataclass(frozen=True)
class Plan:
    duty: str | None
    reason: str          # "take" | "rotation" | "cover" | "none"
    first: str           # channels to ring first (duty person), "" if no duty
    ringall: str         # channels of everyone available, "" if nobody
    line: str            # line for the off-hours notice
    sos: str             # message when the duty person does not answer
    next_change: int     # when the plan may change by itself
    valid_until: int     # after this the dialplan treats the plan as stale


# --- time helpers ---------------------------------------------------------

def configure(tz: str | None = None, work_start: str | None = None, week_start: str | None = None) -> None:
    global TZ, WORK_START, WEEK_START
    if tz:
        TZ = ZoneInfo(tz)
    if work_start:
        WORK_START = dt.time.fromisoformat(work_start)
    if week_start:
        WEEK_START = dt.time.fromisoformat(week_start)


def local(epoch: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(epoch, TZ)


def at(day: dt.date, time: dt.time) -> int:
    return int(dt.datetime.combine(day, time, TZ).timestamp())


def return_time(day: dt.date) -> int:
    """A person marked away until `day` is back at the start of that day's work."""
    return at(day, WORK_START)


def week_monday(now: int) -> dt.date:
    """Monday of the rotation week that contains now."""
    t = local(now)
    monday = t.date() - dt.timedelta(days=t.weekday())
    if now < at(monday, WEEK_START):
        monday -= dt.timedelta(days=7)
    return monday


def week_index(now: int) -> int:
    return (week_monday(now) - WEEK_REF).days // 7


def next_week_start(now: int) -> int:
    return at(week_monday(now) + dt.timedelta(days=7), WEEK_START)


def next_work_start(now: int) -> int:
    """Next Mon-Fri WORK_START strictly after now."""
    day = local(now).date()
    for _ in range(8):
        if day.weekday() < 5 and at(day, WORK_START) > now:
            return at(day, WORK_START)
        day += dt.timedelta(days=1)
    raise AssertionError("unreachable")


def fmt_dt(epoch: int) -> str:
    t = local(epoch)
    return f"{WEEKDAYS[t.weekday()]} {t:%d.%m %H:%M}"


def fmt_day(day: dt.date) -> str:
    return f"{day:%d.%m}"


# --- rules ----------------------------------------------------------------

def is_away(state: State, slug: str, now: int) -> bool:
    if slug not in state.away:
        return False
    day = state.away[slug]
    return day is None or now < return_time(day)


def rotation_person(cfg: Config, now: int) -> str:
    return cfg.rotation[week_index(now) % len(cfg.rotation)]


def expire(cfg: Config, state: State, now: int) -> list[str]:
    """Drop finished marks from state; return chat notes about them."""
    notes = []
    for slug, day in list(state.away.items()):
        if day is not None and return_time(day) <= now:
            del state.away[slug]
            notes.append(f"✅ {cfg.people[slug].name} — снова на связи (срок отметки истёк)")
    if state.take:
        slug, until = state.take
        if until <= now:
            state.take = None
            notes.append(f"🔁 {cfg.people[slug].name} — дежурство закончилось; {duty_label(cfg, state, now)}")
        elif is_away(state, slug, now):
            state.take = None
    return notes


def plan(cfg: Config, state: State, now: int) -> Plan:
    people = cfg.people
    avail = [s for s in people if not is_away(state, s, now)]

    duty, reason = None, "none"
    if state.take and state.take[1] > now and state.take[0] in avail:
        duty, reason = state.take[0], "take"
    else:
        primary = rotation_person(cfg, now)
        if primary in avail:
            duty, reason = primary, "rotation"
        else:
            cover = next((s for s in cfg.rotation if s in avail), None)
            if cover:
                duty, reason = cover, "cover"

    first = people[duty].channels if duty else ""
    ringall = "&".join(people[s].channels for s in avail)

    if duty:
        p = people[duty]
        line = f"🔔 дежурит {p.name} @{p.tg}" + (" (подмена)" if reason == "cover" else "")
        others = [people[s] for s in avail if s != duty]
        help_ = (" ".join(f"@{o.tg}" for o in others) + " подхватите звонок!") if others \
            else "резерва нет — остальные не на связи"
        sos = f"🆘 Дежурный не отвечает — {p.name}~NL~{help_}"
    else:
        line = "⚠️ дежурные не на связи — звоним всем" if avail else "⚠️ все админы не на связи"
        sos = ""

    events = [next_week_start(now)]
    if reason == "take":
        events.append(state.take[1])
    events += [return_time(d) for d in state.away.values() if d is not None and return_time(d) > now]
    next_change = min(events)
    return Plan(duty, reason, first, ringall, line, sos, next_change, next_change + GRACE)


def duty_label(cfg: Config, state: State, now: int) -> str:
    """Who is on duty under this state, for chat notes."""
    p = plan(cfg, state, now)
    if not p.duty:
        return "дежурного нет — звоним всем, кто на связи"
    how = {"take": "взял дежурство", "rotation": "по ротации", "cover": "подмена"}[p.reason]
    return f"дежурит {cfg.people[p.duty].name} ({how})"


def without_take(state: State) -> State:
    return State(away=dict(state.away), take=None)


def diff_notes(cfg: Config, old: State, new: State, source: str, now: int) -> list[str]:
    """Notes about changes made outside the bot (e.g. from the console)."""
    notes = []
    for slug, p in cfg.people.items():
        if slug in new.away and (slug not in old.away or old.away[slug] != new.away[slug]):
            notes.append(f"🏖 {p.name} — не на связи {away_label(new.away[slug])} ({source})")
        elif slug in old.away and slug not in new.away:
            notes.append(f"✅ {p.name} — снова на связи ({source})")
    if new.take != old.take:
        if new.take:
            notes.append(f"🔁 {cfg.people[new.take[0]].name} — дежурство до {fmt_dt(new.take[1])} ({source})")
        elif old.take:
            notes.append(f"🔁 {cfg.people[old.take[0]].name} — дежурство сдано ({source}); "
                         f"{duty_label(cfg, new, now)}")
    return notes


def away_label(day: dt.date | None) -> str:
    return "без срока" if day is None else f"до {fmt_day(day)} (вернётся {fmt_day(day)} утром)"


def render_panel(cfg: Config, state: State, p: Plan, now: int) -> str:
    e = html.escape
    people = cfg.people
    if p.duty:
        how = {
            "take": f"взято до {fmt_dt(state.take[1])}" if state.take else "",
            "rotation": "по ротации",
            "cover": f"подмена; по ротации — {e(people[rotation_person(cfg, now)].name)}",
        }[p.reason]
        duty = f"🔔 Дежурит: <b>{e(people[p.duty].name)}</b> ({how})"
    elif p.ringall:
        duty = "🔔 Дежурного нет — ночью звоним всем, кто на связи"
    else:
        duty = "🔔 Дежурного нет — <b>все не на связи!</b>"

    away = [f"{e(people[s].name)} ({'без срока' if d is None else 'вернётся ' + fmt_day(d)})"
            for s, d in state.away.items() if is_away(state, s, now)]
    away_line = "🏖 Не на связи: " + ", ".join(away) if away else "🏖 Все на связи"
    rot = f"🔁 Ротация: неделя — {e(people[rotation_person(cfg, now)].name)}, смена {fmt_dt(next_week_start(now))}"
    return "\n".join([
        "<b>Дежурство в нерабочее время</b>", "", duty, away_line, rot, "",
        f"<i>обновлено {fmt_dt(now)}</i>",
    ])
