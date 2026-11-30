import json
import sys
import unittest
from datetime import datetime, timedelta
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from kp_judge import JudgeHandler
from kp_ledger import ApiError, Ledger, UTC
from kp_sprite import Agent, OBSERVATION_PATH, ReadOnlyHandler, demo_agent, gateway_fetcher
from kp_verify import verify


class SpriteTest(unittest.TestCase):
    def setUp(self):
        self.data = TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self.now = datetime(2026, 11, 24, 17, 59, tzinfo=UTC)
        self.ledger = Ledger(self.data.name, clock=lambda: self.now)
        self.agent = Agent(self.ledger, self.feed)

    @staticmethod
    def feed():
        start = datetime(2026, 11, 24, tzinfo=UTC)
        return [{"time_tag": (start + timedelta(hours=i * 3)).isoformat(),
                 "Kp": (i % 6) + 1} for i in range(40)]

    def at(self, day, hour=0, minute=0):
        self.now = self.now.replace(day=day, hour=hour, minute=minute)
        return self.agent.tick()

    def test_lifecycle_no_lookahead_and_scores(self):
        self.assertIsNone(self.agent.tick())
        # The seal-window refresh must not inherit the pre-window poll throttle.
        item = self.at(24, 18)
        self.assertEqual(item["entry"]["target_date"], "2026-11-25")
        # 18:00 is already in the feed, but not yet a completed slot.
        self.assertEqual(item["entry"]["persistence_time"], "2026-11-24T15:00:00+00:00")
        self.assertEqual(item["entry"]["persistence_kp"], 6)
        self.assertEqual(self.agent.status()["days"][0]["state"], "sealed")
        self.assertIsNone(self.at(24, 22))
        self.assertEqual(len(self.ledger.receipts()), 1)
        self.assertIsNone(self.at(25))
        self.assertEqual(self.agent.status()["days"][0]["state"], "locked")
        with self.assertRaisesRegex(ApiError, "forecast window closed"):
            self.ledger.submit({"forecaster": "Late", "target_date": "2026-11-25", "kp": [2] * 8})
        item2 = self.at(25, 22)
        self.assertEqual(item2["prev_hash"], item["hash"])
        self.assertTrue(verify(self.ledger.receipts())["ok"])
        self.at(26, 1)
        day = self.agent.status()["days"][1]
        real = [3, 4, 5, 6, 1, 2, 3, 4]
        self.assertEqual(day["observed"], real)
        self.assertEqual(day["state"], "scored")
        self.assertAlmostEqual(day["score"]["mae"], sum(
            abs(pred - obs) for pred, obs in zip(item["entry"]["kp"], real)
        ) / 8)
        self.assertAlmostEqual(day["score"]["persistence_mae"], sum(6 - obs for obs in real) / 8)

    def test_agent_refuses_stale_data_and_never_backdates(self):
        self.agent.fetch = lambda: self.feed()[:4]
        self.assertIsNone(self.at(24, 22))
        self.agent.fetch = self.feed
        self.assertIsNone(self.at(25, 0))
        self.assertFalse(self.ledger.receipts())

    def test_replay_isolated_and_verifiable(self):
        snapshot = Path(self.data.name) / "snapshot.json"
        snapshot.write_text(json.dumps(self.feed()))
        with TemporaryDirectory() as replay:
            ready = demo_agent(replay, snapshot)
            status = ready.status()
        self.assertEqual(status["mode"], "replay")
        self.assertEqual([day["state"] for day in status["days"]], ["scored", "scored"])
        self.assertTrue(status["chain"]["ok"])
        self.assertEqual(self.ledger.receipts(), [])

    def test_gateway_only(self):
        with self.assertRaises(ValueError):
            gateway_fetcher("https://services.swpc.noaa.gov")
        base = "https://api.sprites.dev/v1/gateway/custom_api/conn_test"
        with patch("kp_sprite.urlopen") as fetch, patch("kp_sprite.json.load", return_value=self.feed()):
            self.assertEqual(gateway_fetcher(base + "/")(), self.feed())
        fetch.assert_called_once_with(base + OBSERVATION_PATH, timeout=15)

    def test_http_receipt_and_verifier_open_but_submission_is_read_only(self):
        item = self.at(24, 22)
        handler = partial(ReadOnlyHandler, agent=self.agent)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            root = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(root, timeout=2) as response:
                    self.assertIn(b"Kp Referee", response.read())
                with urlopen(root + "/api/receipts/" + item["hash"], timeout=2) as response:
                    self.assertEqual(item, json.load(response))
                with urlopen(root + "/api/ledger", timeout=2) as response:
                    self.assertTrue(verify(json.load(response)["entries"])["ok"])
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(root + "/api/forecasts", method="POST"), timeout=2)
                self.assertEqual(error.exception.code, 405)
                error.exception.close()
            finally:
                server.shutdown()
                thread.join()

    def test_judge_view_has_only_allowlisted_read_only_evidence(self):
        item = self.at(24, 22)

        def start(handler):
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            self.addCleanup(server.server_close)
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.shutdown)
            return server.server_address

        upstream = start(partial(ReadOnlyHandler, agent=self.agent))
        judge = start(partial(JudgeHandler, upstream=upstream))
        root = f"http://{judge[0]}:{judge[1]}"
        paths = {
            "/api/ledger": {"entries": [item]},
            "/api/receipts/" + item["hash"]: item,
            "/api/verify": verify([item]),
            "/api/leaderboard": {"leaderboard": self.ledger.leaderboard()},
        }
        with urlopen(root, timeout=2) as response:
            self.assertIn(b"Open the leaderboard", response.read())
            self.assertEqual(response.headers["X-Robots-Tag"], "noindex")
        for path, payload in paths.items():
            with self.subTest(path=path), urlopen(root + path, timeout=2) as response:
                self.assertEqual(json.load(response), payload)
        with urlopen(Request(root + "/api/verify", method="HEAD"), timeout=2) as response:
            self.assertEqual(response.read(), b"")

        for method, path, status in (
            ("GET", "/api/status", 404), ("GET", "/api/observed", 404),
            ("GET", "/api/forecasts", 404), ("POST", "/api/forecasts", 405),
            ("DELETE", "/api/ledger", 405), ("GET", "/api/ledger?extra=1", 404),
            ("GET", "/api/receipts/" + "0" * 64, 404),
            ("GET", "/api/receipts/../observed", 404), ("GET", "/etc/passwd", 404),
        ):
            with self.subTest(method=method, path=path):
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(root + path, method=method), timeout=2)
                with error.exception as response:
                    self.assertEqual(response.code, status)
        self.assertEqual(self.ledger.receipts(), [item])
