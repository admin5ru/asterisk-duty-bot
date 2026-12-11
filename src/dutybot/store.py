"""AstDB layout used by the bot.

Inputs (set by people through the bot or the console):
  away/<slug>   return date YYYY-MM-DD, or "-" for no end date
  take/<slug>   epoch until which <slug> took duty (at most one key)
Output (read by the off-hours dialplan context):
  duty/first, duty/ringall, duty/line, duty/sos, duty/valid_until
Daytime queues (config day_queues): desk phones of people away are paused
(QueuePause, reason "away") and unpaused when they are back. The members are
dynamic with persistentmembers = yes, so Asterisk itself keeps the pause in
AstDB (Queue/PersistentMembers) across restarts.
"""
from __future__ import annotations

import datetime as dt

from .ami import AMI
from .logic import Plan, Config, State


def _parse_day(value: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None  # "-" or anything else (e.g. the old "1") means no end date


class Store:
    def __init__(self, ami: AMI):
        self.ami = ami

    async def load(self, cfg: Config) -> State:
        state = State()
        async with self.ami.session() as s:
            for slug in cfg.people:
                value = await s.get("away", slug)
                if value is not None:
                    state.away[slug] = _parse_day(value)
                value = await s.get("take", slug)
                if value is not None and value.isdigit():
                    if state.take is None or int(value) > state.take[1]:
                        state.take = (slug, int(value))
        return state

    async def save(self, cfg: Config, state: State, plan: Plan) -> None:
        async with self.ami.session() as s:
            for slug in cfg.people:
                if slug in state.away:
                    day = state.away[slug]
                    await s.put("away", slug, day.isoformat() if day else "-")
                else:
                    await s.delete("away", slug)
                if state.take and state.take[0] == slug:
                    await s.put("take", slug, str(state.take[1]))
                else:
                    await s.delete("take", slug)
            for key in ("first", "ringall", "line", "sos"):
                value = getattr(plan, key)
                if value:
                    await s.put("duty", key, value)
                else:
                    await s.delete("duty", key)
            await s.put("duty", "valid_until", str(plan.valid_until))
            for slug, person in cfg.people.items():
                for iface in person.desk:
                    for queue in cfg.day_queues:
                        await s.queue_pause(queue, iface, slug in state.away, "away")
