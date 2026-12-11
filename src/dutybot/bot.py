"""Telegram side (aiogram): duty control in the admin group, all of it private.

/duty is an ephemeral command (Bot API 10.2+): the user's message is invisible
to others and the bot answers with a personal panel (status + buttons) that only
the sender sees. A button opens its menu as the next ephemeral message; after
the action the menu disappears and the panel shows the new status. Only the
outcome ("🔁 Иван — на дежурстве до …") is posted to the chat.

Every change goes through Duty.commit(): expire finished marks, compute the plan,
write inputs and plan to AstDB, post short notes. A single timer wakes the bot at
the next moment the plan changes by itself (end of a taken duty, a return date,
the weekly rotation switch). SIGHUP re-reads AstDB (used by the `duty` console
command).
"""
from __future__ import annotations

import asyncio
import calendar
import html
import datetime as dt
import logging
import signal
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (BotCommand, BotCommandScopeChat, CallbackQuery, EphemeralMessageParameters, ReplyParameters,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message, User)

from . import logic
from .ami import AMI
from .config import env, load_config
from .store import Store

log = logging.getLogger("dutybot")
HTML = "HTML"
MONTHS = ("", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
          "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def pack(buttons, per_row: int = 3):
    """Lay buttons out in rows of per_row: fewer rows, smaller menu."""
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


MAIN_KB = kb([
    [btn("🙋 Дежурство", "take"), btn("🏖 Не на связи", "away")],
    [btn("✅ Я на связи", "back"), btn("🔄 Обновить", "refresh"), btn("ℹ️", "help")],
])

def help_text(cfg: logic.Config) -> str:
    rot = " → ".join(html.escape(cfg.people[x].name) for x in cfg.rotation)
    ws, wk = f"{logic.WORK_START:%H:%M}", f"{logic.WEEK_START:%H:%M}"
    hours = f" — вне {html.escape(cfg.work_hours)}" if cfg.work_hours else ""
    queues = ("Днём звонки идут в очереди; кто «не на связи», тот в очередях на паузе — "
              "его рабочий телефон не звонит.") if cfg.day_queues else "Днём звонки идут как обычно."
    return f"""<b>Как работают дежурства</b>

<b>Когда:</b> нерабочее время{hours}. {queues}

<b>Кто дежурит</b> (по порядку):
1. Тот, кто взял или кому назначили дежурство, — пока срок не истёк.
2. Иначе — по ротации, по неделям: {rot}; смена в пн {wk}.
3. Если дежурный по ротации не на связи — следующий из ротации (подмена).
4. Если вся ротация не на связи — дежурного нет, звоним всем, кто на связи.

<b>Как звоним:</b> сначала дежурному; если не ответил — в чат 🆘 и звонок всем, кто на связи. Кто «не на связи» — не звоним и не тегаем.

<b>Сроки:</b>
• «до утра» — до ближайших пн–пт {ws}; «до конца недели» — до пн {wk};
• «не на связи до даты» — человек возвращается в {ws} этого дня; «без срока» — до ✅;
• отметка «не на связи» снимает взятое дежурство; не на связи взять дежурство нельзя.

<b>Кнопки</b> может нажимать любой из дежурных и менеджеры — за себя и за коллег; в чат пишется итог.

<b>Если бот упал:</b> план в АТС действует до ближайшей смены (конец дежурства, возврат, смена недели); после этого АТС звонит всем."""
CANCEL = btn("✖", "x")


class Duty:
    def __init__(self, bot: Bot, cfg: logic.Config, store: Store, chat_id: int):
        self.bot, self.cfg, self.store, self.chat_id = bot, cfg, store, chat_id
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.state = logic.State()
        self.plan: logic.Plan | None = None
        self.panels: dict[int, int] = {}   # user id -> ephemeral id of their latest panel
        self.task: asyncio.Task | None = None
        self.pending: list[str] = []
        self.retry_at: float | None = None

    def name(self, slug: str) -> str:
        return self.cfg.people[slug].name

    def who(self, user: User | None) -> tuple[bool, str | None]:
        """(allowed, own slug). Managers are allowed but have no slug."""
        if user is None:
            return False, None
        username = (user.username or "").lower()
        for p in self.cfg.people.values():
            if p.tg.lower() == username:
                return True, p.slug
        return username in self.cfg.managers, None

    def status_text(self) -> str:
        return logic.render_panel(self.cfg, self.state, self.plan, int(time.time()))

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        await self.bot.set_my_commands(
            [BotCommand(command="duty", description="Дежурства: панель с кнопками (видна только вам)",
                        is_ephemeral=True)],
            scope=BotCommandScopeChat(chat_id=self.chat_id))
        await self.reload(notify=False)
        self.task = asyncio.create_task(self.scheduler())
        asyncio.get_running_loop().add_signal_handler(
            signal.SIGHUP, lambda: asyncio.create_task(self.safe_reload()))

    async def safe_reload(self) -> None:
        try:
            await self.reload(notify=True)
        except Exception:
            log.exception("reload after SIGHUP failed")

    async def reload(self, notify: bool) -> None:
        async with self.lock:
            old = self.state
            self.state = await self.store.load(self.cfg)
            notes = logic.diff_notes(self.cfg, old, self.state, "из консоли", int(time.time())) if notify else []
        await self.commit(notes)

    async def change(self, mutate, note: str) -> None:
        async with self.lock:
            mutate(self.state)
        await self.commit([note])

    async def commit(self, notes: list[str]) -> None:
        async with self.lock:
            now = int(time.time())
            notes = notes + logic.expire(self.cfg, self.state, now)
            self.plan = logic.plan(self.cfg, self.state, now)
            await self.store.save(self.cfg, self.state, self.plan)
        # AstDB is already up to date; Telegram failures must not undo that.
        # Unsent notes wait for the next commit (button press or timer).
        for note in notes:  # the log keeps real changes only: duty, away, back
            log.info("change: %s", note)
        self.pending += notes
        try:
            while self.pending:
                await self.bot.send_message(chat_id=self.chat_id, text=self.pending[0], disable_notification=True)
                self.pending.pop(0)
        except TelegramAPIError as e:
            log.warning("Telegram unavailable, will retry: %s", e)
            self.retry_at = time.time() + 60
        self.wake.set()

    async def scheduler(self) -> None:
        while True:
            self.wake.clear()
            due = [self.plan.next_change] if self.plan else [time.time() + 60]
            if self.retry_at:
                due.append(self.retry_at)
                self.retry_at = None
            delay = max(0.0, min(due) - time.time())
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay + 1)
                continue  # something changed: recompute the delay
            except asyncio.TimeoutError:
                pass
            try:
                await self.commit([])
            except Exception:
                log.exception("scheduled update failed, retrying in a minute")
                await asyncio.sleep(60)

    async def send_panel(self, cmd: Message) -> None:
        """Reply to the user's ephemeral /duty: allowed to any bot within 15 s (no admin rights needed)."""
        user_id = cmd.from_user.id
        msg = await self.bot.send_message(
            chat_id=self.chat_id, text=self.status_text(), parse_mode=HTML, reply_markup=MAIN_KB,
            reply_parameters=ReplyParameters(ephemeral_message_id=cmd.ephemeral_message_id),
            ephemeral_message_parameters=EphemeralMessageParameters(receiver_user_id=user_id))
        if msg.ephemeral_message_id:
            self.panels[user_id] = msg.ephemeral_message_id

    async def refresh_panel(self, user_id: int) -> None:
        eph = self.panels.get(user_id)
        if not eph:
            return
        try:
            await self.bot.edit_ephemeral_message_text(
                chat_id=self.chat_id, receiver_user_id=user_id, ephemeral_message_id=eph,
                text=self.status_text(), parse_mode=HTML, reply_markup=MAIN_KB)
        except TelegramBadRequest as e:
            if "not modified" not in str(e).lower():
                log.info("panel refresh failed: %s", e)
                self.panels.pop(user_id, None)


# --- menus ----------------------------------------------------------------
# Menus are ephemeral: only the person who opened them sees and presses them,
# so callback data carries no owner id.

def take_rows(duty: Duty, slug: str, now: int):
    rows = []
    if duty.state.take and duty.state.take[0] == slug and duty.state.take[1] > now:
        rows.append([btn("Сдать дежурство", f"tk:r:{slug}")])
    morning, week = logic.next_work_start(now), logic.next_week_start(now)
    opts = [btn(f"до утра ({logic.fmt_dt(morning)})", f"tk:m:{slug}")]
    if week > morning:  # from Friday evening the morning comes after the week switch
        opts.append(btn(f"до конца недели ({logic.fmt_dt(week)})", f"tk:w:{slug}"))
    rows.append(opts)
    rows.append([btn("✖ Отмена", "x")])
    return rows


def take_text(duty: Duty, slug: str, me: str | None, now: int) -> str:
    who = "ты дежуришь" if slug == me else f"{duty.name(slug)} дежурит"
    if duty.state.take and duty.state.take[0] == slug and duty.state.take[1] > now:
        return f"{who[0].upper()}{who[1:]} до {logic.fmt_dt(duty.state.take[1])}. Продлить или сдать?"
    return (f"{duty.name(slug)}, взять дежурство — до какого момента?" if slug == me
            else f"Назначить дежурным {duty.name(slug)} — до какого момента?")


def first_menu(duty: Duty, cmd: str, me: str | None, now: int):
    """(alert, text, rows) for the take/away/back buttons."""
    st = duty.state
    if cmd == "back":
        people = [x for x in duty.cfg.people if logic.is_away(st, x, now)]
    else:
        people = [x for x in duty.cfg.people if not logic.is_away(st, x, now)]
    people.sort(key=lambda x: x != me)
    if not people:
        return {"take": "Все не на связи — назначить некого.", "away": "Все и так не на связи.",
                "back": "Все и так на связи."}[cmd], "", []
    if cmd == "take" and people == [me]:
        return None, take_text(duty, me, me, now), take_rows(duty, me, now)
    release = []
    if cmd == "take" and st.take and st.take[1] > now:
        holder = st.take[0]
        after = logic.plan(duty.cfg, logic.without_take(st), now)
        nxt = (f"по ротации {duty.name(after.duty)}" if after.reason == "rotation"
               else f"подмена {duty.name(after.duty)}" if after.duty else "звоним всем")
        release = [[btn(f"↩ Снять с дежурства: {duty.name(holder)} → {nxt}", f"tk:r:{holder}")]]
    code, title = {"take": ("tp", "Кто дежурит?"), "away": ("aw", "Кого отметить «не на связи»?"),
                   "back": ("bk", "Кого вернуть на связь?")}[cmd]
    names = [btn(duty.name(x) + (" (я)" if x == me else ""), f"{code}:{x}") for x in people]
    return None, title, release + pack(names + [CANCEL])


def until_rows(slug: str, today: dt.date):
    tomorrow = today + dt.timedelta(days=1)
    monday = today + dt.timedelta(days=7 - today.weekday())
    return [
        [btn(f"до завтра ({logic.fmt_day(tomorrow)})", f"ad:{slug}:{tomorrow:%Y%m%d}"),
         btn(f"до пн ({logic.fmt_day(monday)})", f"ad:{slug}:{monday:%Y%m%d}")],
        [btn("📅 дата", f"ac:{slug}:{tomorrow:%Y%m}"), btn("без срока", f"ad:{slug}:-"), CANCEL],
    ]


def calendar_rows(slug: str, year: int, month: int, today: dt.date):
    rows = [[btn(f"{MONTHS[month]} {year}", "noop")],
            [btn(d, "noop") for d in logic.WEEKDAYS]]
    for week in calendar.monthcalendar(year, month):
        row = []
        for day in week:
            d = dt.date(year, month, day) if day else None
            if d and d > today:
                row.append(btn(str(day), f"ad:{slug}:{d:%Y%m%d}"))
            else:
                row.append(btn(str(day) if day else "·", "noop"))
        rows.append(row)
    first = dt.date(year, month, 1)
    prev = (first - dt.timedelta(days=1)).replace(day=1)
    nxt = (first + dt.timedelta(days=32)).replace(day=1)
    rows.append([
        btn("‹", f"ac:{slug}:{prev:%Y%m}") if prev >= today.replace(day=1) else btn("·", "noop"),
        btn("›", f"ac:{slug}:{nxt:%Y%m}"),
        CANCEL,
    ])
    return rows


# --- handlers ---------------------------------------------------------------

router = Router()


class Screen:
    """The presser's ephemeral message: their panel or a menu opened from it."""

    def __init__(self, duty: Duty, q: CallbackQuery):
        self.duty, self.q, self.uid = duty, q, q.from_user.id
        m = q.message
        self.eph_id = getattr(m, "ephemeral_message_id", None) if isinstance(m, Message) else None
        self.is_panel = self.eph_id is not None and duty.panels.get(self.uid) == self.eph_id

    async def show(self, text: str, rows, html: bool = False) -> None:
        """Menu step: edit the menu in place, or open it under the panel."""
        d = self.duty
        if self.eph_id and not self.is_panel:
            await d.bot.edit_ephemeral_message_text(
                chat_id=d.chat_id, receiver_user_id=self.uid, ephemeral_message_id=self.eph_id,
                text=text, parse_mode=HTML if html else None, reply_markup=kb(rows))
        else:
            # an ephemeral reply to the button press: shown to the presser only, no admin rights needed
            await d.bot.send_message(
                chat_id=d.chat_id, text=text, parse_mode=HTML if html else None, reply_markup=kb(rows),
                ephemeral_message_parameters=EphemeralMessageParameters(callback_query_id=self.q.id))

    async def close(self) -> None:
        """Remove the menu and show the current status on the panel."""
        if self.eph_id and not self.is_panel:
            try:
                await self.duty.bot.delete_ephemeral_message(
                    chat_id=self.duty.chat_id, receiver_user_id=self.uid, ephemeral_message_id=self.eph_id)
            except TelegramAPIError as e:
                log.info("ephemeral delete failed: %s", e)
        await self.duty.refresh_panel(self.uid)


@router.callback_query()
async def on_callback(q: CallbackQuery, duty: Duty) -> None:
    if q.message is None or q.message.chat.id != duty.chat_id:
        await q.answer()
        return
    data = q.data or ""
    if data == "noop":
        await q.answer()
        return
    allowed, me = duty.who(q.from_user)
    if not allowed:
        await q.answer("Нет доступа: тебя нет в списке дежурных.", show_alert=True)
        return

    parts = data.split(":")
    cmd = parts[0]
    now = int(time.time())
    today = logic.local(now).date()
    actor = duty.name(me) if me else f"@{q.from_user.username}"
    by = lambda slug: "" if slug == me else f" · отметка: {actor}"
    screen = Screen(duty, q)

    async def done(mutate, note: str) -> None:
        await q.answer("Готово")
        await duty.change(mutate, note)
        await screen.close()

    try:
        if cmd == "refresh":
            await q.answer("Обновлено")
            await duty.commit([])
            if screen.eph_id:
                duty.panels[screen.uid] = screen.eph_id
            await duty.refresh_panel(screen.uid)

        elif cmd == "help":
            await q.answer()
            await screen.show(help_text(duty.cfg), [[btn("✖ Закрыть", "x")]], html=True)

        elif cmd in ("take", "away", "back"):
            if screen.eph_id and not screen.is_panel:  # pressed on an older panel of theirs
                duty.panels[screen.uid] = screen.eph_id
                screen.is_panel = True
            alert, text, rows = first_menu(duty, cmd, me, now)
            if alert:
                await q.answer(alert, show_alert=True)
            else:
                await q.answer()
                await screen.show(text, rows)

        elif cmd == "tp":
            await q.answer()
            await screen.show(take_text(duty, parts[1], me, now), take_rows(duty, parts[1], now))

        elif cmd == "tk":
            mode, slug = parts[1], parts[2]
            if mode == "r":
                def mutate(s):
                    if s.take and s.take[0] == slug:
                        s.take = None
                after = logic.duty_label(duty.cfg, logic.without_take(duty.state), now)
                await done(mutate, f"🔁 {duty.name(slug)} — дежурство сдано{by(slug)}; {after}")
            elif logic.is_away(duty.state, slug, now):
                await q.answer(f"{duty.name(slug)} отмечен «не на связи».", show_alert=True)
            else:
                until = logic.next_work_start(now) if mode == "m" else logic.next_week_start(now)

                def mutate(s):
                    s.take = (slug, until)
                await done(mutate, f"🔁 {duty.name(slug)} — на дежурстве до {logic.fmt_dt(until)}{by(slug)}")

        elif cmd == "aw":
            await q.answer()
            await screen.show(f"{duty.name(parts[1])} не на связи — когда вернётся?", until_rows(parts[1], today))

        elif cmd == "ac":
            slug, ym = parts[1], parts[2]
            await q.answer()
            await screen.show(f"{duty.name(slug)} вернётся (выбери день):",
                              calendar_rows(slug, int(ym[:4]), int(ym[4:]), today))

        elif cmd == "ad":
            slug, value = parts[1], parts[2]
            day = None if value == "-" else dt.datetime.strptime(value, "%Y%m%d").date()
            if day is not None and day <= today:
                await q.answer("Дата должна быть позже сегодняшней.", show_alert=True)
                return

            def mutate(s):
                s.away[slug] = day
                if s.take and s.take[0] == slug:
                    s.take = None
            await done(mutate, f"🏖 {duty.name(slug)} — не на связи {logic.away_label(day)}{by(slug)}")

        elif cmd == "bk":
            slug = parts[1]

            def mutate(s):
                s.away.pop(slug, None)
            await done(mutate, f"✅ {duty.name(slug)} — снова на связи{by(slug)}")

        elif cmd == "x":
            await q.answer()
            await screen.close()

        else:
            await q.answer()
    except Exception:
        log.exception("callback %r failed", data)
        try:
            await q.answer("Не получилось — попробуй ещё раз чуть позже.", show_alert=True)
        except TelegramAPIError:
            pass


@router.message(Command("duty", "status"))
async def on_duty(msg: Message, duty: Duty) -> None:
    """Private copy of the panel, visible to the sender only."""
    if msg.chat.id != duty.chat_id or not duty.who(msg.from_user)[0]:
        return
    if not msg.ephemeral_message_id:
        log.info("/duty arrived as a regular message; the client may lack ephemeral commands")
        return
    await duty.send_panel(msg)


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)  # a line per update otherwise
    cfg = load_config(env("CONFIG", "/app/config.toml"))
    ami = AMI(env("AMI_HOST", "127.0.0.1"), int(env("AMI_PORT", "5038")), env("AMI_USER"), env("AMI_SECRET"))
    bot = Bot(env("BOT_TOKEN"))
    duty = Duty(bot, cfg, Store(ami), int(env("CHAT_ID")))
    dp = Dispatcher(duty=duty)
    dp.include_router(router)

    @dp.startup()
    async def on_startup() -> None:
        await duty.start()

    @dp.shutdown()
    async def on_shutdown() -> None:
        if duty.task:
            duty.task.cancel()

    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=["message", "callback_query"])


def main() -> None:
    asyncio.run(run())
