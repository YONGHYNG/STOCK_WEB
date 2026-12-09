import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from backend.quant.collector import sync_candles, sync_fills, utc_ms
from backend.quant.public_api import PublicAPI
from backend.quant.storage import connect, save_tickers, save_universe
from backend.quant.stream import buffer_message, flush, run_stream


class CollectionTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "quant.db"
        self.db = self.enterContext(connect(self.path))

    def test_catalog_tracks_transitions_and_preserves_first_seen(self):
        btc = {"symbol": "BTCUSDT", "symbolStatus": "normal", "launchTime": "100"}
        eth = {"symbol": "ETHUSDT", "symbolStatus": "limit_open"}
        self.assertEqual(save_universe(self.db, [btc, eth], 200), {"BTCUSDT": 100})
        self.assertEqual(save_universe(self.db, [eth], 300), {})
        self.assertEqual(save_universe(self.db, [btc, eth], 400), {"BTCUSDT": 100})
        self.assertEqual(self.db.execute(
            "SELECT observed_ms, status FROM universe_changes WHERE symbol='BTCUSDT' ORDER BY observed_ms"
        ).fetchall(), [(200, "normal"), (300, "absent"), (400, "normal")])
        self.assertEqual(self.db.execute(
            "SELECT first_seen_ms, last_seen_ms FROM contracts WHERE symbol='BTCUSDT'"
        ).fetchone(), (200, 400))

    def test_history_excludes_incomplete_bar_skips_complete_pages_and_repairs_gap(self):
        api = Mock()
        api.candles.side_effect = lambda _, _tf, start, stop: [
            [ts, 1, 2, 1, 2, 3, 6] for ts in range(stop, start - 1, -60_000)
        ]
        for _ in range(2):
            self.assertEqual(sync_candles(api, self.db, "BTCUSDT", "1m", 0, 181 * 60_000 + 100), 0)
        self.assertEqual(api.candles.call_count, 2)
        with self.db:
            self.db.execute("DELETE FROM candles WHERE timestamp=0")
        self.assertEqual(sync_candles(api, self.db, "BTCUSDT", "1m", 0, 181 * 60_000 + 100), 0)
        self.assertEqual(api.candles.call_count, 3)
        self.assertEqual(self.db.execute("SELECT count(*), max(timestamp) FROM candles").fetchone(),
                         (181, 180 * 60_000))

    def test_retry_after_applies_to_rate_limit(self):
        limited = requests.Response()
        limited.status_code = 429
        limited.headers["Retry-After"] = "3"
        ok = Mock(status_code=200)
        ok.json.return_value = {"code": "00000", "data": []}
        session = Mock()
        session.get.side_effect = [limited, ok]
        with patch("backend.quant.public_api.time.sleep") as sleep:
            self.assertEqual(PublicAPI(session).classic("tickers"), [])
        sleep.assert_any_call(3)
        self.assertEqual(session.get.call_count, 2)

    def test_spread_and_missing_ticker_fields(self):
        save_tickers(self.db, [{"symbol": "BTCUSDT", "ts": "100", "bidPr": "99", "askPr": "101"}],
                     {"BTCUSDT"})
        self.assertEqual(self.db.execute("SELECT spread_bps, funding_rate FROM tickers").fetchone(), (200, None))

    def test_stream_deduplicates_fills_samples_books_and_groups_sides(self):
        pending = {table: [] for table in ("fills", "books", "liquidations")}
        books = {}
        for _ in range(2):
            buffer_message({
                "arg": {"symbol": "BTCUSDT", "topic": "publicTrade"},
                "data": [{"i": "1", "T": "60123", "S": "buy", "p": "100", "v": "2"},
                         {"i": "2", "T": "60999", "S": "sell", "p": "100", "v": "3"}],
            }, pending, books)
            buffer_message({
                "action": "snapshot", "arg": {"symbol": "BTCUSDT", "topic": "books5"},
                "data": [{"ts": "60001", "b": [["99", "3"]], "a": [["101", "4"]]},
                         {"ts": "60002", "b": [["99", "5"]], "a": [["101", "6"]]}],
            }, pending, books)
            flush(self.db, pending)
        self.assertEqual(self.db.execute("SELECT * FROM taker_volume_1m").fetchall(), [("BTCUSDT", 60000, 2, 3)])
        self.assertEqual(self.db.execute("SELECT bid_size, ask_size FROM books").fetchall(), [(3, 4)])

    def test_storage_rejects_existing_operational_database(self):
        with self.db:
            self.db.execute("CREATE TABLE paper_account (balance REAL)")
        with self.assertRaises(ValueError), connect(self.path):
            self.fail("A trading database must not be opened as a research database")

    def test_stream_resubscribes_and_persists_trade_after_disconnect(self):
        first, second = Mock(), Mock()
        first.recv.side_effect = OSError("network lost")
        trade = {"arg": {"topic": "publicTrade", "symbol": "BTCUSDT"},
                 "data": [{"i": "1", "T": str(utc_ms()), "S": "buy", "p": "100", "v": "2"}]}
        second.recv.side_effect = [json.dumps(trade), KeyboardInterrupt]
        with patch("backend.quant.stream.connect") as connect_ws, patch("backend.quant.stream.time.sleep"):
            connect_ws.side_effect = [nullcontext(first), nullcontext(second)]
            with self.assertRaises(KeyboardInterrupt):
                run_stream(self.db, {"BTCUSDT"}, True, 3)
        self.assertEqual(first.send.call_args, second.send.call_args)
        self.assertEqual(self.db.execute("SELECT size_base FROM fills").fetchall(), [(2,)])

    def test_history_fills_use_cursor_and_share_stream_trade_key(self):
        api = Mock()

        def fill(trade_id):
            return {"symbol": "BTCUSDT", "tradeId": str(trade_id), "ts": "100",
                    "side": "Buy", "price": "100", "size": "2"}

        api.classic.side_effect = [[fill(i) for i in range(1001, 1, -1)], [fill(1)]]
        sync_fills(api, self.db, "BTCUSDT", 0, 200, 2)
        self.assertEqual(api.classic.call_args.kwargs["idLessThan"], "2")
        flush(self.db, {"fills": [("BTCUSDT", "1", 100, "buy", 100, 2)], "books": [], "liquidations": []})
        self.assertEqual(self.db.execute("SELECT count(*), min(side) FROM fills").fetchone(), (1001, "buy"))
