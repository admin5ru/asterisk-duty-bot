import datetime as dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dutybot import logic  # noqa: E402
from dutybot.config import load_config  # noqa: E402

R = load_config(str(Path(__file__).resolve().parents[1] / "config.example.toml"))
T = lambda s: int(dt.datetime.fromisoformat(s).replace(tzinfo=logic.TZ).timestamp())
NOW = T("2026-12-10 21:00")  # Thursday


def test_rotation_matches_old_dialplan():
    # the old dialplan announced the second rotation person on 10.12
    assert logic.rotation_person(R, NOW) == "petr"
    assert logic.fmt_dt(logic.next_week_start(NOW)) == "пн 14.12 03:00"
    assert logic.rotation_person(R, T("2026-12-14 03:00")) == "ivan"
    assert logic.rotation_person(R, T("2026-12-14 02:59")) == "petr"


def test_next_work_start():
    assert logic.fmt_dt(logic.next_work_start(NOW)) == "пт 11.12 09:30"
    assert logic.fmt_dt(logic.next_work_start(T("2026-12-11 20:00"))) == "пн 14.12 09:30"
    assert logic.fmt_dt(logic.next_work_start(T("2026-12-14 08:00"))) == "пн 14.12 09:30"
    assert logic.fmt_dt(logic.next_work_start(T("2026-12-14 12:00"))) == "вт 15.12 09:30"


def test_nobody_away():
    p = logic.plan(R, logic.State(), NOW)
    assert (p.duty, p.reason) == ("petr", "rotation")
    assert p.first == R.people["petr"].channels
    assert p.ringall.count("PJSIP/") == 6
    assert p.line == "🔔 дежурит Пётр @petr_example"
    assert p.sos == "🆘 Дежурный не отвечает — Пётр~NL~@ivan_example @maria_example подхватите звонок!"
    assert p.next_change == logic.next_week_start(NOW)
    assert p.valid_until == p.next_change + logic.GRACE


def test_cover_when_rotation_person_away():
    p = logic.plan(R, logic.State(away={"petr": None}), NOW)
    assert (p.duty, p.reason) == ("ivan", "cover")
    assert "PJSIP/101" not in p.ringall  # petr is away
    assert p.sos.endswith("@maria_example подхватите звонок!")
    assert p.line.endswith("(подмена)")


def test_both_rotation_away_today():
    s = logic.State(away={"ivan": dt.date(2026, 12, 28), "petr": None})
    p = logic.plan(R, s, NOW)
    assert p.duty is None and p.first == "" and p.sos == ""
    assert p.ringall == R.people["maria"].channels
    assert p.line == "⚠️ дежурные не на связи — звоним всем"


def test_take_duty_until_morning():
    s = logic.State(away={"ivan": dt.date(2026, 12, 28), "petr": None},
                    take=("maria", logic.next_work_start(NOW)))
    p = logic.plan(R, s, NOW)
    assert (p.duty, p.reason) == ("maria", "take")
    assert p.sos.endswith("резерва нет — остальные не на связи")
    assert p.next_change == T("2026-12-11 09:30")  # take ends before the week switch


def test_take_ignored_when_taker_away():
    s = logic.State(away={"maria": None}, take=("maria", NOW + 3600))
    p = logic.plan(R, s, NOW)
    assert p.duty == "petr"
    assert logic.expire(R, s, NOW) == [] and s.take is None


def test_everyone_away():
    s = logic.State(away={k: None for k in R.people})
    p = logic.plan(R, s, NOW)
    assert p.duty is None and p.ringall == "" and p.line == "⚠️ все админы не на связи"


def test_expire_return_date_and_take():
    s = logic.State(away={"ivan": dt.date(2026, 12, 28)}, take=("maria", T("2026-12-28 09:00")))
    notes = logic.expire(R, s, T("2026-12-28 09:31"))
    assert s.away == {} and s.take is None and len(notes) == 2
    assert logic.is_away(logic.State(away={"ivan": dt.date(2026, 12, 28)}), "ivan", T("2026-12-28 09:29"))


def test_return_date_is_a_scheduled_change():
    s = logic.State(away={"ivan": dt.date(2026, 12, 12)})
    assert logic.plan(R, s, NOW).next_change == T("2026-12-12 09:30")


def test_panel_renders():
    s = logic.State(away={"ivan": dt.date(2026, 12, 28), "petr": None}, take=("maria", T("2026-12-11 09:30")))
    text = logic.render_panel(R, s, logic.plan(R, s, NOW), NOW)
    assert "Дежурит: <b>Мария</b> (взято до пт 11.12 09:30)" in text
    assert "Не на связи: Пётр (без срока), Иван (вернётся 28.12)" in text or \
           "Не на связи: Иван (вернётся 28.12), Пётр (без срока)" in text


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
