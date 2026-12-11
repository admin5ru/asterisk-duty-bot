# asterisk-duty-bot

**English** · [Русский](README.ru.md)

A Telegram bot for off-hours on-call duty on an Asterisk PBX. Admins manage duty from their Telegram group: take duty, assign it to a colleague, mark who is unavailable. The bot works out whom to ring and writes that plan to AstDB. The Asterisk dialplan only reads the plan.

The bot's interface is in Russian.

## Features

- **Weekly rotation.** The on-call person changes every week in a set order. If the person whose week it is is unavailable, the next one in the rotation covers.
- **Take or assign duty.** Choose "until morning" (until the next working day starts) or "until the end of the week". One button removes an assigned person, and duty goes back to the rotation.
- **Unavailable** (vacation, sick leave): until tomorrow, until Monday, until a date picked in a calendar, or with no end date. An unavailable person is not rung and not tagged in the chat. During the day their desk phone is paused in the queues.
- **Private menus.** The `/duty` command and all menus use Telegram ephemeral messages: only the person who opened them sees them. Only the outcome reaches the group chat, for example "🔁 Иван — на дежурстве до пн 14.12 09:30" ("Ivan is on duty until Mon 14.12 09:30").
- **No polling on a schedule.** The bot recomputes the plan on every action, and once at the moment of the next change: end of a duty, a return date, the weekly switch.
- **Fault tolerance.** Calls do not depend on the bot: Asterisk reads the plan from AstDB. The plan has an expiry time. If the bot is down and the plan has expired, the dialplan rings everyone on an emergency list.
- **Server console** for when Telegram is unavailable: `duty status | take | release | away | back`.
- A help page with the rules: the "ℹ️" button on the panel.

## How it works

```
Telegram group ──/duty, buttons──▶ bot ──AMI──▶ AstDB ◀──DB()── dialplan ──▶ call
               ◀──action outcome──                     (duty/*)
```

The bot talks to Asterisk only through AMI and only when something changes. Asterisk never calls the bot.

AstDB keys:

| Key | Written by | Value |
|---|---|---|
| `away/<slug>` | bot | unavailable: return date `YYYY-MM-DD`, or `-` for no end date |
| `take/<slug>` | bot | duty taken or assigned: end time as epoch |
| `duty/first` | bot | `Dial()` channels of the on-call person |
| `duty/ringall` | bot | channels of everyone available |
| `duty/line` | bot | line for the incoming-call notice ("🔔 дежурит …", "on duty: …") |
| `duty/sos` | bot | text sent when the on-call person does not answer (`~NL~` is a line break) |
| `duty/valid_until` | bot | epoch until which the plan is valid |

Who is on duty, in order:

1. The person who took duty or was assigned it, until it ends.
2. Otherwise the person whose week it is in the rotation.
3. If they are unavailable, the next person in the rotation.
4. If the whole rotation is unavailable, nobody is on duty and the call goes to everyone available.

Marking someone unavailable drops the duty they took. An unavailable person cannot take duty.

## Requirements

- Asterisk with AMI. Tested on Asterisk 22 with PJSIP.
- Docker with the Compose plugin.
- A Telegram bot and a group it is a member of. The bot needs no admin rights.
- Telegram ephemeral messages (Bot API 10.2+). The bot uses aiogram 3.34.
- To ring the on-call people's Telegram accounts you can use a Telegram ↔ SIP gateway such as [tg2sip-webrtc](https://github.com/xyhtac/tg2sip-webrtc). This is optional: `channels` takes any `Dial()` channels.

## Installation

1. **Telegram bot.** Create a bot with [@BotFather](https://t.me/BotFather) and add it to the group. You need the group id: a supergroup id starts with `-100`.

2. **AMI user.** AMI must listen on `127.0.0.1` only. Put [`examples/manager-dutybot.conf`](examples/manager-dutybot.conf) into `/etc/asterisk/manager.d/`, set the secret, then run `asterisk -rx "manager reload"`.

3. **Dialplan.** [`examples/extensions.conf`](examples/extensions.conf) has an example off-hours context that executes the plan, and a Telegram notification routine. List everyone from the config's `[people]` in `DUTY_EMERGENCY`: this is the emergency list used when the plan has expired.

4. **Daytime queues** (optional). To pause unavailable people, use dynamic queue members with `persistentmembers = yes`, as in [`examples/queues.conf`](examples/queues.conf). Asterisk then keeps the pause itself, and it survives a restart. Static members (`member =>` in the config) lose their pause on restart.

5. **Config and secrets:**
   ```
   cp config.example.toml config.toml     # people, rotation, managers, schedule
   cp .env.example .env && chmod 600 .env # bot token, group id, AMI secret
   ```

6. **Start.** The bot uses the host network (`network_mode: host`) to reach AMI on `127.0.0.1`. It opens no ports.
   ```
   docker compose up -d --build
   ```

If `/duty` does not show up in the "/" menu, restart the Telegram client: it caches the command list.

## Usage

Send `/duty` in the group. The command is ephemeral: only the bot sees it. The bot replies with a private panel showing the current status and buttons:

- **🙋 Дежурство** (duty): take it yourself, assign a colleague, or remove the assigned person;
- **🏖 Не на связи** (unavailable) and **✅ Я на связи** (available): for yourself or a colleague;
- **🔄 Обновить** (refresh), **ℹ️** (help).

People from `[people]` and managers (`managers`) can press the buttons. Managers can change anyone's status but are not on duty themselves. Users are matched by Telegram username, so they need one.

Server console. After a change the bot re-reads AstDB and posts the outcome to the chat:

```
docker compose exec bot duty status
docker compose exec bot duty take ivan morning|week
docker compose exec bot duty release
docker compose exec bot duty away ivan 2026-12-28   # no date = no end date
docker compose exec bot duty back ivan
```

The log (`docker compose logs bot`) holds only status changes and errors.

## Configuration

Everything is set in `config.toml`; see [`config.example.toml`](config.example.toml):

- `[people.<slug>]`: name, Telegram username and `Dial()` channels. The order of people is the ring order on the "ring everyone" step. `PJSIP/…` parts without `#` are treated as desk phones: these are what the bot pauses in `day_queues`.
- `rotation`: order of the weekly rotation.
- `managers`: Telegram usernames of people who can change anyone's status but are not on duty themselves.
- `day_queues`: daytime queues where the bot pauses unavailable people. Can be left empty.
- `[schedule]`:
  - `timezone` — time zone;
  - `work_start` — start of the working day (Mon–Fri): "until morning" ends and unavailable people return at this time;
  - `week_start` — time on Monday when the rotation switches;
  - `work_hours` — text for the help page. The dialplan decides what counts as off-hours.

Config values must not contain commas: they end up in `Gosub` arguments.

## Limitations

- One Telegram group per bot instance.
- Telegram does not guarantee delivery of ephemeral messages, especially to offline users. If the panel does not arrive, send `/duty` again.
- The bot's texts are in Russian and are not translated.

## Development

```
uv sync
uv run python tests/test_logic.py
```

The duty rules live in `src/dutybot/logic.py`: pure functions with no I/O, tested in `tests/`.

## License

[GNU AGPL-3.0](LICENSE). If you distribute a modified version, or run it as a service for other people, you must publish it under the same license.

If you need to use the bot without the AGPL obligations, for example in a closed commercial product, a commercial license is available on request to the repository author.
