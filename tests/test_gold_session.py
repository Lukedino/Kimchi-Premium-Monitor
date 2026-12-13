"""금 김프 거래 가능 판정 (2026-12-07): 장 마감·국제 시세 정지 중 알림 보류, 즉시 진입·가격 오류 강조.

배경: 12-04(금) KRX 마감 뒤 국제 금 +4% 로 주말 내내 −3~−4% 알림이 나갔고 12-07(월) 08:55 에는
−4.17% '단계 4' 알림까지 갔다. 09:00 개장 직후 국내 금 +4.3% 로 김프는 +0.1% — 장 밖 김프는
실제로 살 수 있는 값이 아니었다. 합성 가격·상태만 쓰며 네트워크·Git 은 쓰지 않는다.
"""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
with patch.object(os, "environ", {}):
    import monitor as m

KST = timezone(timedelta(hours=9))
MON_0855 = datetime(2026, 12, 7, 8, 55, tzinfo=KST)
MON_1000 = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
SAT_1100 = datetime(2026, 12, 5, 11, 0, tzinfo=KST)
FRI_CLOSE = "2026-12-04T15:19:55+09:00"


def _ms(dt):
    return int(dt.timestamp() * 1000)


class PureCheckTests(unittest.TestCase):
    def test_weekend_replay_is_closed_and_not_tradeable(self):
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "CLOSE", "traded_at": FRI_CLOSE},
                                {"source": "swissquote", "quote_ts_ms": _ms(MON_0855)}, MON_0855)
        self.assertEqual(c["krx"], "closed")
        self.assertFalse(c["tradeable"])
        self.assertFalse(c["buy_ready"])
        self.assertEqual(c["krx_traded_at"], datetime.fromisoformat(FRI_CLOSE))

    def test_open_and_fresh_is_buy_ready(self):
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "OPEN",
                                 "traded_at": (MON_1000 - timedelta(minutes=1)).isoformat()},
                                {"source": "swissquote", "quote_ts_ms": _ms(MON_1000 - timedelta(minutes=2))},
                                MON_1000)
        self.assertTrue(c["tradeable"])
        self.assertTrue(c["buy_ready"])
        self.assertEqual(c["intl"], "fresh")

    def test_stale_international_quote_blocks(self):
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "OPEN"},
                                {"source": "swissquote", "quote_ts_ms": _ms(MON_1000 - timedelta(hours=3))},
                                MON_1000)
        self.assertEqual(c["intl"], "stale")
        self.assertFalse(c["tradeable"])

    def test_freshness_boundary(self):
        krx = {"source": "naver_krx_api", "market_status": "OPEN"}
        ok = m.gold_market_check(krx, {"quote_ts_ms": _ms(MON_1000 - timedelta(minutes=30))}, MON_1000)
        old = m.gold_market_check(krx, {"quote_ts_ms": _ms(MON_1000 - timedelta(minutes=31))}, MON_1000)
        self.assertEqual((ok["intl"], old["intl"]), ("fresh", "stale"))

    def test_yahoo_fallback_is_tradeable_but_never_buy_ready(self):
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "OPEN"},
                                {"source": "yahoo_gold_fast_info", "quote_ts_ms": None}, MON_1000)
        self.assertTrue(c["tradeable"])
        self.assertFalse(c["buy_ready"])

    def test_html_fallback_uses_clock(self):
        self.assertEqual(m.gold_market_check({"source": "naver_krx_html"}, {}, SAT_1100)["krx"], "closed")
        # 장중 시각이어도 휴장일일 수 있어 미확인 — 알림은 내되 즉시 진입은 아님
        fresh = {"quote_ts_ms": _ms(MON_1000)}
        c = m.gold_market_check({"source": "naver_krx_html"}, fresh, MON_1000)
        self.assertEqual((c["krx"], c["tradeable"], c["buy_ready"]), ("unknown", True, False))
        self.assertEqual(m.gold_market_check({"source": "naver_krx_html"}, {},
                                             MON_1000.replace(hour=15, minute=30))["krx"], "closed")

    def test_no_evidence_keeps_legacy_behaviour(self):
        c = m.gold_market_check({}, {}, SAT_1100)
        self.assertEqual((c["krx"], c["intl"], c["tradeable"], c["buy_ready"]), ("unknown", "unknown", True, False))

    def test_open_status_with_previous_session_price_is_closed(self):
        """개장 직후 첫 체결 전: 상태는 OPEN, 가격은 금요일 것 → 마감 가격과 같다."""
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "OPEN", "traded_at": FRI_CLOSE},
                                {"quote_ts_ms": _ms(MON_1000)}, MON_1000.replace(hour=9, minute=1))
        self.assertEqual(c["krx"], "closed")
        self.assertFalse(c["tradeable"])
        self.assertFalse(c["buy_ready"])

    def test_open_without_recent_trade_is_not_buy_ready(self):
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "OPEN",
                                 "traded_at": (MON_1000 - timedelta(minutes=45)).isoformat()},
                                {"quote_ts_ms": _ms(MON_1000)}, MON_1000)
        self.assertTrue(c["tradeable"])
        self.assertFalse(c["buy_ready"])
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "OPEN"},  # 체결 시각 없음
                                {"quote_ts_ms": _ms(MON_1000)}, MON_1000)
        self.assertFalse(c["buy_ready"])

    def test_close_status_contradicted_by_recent_trade_is_unknown(self):
        """장중 시각·오늘 최근 체결인데 CLOSE → 상태 필드를 믿지 않고 알림은 계속(진입 표시는 안 함)."""
        c = m.gold_market_check({"source": "naver_krx_api", "market_status": "CLOSE",
                                 "traded_at": (MON_1000 - timedelta(minutes=2)).isoformat()},
                                {"quote_ts_ms": _ms(MON_1000)}, MON_1000)
        self.assertEqual((c["krx"], c["tradeable"], c["buy_ready"]), ("unknown", True, False))

    def test_quote_timestamp_unit_guard(self):
        krx = {"source": "naver_krx_api", "market_status": "OPEN"}
        for bad in (MON_1000.timestamp(), _ms(MON_1000) * 1000, _ms(MON_1000 + timedelta(hours=1)), True):
            self.assertEqual(m.gold_market_check(krx, {"quote_ts_ms": bad}, MON_1000)["intl"], "unknown", bad)

    def test_signal_levels(self):
        ready = {"buy_ready": True}
        self.assertEqual(m.gold_signal(0.5, ready), "")
        self.assertEqual(m.gold_signal(-1.0, ready), "watch")
        self.assertEqual(m.gold_signal(-2.0, ready), "buy")
        self.assertEqual(m.gold_signal(-7.9, ready), "buy")
        self.assertEqual(m.gold_signal(-8.0, ready), "suspect")
        self.assertEqual(m.gold_signal(-3.0, {"buy_ready": False}), "watch")

    def test_configure_validates_buy_threshold(self):
        try:
            m.configure({"GOLD_KIMP_BUY": "1"})            # LOW(0) 보다 높으면 LOW 로 맞춘다
            self.assertEqual(m.GOLD_KIMP_BUY, 0.0)
            m.configure({"GOLD_KIMP_LOW": "-3"})            # 운영 LOW 가 기본 즉시 진입선보다 낮아도 멈추지 않는다
            self.assertEqual(m.GOLD_KIMP_BUY, -3.0)
            with self.assertRaises(ValueError):
                m.configure({"GOLD_KIMP_BUY": "-9"})      # 오류 의심선 아래
            m.configure({"GOLD_KIMP_BUY": "-3"})
            self.assertEqual(m.GOLD_KIMP_BUY, -3.0)
        finally:
            m.configure({})


class RunTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        directory = ROOT / ("kimchi-test-" + uuid.uuid4().hex)
        directory.mkdir()
        self.stack.callback(shutil.rmtree, directory)
        self.state_file = directory / "synthetic-state.json"
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(os, "environ", {}))
        self.stack.enter_context(patch.object(socket, "socket", side_effect=AssertionError("network forbidden")))
        self.stack.enter_context(patch.object(subprocess, "run", side_effect=AssertionError("Git forbidden")))
        self.stack.enter_context(patch.object(m, "_requests", side_effect=AssertionError("HTTP forbidden")))
        self.stack.enter_context(patch.object(m, "_ticker", side_effect=AssertionError("Yahoo forbidden")))
        m.configure({})

    def run_prices(self, *, premium, now, status="OPEN", traded_at="recent", quote_age_min=1,
                   intl_source="swissquote", send_ok=True, **options):
        if traded_at == "recent":
            traded_at = (now - timedelta(minutes=1)).isoformat()
        fx, gold = 1400, 3000
        krx = (gold * fx / m.TROY_OUNCE_TO_GRAM) * (1 + premium / 100)

        def krx_reader(*, info=None, **_):
            if info is not None:
                info.update(source="naver_krx_api", market_status=status, traded_at=traded_at)
            return krx

        def gold_reader(*, info=None, **_):
            if info is not None:
                ts = None if quote_age_min is None else _ms(now - timedelta(minutes=quote_age_min))
                info.update(source=intl_source, quote_ts_ms=ts)
            return gold

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(m, "get_usd_krw_rate", return_value=fx))
            stack.enter_context(patch.object(m, "get_upbit_usdt_price", return_value=1470))
            stack.enter_context(patch.object(m, "get_krx_gold_price_per_gram", side_effect=krx_reader))
            stack.enter_context(patch.object(m, "get_international_gold_usd_per_oz", side_effect=gold_reader))
            sender = stack.enter_context(patch.object(m, "send_telegram", return_value=send_ok))
            settings = dict(send_alerts=True, persist_state=True, state_file=self.state_file, now=now)
            settings.update(options)
            m.run_monitor(**settings)
        return [c.args[0] for c in sender.call_args_list]

    def state(self):
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def test_weekend_replay_sends_nothing_and_keeps_state(self):
        """12-07 08:55 재현: 국내 금은 금요일 체결가, KRX 장 마감 → 알림 없음·단계 상태 없음."""
        sent = self.run_prices(premium=-4.17, now=MON_0855, status="CLOSE", traded_at=FRI_CLOSE)
        self.assertEqual(sent, [])
        self.assertNotIn("gold_low", self.state().get("last_alert", {}))
        self.assertAlmostEqual(self.state()["history"][-1]["gold_kimp"], -4.17, places=2)  # 기록은 남는다

    def test_closed_market_does_not_reset_open_alert_state(self):
        self.run_prices(premium=-2.5, now=MON_1000)
        before = self.state()["last_alert"]["gold_low"]
        self.run_prices(premium=0.5, now=MON_1000 + timedelta(hours=7), status="CLOSE")  # 17:00 마감 뒤
        self.assertEqual(self.state()["last_alert"]["gold_low"], before)

    def test_buy_zone_is_unmistakable(self):
        [msg] = self.run_prices(premium=-2.5, now=MON_1000)
        lines = msg.split("\n")
        self.assertEqual(lines[0], "🚨 <b>[김프] 금 즉시 진입 구간</b>")
        self.assertEqual(lines[1], "12/07(월) 10:00 · 장중 실시간 · 기준 -2% 이하")
        self.assertTrue(any(l.startswith("👉 <b>즉시 진입 검토</b>") and "2.50% 싸게" in l for l in lines))
        self.assertIn("국제 금 시각: 1분 전 호가 · 실시간", lines)
        self.assertIn("국내 금 시각: 12/07(월) 09:59 체결 · 장중", lines)

    def test_shallow_low_is_watch_not_buy(self):
        [msg] = self.run_prices(premium=-0.5, now=MON_1000)
        self.assertTrue(msg.startswith("🟢 <b>[김프] 금 김프 낮음</b>"))
        self.assertIn("관찰 구간 — 즉시 진입 기준은 -2% 이하", msg)
        self.assertNotIn("즉시 진입 검토", msg)

    def test_suspect_price_is_not_a_buy_signal(self):
        [msg] = self.run_prices(premium=-9.0, now=MON_1000)
        self.assertTrue(msg.startswith("⚠️ <b>[김프] 금 김프 이상치 — 가격 오류 의심</b>"))
        self.assertIn("매수 신호로 쓰지 마세요", msg)
        self.assertNotIn("즉시 진입 검토", msg)

    def test_unconfirmed_international_time_downgrades(self):
        [msg] = self.run_prices(premium=-2.5, now=MON_1000, intl_source="yahoo_gold_fast_info", quote_age_min=None)
        self.assertTrue(msg.startswith("🟢 <b>[김프] 금 김프 낮음</b>"))
        self.assertIn("ℹ️ 장중 실시간 확인이 안 돼 진입 신호로 표시하지 않았습니다", msg)
        self.assertIn("국제 금 시각: 확인 불가", msg)

    def test_stale_international_quote_suppresses(self):
        self.assertEqual(self.run_prices(premium=-3.0, now=MON_1000, quote_age_min=180), [])

    def test_buy_upgrade_and_new_session_realert(self):
        """같은 단계여도 '즉시 진입'으로 올라서면 1회, 새 거래일이면 다시 1회."""
        [first] = self.run_prices(premium=-2.5, now=MON_1000, intl_source="yahoo_gold_fast_info",
                                  quote_age_min=None)
        self.assertTrue(first.startswith("🟢"))
        [upgrade] = self.run_prices(premium=-2.6, now=MON_1000 + timedelta(minutes=30))
        self.assertTrue(upgrade.startswith("🚨 <b>[김프] 금 즉시 진입 구간</b>"))
        self.assertIn("단계: 2 유지 · 즉시 진입 조건 확인", upgrade)
        self.assertEqual(self.run_prices(premium=-2.7, now=MON_1000 + timedelta(hours=1)), [])  # 같은 날 반복 없음
        [next_day] = self.run_prices(premium=-2.7, now=MON_1000 + timedelta(days=1))
        self.assertIn("단계: 2 유지 · 새 거래일 재확인", next_day)

    def test_friday_alert_weekend_hold_monday_reset(self):
        fri = datetime(2026, 12, 4, 14, 0, tzinfo=KST)
        self.run_prices(premium=-2.5, now=fri)
        self.assertEqual(self.state()["last_alert"]["gold_low"]["step_level"], 2)
        self.assertEqual(self.run_prices(premium=-4.0, now=SAT_1100, status="CLOSE", traded_at=FRI_CLOSE), [])
        self.assertEqual(self.state()["last_alert"]["gold_low"]["step_level"], 2)
        self.run_prices(premium=0.1, now=MON_1000)
        self.assertNotIn("gold_low", self.state()["last_alert"])

    def test_long_hold_during_market_hours_notifies_once(self):
        msgs = []
        for i in range(6):
            msgs += self.run_prices(premium=-3.0, now=MON_1000 + timedelta(minutes=30 * i),
                                    status="CLOSE", traded_at=FRI_CLOSE)
        self.assertEqual(len(msgs), 1)
        self.assertTrue(msgs[0].startswith("⚠️ <b>[김프] 금 알림 보류 중</b>"))
        self.assertIn("장중 4회 연속", msgs[0])
        self.assertIn("휴장일이면 무시하세요", msgs[0])
        self.run_prices(premium=0.5, now=MON_1000 + timedelta(hours=4))  # 정상 판정으로 돌아오면 카운터 해제
        self.assertNotIn("gold_hold", self.state())

    def test_failed_hold_notice_is_not_recorded_and_is_retried(self):
        """보류 통지는 전송이 확인된 뒤에만 notified 로 적는다(2026-W50 보안 점검 낮음 monitor.py:1483)."""
        hold = dict(premium=-3.0, status="CLOSE", traded_at=FRI_CLOSE)
        for i in range(3):
            self.assertEqual(self.run_prices(now=MON_1000 + timedelta(minutes=30 * i), **hold), [])
        [failed] = self.run_prices(now=MON_1000 + timedelta(minutes=90), send_ok=False, **hold)
        self.assertTrue(failed.startswith("⚠️ <b>[김프] 금 알림 보류 중</b>"))
        self.assertEqual(self.state()["gold_hold"], {"count": 4, "notified": False})
        [retried] = self.run_prices(now=MON_1000 + timedelta(minutes=120), **hold)
        self.assertTrue(retried.startswith("⚠️ <b>[김프] 금 알림 보류 중</b>"))
        self.assertEqual(self.state()["gold_hold"], {"count": 5, "notified": True})
        self.assertEqual(self.run_prices(now=MON_1000 + timedelta(minutes=150), **hold), [])

    def test_invalid_gold_hold_state_is_rejected_on_load(self):
        base = {"history": [], "last_alert": {}}
        m.validate_state({**base, "gold_hold": {"count": 3, "notified": False}})
        for bad in ({"count": "3", "notified": False}, {"count": -1, "notified": False},
                    {"count": True, "notified": False}, {"count": 1.5, "notified": False},
                    {"count": 1, "notified": "yes"}, {"count": 1}, [], "x",
                    {"count": 1, "notified": False, "extra": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                m.validate_state({**base, "gold_hold": bad})

    def _log_with_thresholds(self, environ):
        thresholds = {"USDT_KIMP_LOW": "-1.37", "USDT_KIMP_HIGH": "7.91",
                      "GOLD_KIMP_LOW": "-0.63", "GOLD_KIMP_HIGH": "9.29"}
        m.configure(thresholds)
        self.addCleanup(m.configure, {})
        out = io.StringIO()
        with patch.object(os, "environ", environ), contextlib.redirect_stdout(out):
            self.run_prices(premium=-1.5, now=MON_1000)
            self.run_prices(premium=9.6, now=MON_1000 + timedelta(minutes=30))
        return out.getvalue(), thresholds

    def test_public_log_omits_alert_thresholds(self):
        """공개 저장소 실행 로그에 운영 임계값을 싣지 않는다(2026-W50 보안 점검 낮음 monitor.py:1570)."""
        text, thresholds = self._log_with_thresholds({"GITHUB_ACTIONS": "true"})
        for value in thresholds.values():
            self.assertNotIn(value, text)
        self.assertNotIn("다음 알림", text)
        self.assertNotIn("단계 기준", text)
        self.assertIn("조건  : 공개 로그에서는 생략", text)

    def test_local_log_keeps_thresholds(self):
        text, thresholds = self._log_with_thresholds({})
        for value in thresholds.values():
            self.assertIn(value, text)
        self.assertIn("다음 알림", text)

    def test_weekend_hold_does_not_count(self):
        for i in range(6):
            self.run_prices(premium=-3.0, now=SAT_1100 + timedelta(minutes=30 * i), status="CLOSE",
                            traded_at=FRI_CLOSE)
        self.assertNotIn("gold_hold", self.state())

    def test_manual_report_marks_closed_price_as_reference_only(self):
        [report] = self.run_prices(premium=-4.17, now=MON_0855, status="CLOSE", traded_at=FRI_CLOSE,
                                   run_mode="workflow_dispatch")
        self.assertIn("⚠️ 장 마감·시세 정지 가격 기준 — 실제로 살 수 있는 김프가 아닙니다(참고용)", report)
        self.assertIn("국내 금 시각: 12/04(금) 15:19 체결 · 장 마감", report)

    def test_manual_report_flags_buy_zone(self):
        self.run_prices(premium=-2.5, now=MON_1000)  # 단계 알림은 이미 나간 상태
        [report] = self.run_prices(premium=-2.6, now=MON_1000 + timedelta(minutes=5),
                                   run_mode="workflow_dispatch")
        self.assertIn("🚨 <b>즉시 진입 구간</b> — 장중 실시간 확인", report)


class _Resp:
    def __init__(self, payload=None, text=""):
        self._payload, self.text = payload, text

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class ReaderWiringTests(unittest.TestCase):
    """실제 리더 함수가 info 를 채우는지 — 리더를 통째로 패치하면 못 잡는 배선."""

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(patch.object(socket, "socket", side_effect=AssertionError("network forbidden")))

    def fake_requests(self, routes):
        class Fake:
            @staticmethod
            def get(url, **_):
                for prefix, out in routes.items():
                    if url.startswith(prefix):
                        if isinstance(out, Exception):
                            raise out
                        return out
                raise AssertionError("unexpected URL")
        self.stack.enter_context(patch.object(m, "_requests", return_value=Fake))

    def test_krx_api_fills_status_and_trade_time(self):
        self.fake_requests({"https://api.stock.naver.com/": _Resp(
            {"closePrice": "159,740", "marketStatus": "OPEN", "localTradedAt": "2026-12-07T09:59:00+09:00"})})
        info = {}
        self.assertEqual(m.get_krx_gold_price_per_gram(info=info), 159740)
        self.assertEqual(info, {"source": "naver_krx_api", "market_status": "OPEN",
                                "traded_at": "2026-12-07T09:59:00+09:00"})

    def test_krx_html_fallback_marks_source_without_status(self):
        self.fake_requests({"https://api.stock.naver.com/": RuntimeError("down"),
                            "https://finance.naver.com/": _Resp(text="<b>159,740원/g</b>")})
        info = {}
        m.get_krx_gold_price_per_gram(info=info)
        self.assertEqual(info, {"source": "naver_krx_html", "market_status": None, "traded_at": None})
        c = m.gold_market_check(info, {"quote_ts_ms": _ms(MON_1000)}, MON_1000)
        self.assertFalse(c["buy_ready"])  # 장 상태 근거가 없으면 즉시 진입 금지

    def test_swissquote_fills_quote_time_and_yahoo_fallback_clears_it(self):
        payload = [{"spreadProfilePrices": [{"bid": 3757.0, "ask": 3758.0}], "ts": 1796647873239}]
        self.fake_requests({"https://forex-data-feed.swissquote.com/": _Resp(payload)})
        info = {}
        m.get_international_gold_usd_per_oz(info=info)
        self.assertEqual(info, {"source": "swissquote", "quote_ts_ms": 1796647873239})

        self.fake_requests({"https://forex-data-feed.swissquote.com/": RuntimeError("down")})
        ticker = type("T", (), {"fast_info": type("F", (), {"last_price": 3790.0})()})()
        self.stack.enter_context(patch.object(m, "_ticker", return_value=ticker))
        info = {}
        m.get_international_gold_usd_per_oz(info=info)
        self.assertEqual(info["quote_ts_ms"], None)
        self.assertTrue(info["source"].startswith("yahoo"))


if __name__ == "__main__":
    unittest.main()
