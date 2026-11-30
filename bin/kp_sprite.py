"""Read-only public surface for the autonomous Kp referee."""

import argparse
import json
import logging
import subprocess
from datetime import datetime, time, timedelta
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Event, Thread
from urllib.parse import urlsplit
from urllib.request import urlopen

from kp_ledger import ApiError, Handler, Ledger, UTC, parse_observations, utc_now
from kp_verify import verify

PAGE = Path(__file__).resolve().parents[1] / "kp-sprite.html"
FORECASTER = "Kp Referee"
SEAL_HOUR = 18
SLOT = timedelta(hours=3)
OBSERVATION_PATH = "/products/noaa-planetary-k-index.json"


def gateway_fetcher(base):
    url = urlsplit(base)
    parts = url.path.strip("/").split("/")
    if (
        url.scheme != "https" or url.netloc != "api.sprites.dev" or url.query or url.fragment
        or len(parts) != 4 or parts[:2] != ["v1", "gateway"]
        or parts[2] not in {"custom", "custom-api", "custom_api"} or not parts[3]
    ):
        raise ValueError("use the NOAA Custom API connector's gateway base URL")
    endpoint = base.rstrip("/") + OBSERVATION_PATH

    def fetch():
        with urlopen(endpoint, timeout=15) as response:
            return json.load(response)

    return fetch


def completed_rows(payload, now):
    return [
        {"time_tag": timestamp, "Kp": value}
        for timestamp, value in parse_observations(payload)
        if datetime.fromisoformat(timestamp) + SLOT <= now
    ]


class Agent:
    def __init__(self, ledger, fetch, mode="live"):
        self.ledger, self.fetch, self.mode = ledger, fetch, mode

    def tick(self):
        clock = self.ledger.clock
        now = clock().astimezone(UTC)
        opens = datetime.combine(now.date(), time(SEAL_HOUR), UTC)
        self.ledger.refresh(
            lambda: completed_rows(self.fetch(), clock().astimezone(UTC)),
            refresh_after=opens if now >= opens else None,
        )
        if now < opens:
            return None
        target = now.date() + timedelta(days=1)
        if self.receipt_for(target):
            return None
        recent = [
            (stamp, kp) for stamp, kp in sorted(self.ledger.observed().items())
            if now - timedelta(hours=27) <= datetime.fromisoformat(stamp) <= now - SLOT
        ]
        if len(recent) < 4:
            return None
        timestamp, latest = recent[-1]
        if now - datetime.fromisoformat(timestamp) > timedelta(hours=9):
            return None
        center = median(kp for _, kp in recent)
        start = datetime.combine(target, time(), UTC)
        kp = [
            round(center + (latest - center) * 2 ** (
                -(start + i * SLOT - datetime.fromisoformat(timestamp) - SLOT).total_seconds()
                / (12 * 3600)
            ), 2)
            for i in range(8)
        ]
        try:
            item = self.ledger.submit({
                "forecaster": FORECASTER,
                "target_date": target.isoformat(),
                "kp": kp,
                "note": f"Decay-to-median v1: latest completed Kp {latest:g} at {timestamp}; "
                        f"recent median {center:g}; 12-hour half-life. Source: "
                        + ("NOAA via Sprites Custom API" if self.mode == "live" else "NOAA replay snapshot"),
            })
        except ApiError as exc:
            # The SQLite constraint and UTC cutoff remain authoritative across workers.
            if exc.status == 409:
                return None
            raise
        logging.info("Sealed Kp forecast for %s: %s", target, item["hash"])
        return item

    def receipt_for(self, day):
        return next((
            item for item in self.ledger.receipts()
            if isinstance(item["entry"], dict)
            and item["entry"].get("forecaster") == FORECASTER
            and item["entry"].get("target_date") == day.isoformat()
        ), None)

    def status(self):
        now = self.ledger.clock().astimezone(UTC)
        receipts = self.ledger.receipts()
        chain = verify(receipts)
        if not chain["ok"]:
            raise ApiError(503, "The receipt chain failed verification; scoring is disabled.")
        observed = self.ledger.observed()
        scores = {
            day["receipt_hash"]: day
            for row in self.ledger.leaderboard()
            for day in row["days"]
        }
        days = []
        for item in reversed(receipts):
            entry = item["entry"]
            start = datetime.fromisoformat(entry["target_date"]).replace(tzinfo=UTC)
            score = scores.get(item["hash"])
            days.append({
                "receipt": item,
                "observed": [
                    observed.get((start + i * SLOT).isoformat()) for i in range(8)
                ],
                "state": "scored" if score else "locked" if now >= start else "sealed",
                "score": score,
            })
        return {
            "mode": self.mode, "now": now.isoformat(), "chain": chain, "days": days,
            "last_observed_slot": max(observed, default=None),
        }


class ReadOnlyHandler(Handler):
    def __init__(self, *args, agent, **kwargs):
        self.agent = agent
        super().__init__(*args, ledger=agent.ledger, **kwargs)

    def do_POST(self):
        self.send_json(405, {"error": "Only the agent can seal forecasts."})

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.send_body(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/status":
            try:
                self.send_json(200, self.agent.status())
            except ApiError as exc:
                self.send_json(exc.status, {"error": str(exc)})
        else:
            super().do_GET()


def demo_agent(data, snapshot):
    clock = [utc_now()]
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    slots = {datetime.fromisoformat(stamp) for stamp, _ in parse_observations(payload)}
    dates = sorted({stamp.date() for stamp in slots})
    targets = [
        day for day in dates
        if all(datetime.combine(day, time(hour), UTC) in slots for hour in range(0, 24, 3))
    ][-2:]
    if len(targets) < 2:
        raise ValueError("replay needs at least two complete UTC days")
    agent = Agent(Ledger(data, clock=lambda: clock[0]), lambda: payload, mode="replay")
    for day in targets:
        clock[0] = datetime.combine(day - timedelta(days=1), time(22), UTC)
        if not agent.tick():
            raise ValueError("replay needs enough fresh observations before each target")
    clock[0] = datetime.combine(targets[-1] + timedelta(days=1), time(1), UTC)
    agent.tick()
    return agent


def hold_sprite(expiry, stop):
    # Services pause with the VM. A bounded hold keeps the clock running for the event.
    task = "http://sprite/v1/tasks/kp-referee"

    def api(*args):
        subprocess.run([
            "curl", "--silent", "--show-error", "--fail", "--max-time", "5",
            "--unix-socket", "/.sprite/api.sock", "-H", "Content-Type: application/json",
            *args, task,
        ], check=True, stdout=subprocess.DEVNULL)

    try:
        while not stop.is_set():
            remaining = int((expiry - utc_now()).total_seconds())
            if remaining <= 0:
                break
            try:
                api("-X", "PUT", "-d", json.dumps({"expire": min(remaining, 300)}))
            except (OSError, subprocess.SubprocessError):
                logging.exception("Sprite hold failed; confirm the scheduled agent can stay awake")
            stop.wait(min(60, remaining))
    finally:
        try:
            api("-X", "DELETE")
        except (OSError, subprocess.SubprocessError):
            pass


def serve(agent, host, port, expiry=None):
    stop = Event()

    def work():
        while not stop.is_set():
            try:
                agent.tick()
            except Exception:
                logging.exception("Agent tick failed; will retry")
            stop.wait(20)

    handler = partial(ReadOnlyHandler, agent=agent)
    with ThreadingHTTPServer((host, port), handler) as server:
        if agent.mode == "live":
            if expiry and expiry > utc_now():
                Thread(target=hold_sprite, args=(expiry, stop), daemon=True).start()
            Thread(target=work, daemon=True).start()
        logging.info("Kp referee (%s) listening on %s:%s", agent.mode, host, server.server_port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data", type=Path)
    parser.add_argument("--gateway", help="Sprites NOAA Custom API connector gateway base")
    parser.add_argument("--awake-until", help="optional UTC deadline, e.g. 2026-11-30T08:00:00+00:00")
    parser.add_argument("--replay", type=Path, help="NOAA JSON snapshot; uses a temporary ledger")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.replay:
        if args.data or args.gateway or args.awake_until:
            parser.error("--replay cannot use live configuration")
        with TemporaryDirectory(prefix="kp-replay-") as data:
            serve(demo_agent(data, args.replay), args.host, args.port)
        return
    if not args.data or not args.gateway:
        parser.error("live mode requires --data and --gateway; there is no direct NOAA fallback")
    try:
        fetch = gateway_fetcher(args.gateway)
        expiry = datetime.fromisoformat(args.awake_until.replace("Z", "+00:00")) if args.awake_until else None
        if expiry and (expiry.utcoffset() != timedelta(0) or expiry - utc_now() > timedelta(days=3)):
            raise ValueError("--awake-until must be in UTC and no more than three days away")
    except ValueError as exc:
        parser.error(str(exc))
    serve(Agent(Ledger(args.data / "sprite-ledger"), fetch), args.host, args.port, expiry)


if __name__ == "__main__":
    main()
