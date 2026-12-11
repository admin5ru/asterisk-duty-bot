"""Console fallback: `duty status | take <slug> morning|week | release | away <slug> [YYYY-MM-DD] | back <slug>`.

Writes AstDB directly, then sends SIGHUP to the bot (PID 1 in the container)
so it re-reads AstDB and posts what changed to the chat.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import signal
import sys
import time

from . import logic
from .ami import AMI
from .config import env, load_config
from .store import Store

USAGE = __doc__.split("\n")[0]


async def run(args: list[str]) -> int:
    cfg = load_config(env("CONFIG", "/app/config.toml"))
    store = Store(AMI(env("AMI_HOST", "127.0.0.1"), int(env("AMI_PORT", "5038")),
                      env("AMI_USER"), env("AMI_SECRET")))
    state = await store.load(cfg)
    now = int(time.time())
    cmd = args[0] if args else "status"

    def need_slug(i: int) -> str:
        if len(args) <= i or args[i] not in cfg.people:
            raise SystemExit(f"name must be one of: {', '.join(cfg.people)}")
        return args[i]

    if cmd == "take":
        slug = need_slug(1)
        until = {"morning": logic.next_work_start, "week": logic.next_week_start}.get(args[2] if len(args) > 2 else "")
        if until is None:
            raise SystemExit("take <name> morning|week")
        state.away.pop(slug, None)
        state.take = (slug, until(now))
    elif cmd == "release":
        state.take = None
    elif cmd == "away":
        slug = need_slug(1)
        state.away[slug] = dt.date.fromisoformat(args[2]) if len(args) > 2 and args[2] != "-" else None
        if state.take and state.take[0] == slug:
            state.take = None
    elif cmd == "back":
        state.away.pop(need_slug(1), None)
    elif cmd != "status":
        raise SystemExit(USAGE)

    logic.expire(cfg, state, now)
    plan = logic.plan(cfg, state, now)
    if cmd != "status":
        await store.save(cfg, state, plan)
        try:
            os.kill(1, signal.SIGHUP)
        except OSError:
            print("bot not signalled (not running in its container?)", file=sys.stderr)
    text = logic.render_panel(cfg, state, plan, now)
    print(text.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", ""))
    print(f"\nduty/first   = {plan.first}\nduty/ringall = {plan.ringall}\nduty/line    = {plan.line}"
          f"\nduty/sos     = {plan.sos}\nvalid until  = {logic.fmt_dt(plan.valid_until)}")
    return 0


def main() -> None:
    sys.exit(asyncio.run(run(sys.argv[1:])))
