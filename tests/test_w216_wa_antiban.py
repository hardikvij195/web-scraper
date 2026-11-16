"""W216 (CRM T1580): blocklist, CRM refusal reasons, logout rest, pacer long pauses."""
from __future__ import annotations

from datetime import datetime, timezone

from webscraper import wa_budget as wb


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def test_blocklist_default_refuses_banned_oneplus(monkeypatch):
    monkeypatch.delenv("WA_NUMBER_BLOCKLIST", raising=False)
    b = wb.Budget(remote=lambda n, k: {"allowed": 10})
    ok, until, ev = b.take("oneplus_biz_9773603818")
    assert not ok and ev == "start" and until and until > b.now() + 365 * 86400
    assert b.cooling_until("oneplus_biz_9773603818")
    assert wb.is_blocked("oneplus_biz_9773603818") and not wb.is_blocked("poco_biz_9315646352")


def test_held_reason_is_honoured_even_with_cap_off(monkeypatch):
    monkeypatch.setenv("WA_NUMBER_CAP", "0")
    t = [1_000_000.0]
    b = wb.Budget(remote=lambda n, k: {"allowed": 0, "reason": "held", "cooldown_until": _iso(t[0] + 600)},
                  now=lambda: t[0])
    ok, until, _ = b.take("poco_biz_9315646352")
    assert not ok and abs(until - (t[0] + 600)) < 1
    assert b.cooling_names(["poco_biz_9315646352"]) == {"poco_biz_9315646352"}
    assert "another machine" in b.reason_text("poco_biz_9315646352")
    t[0] += 601
    assert not b.cooling_until("poco_biz_9315646352")


def test_logout_rest_reports_to_crm_and_blocks_reprobe(monkeypatch):
    monkeypatch.setenv("WA_NUMBER_LOGOUT_REST_H", "36")
    seen = []
    b = wb.Budget(remote=lambda n, k: {"allowed": 10})
    b.logout_remote = lambda n: seen.append(n) or {"ok": True}
    until = b.report_logout("iphone_9821243899")
    assert seen == ["9821243899"] and until >= b.now() + 36 * 3600 - 5
    assert b.resting_until("iphone_9821243899")
    assert not b.take("iphone_9821243899")[0]
    assert "resting after WhatsApp logout until" in b.reason_text("iphone_9821243899")
    assert "linked" not in " ".join(b.status_lines(["iphone_9821243899"]))


def test_pacer_long_pause_every_n(monkeypatch):
    monkeypatch.setenv("WA_LONG_PAUSE_EVERY", "3-3")
    monkeypatch.setenv("WA_LONG_PAUSE_MIN", "2-2")
    monkeypatch.setenv("WA_IDLE_ACTIVITY", "0")
    clock = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        clock[0] += s

    p = wb.Pacer(now=lambda: clock[0], sleep=sleep)
    assert [p.after_check("a") for _ in range(3)] == [None, None, "pause"]
    assert abs(sum(slept) - 120) < 1


def test_pacer_off_and_idle_failsafe(monkeypatch):
    monkeypatch.setenv("WA_LONG_PAUSE_EVERY", "0")
    monkeypatch.setenv("WA_IDLE_ACTIVITY", "1")
    clock = [0.0]
    p = wb.Pacer(now=lambda: clock[0], sleep=lambda s: None)
    p.after_check("a", page=object())            # schedules the first idle visit
    clock[0] += 3 * 3600
    assert p.after_check("a", page=object()) is None   # broken page -> skipped, no raise
