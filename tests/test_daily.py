"""The daily status card (src/opsagent/daily.py). No network, no database: every source is a fake."""

import os
from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from opsagent import daily
from opsagent.daily import build, next_run, parse_at, runs_item
from opsagent.rules import Policy

CHI = ZoneInfo("America/Chicago")
DU = SimpleNamespace(total=100, used=41, free=59)
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)  # 06:00 in Chicago (CST, UTC-6)


# ---- when ----

def test_later_today_when_the_time_has_not_come():
    assert next_run(NOW, parse_at("07:30"), CHI) == datetime(2026, 12, 14, 13, 30, tzinfo=UTC)


def test_tomorrow_when_the_time_has_passed_or_is_now():
    after = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)  # 08:00 in Chicago
    assert next_run(after, parse_at("07:30"), CHI) == datetime(2026, 12, 15, 13, 30, tzinfo=UTC)
    exactly = datetime(2026, 12, 14, 13, 30, tzinfo=UTC)
    assert next_run(exactly, parse_at("07:30"), CHI) == datetime(2026, 12, 15, 13, 30, tzinfo=UTC), "never twice"


def test_the_local_time_holds_across_daylight_saving():
    """2027-03-14 the clocks spring forward: 07:30 local is 13:30 UTC the day before and 12:30 UTC that day."""
    sat = datetime(2027, 3, 13, 14, 0, tzinfo=UTC)  # 08:00 CST on Saturday
    assert next_run(sat, parse_at("07:30"), CHI) == datetime(2027, 3, 14, 12, 30, tzinfo=UTC)
    fall = datetime(2027, 11, 6, 13, 0, tzinfo=UTC)  # 08:00 CDT, the day before the clocks fall back
    assert next_run(fall, parse_at("07:30"), CHI) == datetime(2027, 11, 7, 13, 30, tzinfo=UTC)


def test_a_time_the_clock_skips_still_runs_that_day():
    sat = datetime(2027, 3, 13, 14, 0, tzinfo=UTC)
    when = next_run(sat, parse_at("02:30"), CHI)  # 02:30 doesn't exist on 2027-03-14 in Chicago
    assert when.astimezone(CHI).date().isoformat() == "2027-03-14"


@pytest.mark.parametrize("bad", ["7.30", "24:00", "07:60", "", "seven"])
def test_a_bad_time_is_refused(bad):
    with pytest.raises(ValueError, match="DAILY_AT"):
        parse_at(bad)


def test_settings_default_to_half_past_seven_in_chicago(monkeypatch):
    monkeypatch.delenv("DAILY_AT", raising=False)
    monkeypatch.delenv("DAILY_TZ", raising=False)
    at, tz = daily.settings()
    assert (at.hour, at.minute, str(tz)) == (7, 30, "America/Chicago")


# ---- what ----

def fake_proc(tmp_path, avail_kb=2_500_000, total_kb=3_800_000, up=200_000.0):
    (tmp_path / "uptime").write_text(f"{up} 100.0\n")
    (tmp_path / "meminfo").write_text(f"MemTotal: {total_kb} kB\nMemFree: 1000 kB\nMemAvailable: {avail_kb} kB\n")
    return str(tmp_path)


class FakeGateway:
    token = "t"

    def __init__(self, containers=(), down=False):
        self.containers, self.down = list(containers), down

    def list_tools(self):
        if self.down:
            raise ConnectionError("refused")
        return ["list_containers", "prod_list_containers", "prod_get_container", "prod_get_logs"]

    def call(self, tool, args):
        if self.down:
            raise ConnectionError("refused")
        assert tool == "prod_list_containers"
        return self.containers


WATCHED = Policy(watch_images=["acme/*"])
HEALTHY = [{"name": "api", "image": "acme/api:1", "status": "running", "health": "healthy"},
           {"name": "job", "image": "acme/job:1", "status": "exited", "exit_code": 0},
           {"name": "other", "image": "nginx:1", "status": "restarting"}]


def card(tmp_path, monkeypatch, gw, probe=lambda: "bedrock:some-model", **kw):
    monkeypatch.setattr(daily, "database_item", lambda dsn: daily.Item("Database", "answers"))
    monkeypatch.setattr(daily.shutil, "disk_usage", lambda root: DU)  # the test box's own disk mustn't matter
    return build(gw=gw, host="prod", dsn=None, policy=WATCHED, probe=probe, now=NOW, proc=fake_proc(tmp_path), root=os.getcwd(), **kw)


def test_all_good(tmp_path, monkeypatch):
    text = card(tmp_path, monkeypatch, FakeGateway(HEALTHY))
    lines = text.split("\n\n")
    assert lines[0] == "✅ All good · prod daily status"
    assert lines[1] == "✅ Runner: up 2 d 7 h; disk 41% used; memory 2.4 of 3.6 GB available"
    assert lines[2] == "✅ Gateway: answers (4 tools)"
    assert "✅ prod: 3 containers, 2 watched (acme/*): 1 running; 1 stopped cleanly; none in trouble" in lines
    assert any(s.startswith("✅ Model: bedrock:some-model answered in ") for s in lines)
    assert lines[-1] == "Read-only: this report changed nothing."
    assert "other" not in text, "a container outside watch_images isn't reported"


def test_problems_are_counted_in_the_title_and_named(tmp_path, monkeypatch):
    bad = HEALTHY + [{"name": "billing", "image": "acme/billing:2", "status": "restarting", "health": "none"}]

    def no_model():
        raise TimeoutError()

    text = card(tmp_path, monkeypatch, FakeGateway(bad), probe=no_model)
    lines = text.split("\n\n")
    assert lines[0] == "⚠️ 2 things need a look · prod daily status"
    assert lines[1].startswith("⚠️ prod: ") and lines[1].endswith("in trouble: billing (restarting)"), "problems first"
    assert lines[2] == "⚠️ Model: no model answered (TimeoutError); alerts go out with plain explanations"
    assert lines[3].startswith("✅ Runner: "), "then what's fine, in the usual order"


def test_one_problem_reads_as_one_thing(tmp_path, monkeypatch):
    def no_model():
        raise TimeoutError()

    assert card(tmp_path, monkeypatch, FakeGateway(HEALTHY), probe=no_model).startswith("⚠️ 1 thing needs a look · ")


def test_a_failing_check_does_not_stop_the_card(tmp_path, monkeypatch):
    text = card(tmp_path, monkeypatch, FakeGateway(down=True))
    assert text.startswith("⚠️ 2 things need a look · prod daily status")
    assert "⚠️ Gateway: couldn't check (ConnectionError)" in text
    assert "⚠️ prod: couldn't check (ConnectionError)" in text
    assert "✅ Runner: up" in text and "✅ Model: bedrock:some-model" in text


def test_low_memory_or_full_disk_needs_a_look(tmp_path, monkeypatch):
    monkeypatch.setattr(daily.shutil, "disk_usage", lambda root: DU)
    assert daily.runner(fake_proc(tmp_path), os.getcwd()).ok
    assert not daily.runner(fake_proc(tmp_path, avail_kb=200_000), os.getcwd()).ok
    monkeypatch.setattr(daily.shutil, "disk_usage", lambda root: SimpleNamespace(total=100, used=95, free=5))
    item = daily.runner(fake_proc(tmp_path), os.getcwd())
    assert not item.ok and item.line().startswith("⚠️ Runner: ") and item.line().endswith("disk 95% used; memory 2.4 of 3.6 GB available")


def test_the_last_day_lists_live_incidents_and_counts_tests_apart():
    live = {"live": True, "host": "prod", "container": "billing", "category": "crash_loop", "proposal": "restart",
            "status": "done"}
    test = {"live": False, "container": "your-app", "category": "crash_loop", "proposal": "rollback", "status": "done"}
    assert runs_item([]).line() == "✅ Last 24 h: quiet, no incidents"
    assert runs_item([test]).line() == "✅ Last 24 h: quiet, no incidents (and 1 test run)"
    item = runs_item([live, test])
    assert item.ok and item.line() == ("✅ Last 24 h: 1 incident (and 1 test run): prod: billing, crash loop, "
                                       "proposal restart, done")
    assert not runs_item([{**live, "status": "waiting for approval"}]).ok


def test_a_run_that_found_its_container_healthy_is_not_an_incident():
    fine = {"live": True, "host": "prod", "container": "web", "category": "healthy", "proposal": None, "status": "done"}
    live = {"live": True, "host": "prod", "container": "billing", "category": "crash_loop", "proposal": "restart",
            "status": "done"}
    assert runs_item([fine]).line() == "✅ Last 24 h: quiet, no incidents; 1 run found nothing wrong (prod: web)"
    assert runs_item([live, fine, {**fine, "container": "api"}]).line() == (
        "✅ Last 24 h: 1 incident: prod: billing, crash loop, proposal restart, done. "
        "2 runs found nothing wrong (prod: web, prod: api)")


def test_the_model_probe_carries_no_container_data(monkeypatch):
    seen = []

    class Chain:
        def invoke(self, messages):
            seen.append(messages)
            return type("R", (), {"response_metadata": {"model_id": "m1"}})()

    monkeypatch.setattr("opsagent.explain.model_chain", lambda: (Chain(), ["ollama:x", "bedrock:m1"]))
    assert daily.model_probe(timeout=5) == "m1"
    assert seen == [[("human", "Reply with the single word OK.")]]


# ---- posting ----

def test_once_posts_one_card_through_the_channel(monkeypatch):
    from opsagent import runs

    sent = []
    monkeypatch.setattr(runs, "notifier", lambda: type("N", (), {"name": "fake", "report": lambda self, t: sent.append(t)})())
    monkeypatch.setattr(runs, "gateway", lambda: None)
    monkeypatch.setattr(daily, "build", lambda **kw: "opsagent daily status: all good\n\nRunner: up")
    monkeypatch.delenv("OPSAGENT_REMOTE_HOST", raising=False)
    logs = []
    assert daily.daily(once=True, log=logs.append) == 0
    assert sent == ["opsagent daily status: all good\n\nRunner: up"] and logs == ["daily: status card sent (fake)"]


def test_no_channel_is_an_error_not_silence(monkeypatch):
    from opsagent import runs

    monkeypatch.setattr(runs, "notifier", lambda: None)
    logs = []
    assert daily.daily(once=True, log=logs.append) == 1 and "no chat channel" in logs[0]


def test_the_loop_waits_for_the_next_run_and_survives_a_failed_post(monkeypatch):
    monkeypatch.setenv("DAILY_AT", "07:30")
    monkeypatch.setenv("DAILY_TZ", "America/Chicago")
    clock = [NOW]
    waits, posts = [], []

    def sleep(seconds):
        waits.append(seconds)
        clock[0] = clock[0].fromtimestamp(clock[0].timestamp() + seconds, UTC)
        if len(waits) == 3:
            raise KeyboardInterrupt

    def post(log):
        posts.append(clock[0])
        if len(posts) == 1:
            raise RuntimeError("webhook down")
        return 0

    monkeypatch.setattr(daily, "post_once", post)
    logs = []
    with pytest.raises(KeyboardInterrupt):
        daily.daily(log=logs.append, sleep=sleep, now=lambda: clock[0])
    assert waits[:2] == [5400.0, 86400.0]  # 06:00 -> 07:30, then a day
    assert posts == [datetime(2026, 12, 14, 13, 30, tzinfo=UTC), datetime(2026, 12, 15, 13, 30, tzinfo=UTC)]
    assert logs[0] == "daily: next status card at 2026-12-14 07:30 CST"
    assert "daily: couldn't send the card: RuntimeError" in logs
