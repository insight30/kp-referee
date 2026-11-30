import argparse
import hmac
import json
import logging
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import fmean
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from urllib.parse import urlsplit
from urllib.request import urlopen

from kp_verify import entry_hash, verify

UTC = timezone.utc
NOAA_KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
REFRESH_SECONDS = 1800
MAX_BODY = 16384
PAGE = Path(__file__).resolve().parents[1] / "kp-contest.html"


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def utc_now():
    return datetime.now(UTC)


def is_kp(value):
    return type(value) in (int, float) and 0 <= value <= 9


def forecast_fields(payload):
    if not isinstance(payload, dict):
        raise ApiError(400, "expected a forecast object")
    name = payload.get("forecaster")
    note = payload.get("note")
    values = payload.get("kp")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 100:
        raise ApiError(400, "forecaster must be a name of 1–100 characters")
    if note is not None and (not isinstance(note, str) or len(note) > 2000):
        raise ApiError(400, "note must be text of at most 2000 characters")
    try:
        name.encode("utf-8")
        if note is not None:
            note.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ApiError(400, "forecaster and note must be valid Unicode") from exc
    target = payload.get("target_date")
    try:
        day = date.fromisoformat(target)
        if day.isoformat() != target:
            raise ValueError("not a standard UTC date")
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "target_date must be YYYY-MM-DD (UTC)") from exc
    if not isinstance(values, list) or len(values) != 8 or not all(map(is_kp, values)):
        raise ApiError(400, "kp must be eight numbers between 0 and 9")
    return name.strip(), day, values, note


def parse_observations(payload):
    if not isinstance(payload, list) or not payload:
        raise ValueError("empty or invalid NOAA observation feed")
    if isinstance(payload[0], list):
        header, *rows = payload
        payload = [dict(zip(header, row)) for row in rows]
    if not payload:
        raise ValueError("NOAA observation feed has no rows")
    observations = {}
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError("invalid NOAA row")
        value = row["Kp"]
        if isinstance(value, str):
            value = float(value)
        timestamp = datetime.fromisoformat(row["time_tag"])
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        timestamp = timestamp.astimezone(UTC)
        if not is_kp(value) or timestamp.hour % 3 or any(
            (timestamp.minute, timestamp.second, timestamp.microsecond)
        ):
            raise ValueError("invalid NOAA three-hour observation")
        observations[timestamp.isoformat()] = value
    return list(observations.items())


def fetch_observations():
    with urlopen(NOAA_KP_URL, timeout=10) as response:
        return json.load(response)


def receipt(entry, digest):
    return {
        "seq": entry["seq"],
        "submitted_at": entry["submitted_at"],
        "prev_hash": entry["prev_hash"],
        "hash": digest,
        "entry": entry,
    }


def load_benchmark_token(path):
    if not path.exists():
        with NamedTemporaryFile(dir=path.parent) as temp:
            temp.write(secrets.token_hex(32).encode("ascii"))
            temp.flush()
            try:
                os.link(temp.name, path)
            except FileExistsError:
                pass
    path.chmod(0o600)
    token = path.read_bytes().strip()
    if not token:
        raise ValueError("benchmark.token is empty")
    return token


class Ledger:
    def __init__(self, data_dir, clock=utc_now):
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        self.path = data_dir / "ledger.sqlite3"
        self.clock = clock
        self.benchmark_token = load_benchmark_token(data_dir / "benchmark.token")
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS forecasts (
                    seq INTEGER PRIMARY KEY,
                    forecaster TEXT NOT NULL,
                    target_date TEXT NOT NULL,
                    entry TEXT NOT NULL,
                    hash TEXT NOT NULL UNIQUE,
                    UNIQUE (forecaster, target_date)
                );
                CREATE TRIGGER IF NOT EXISTS forecasts_no_edits
                BEFORE UPDATE ON forecasts
                BEGIN SELECT RAISE(ABORT, 'forecasts are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS forecasts_no_removal
                BEFORE DELETE ON forecasts
                BEGIN SELECT RAISE(ABORT, 'forecasts are immutable'); END;
                CREATE TABLE IF NOT EXISTS observations (
                    time_tag TEXT PRIMARY KEY,
                    kp REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS observation_refresh (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    attempted_at REAL NOT NULL
                );
            """)

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def submit(self, payload, benchmark_token=""):
        name, day, values, note = forecast_fields(payload)
        if name.casefold().startswith("noaa swpc") and not hmac.compare_digest(
            benchmark_token.encode("utf-8"), self.benchmark_token
        ):
            raise ApiError(403, "NOAA SWPC forecaster names require a valid benchmark token")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            receipts = self.read_receipts(db)
            chain = verify(receipts)
            if not chain["ok"]:
                raise ApiError(503, "cannot seal a broken ledger; see /api/verify")
            seq, previous = len(receipts), chain["head_hash"]
            now = self.clock().astimezone(UTC)
            if now.date() >= day:
                raise ApiError(409, "forecast window closed at 00:00 UTC on target_date")
            target = day.isoformat()
            if db.execute(
                "SELECT 1 FROM forecasts WHERE forecaster = ? AND target_date = ?", (name, target)
            ).fetchone():
                raise ApiError(409, "forecaster already has a sealed entry for this day")
            submitted_at = now.isoformat()
            baseline = db.execute(
                "SELECT time_tag, kp FROM observations WHERE time_tag <= ? ORDER BY time_tag DESC LIMIT 1",
                (submitted_at,),
            ).fetchone()
            entry = {
                "seq": seq + 1,
                "submitted_at": submitted_at,
                "forecaster": name,
                "target_date": target,
                "kp": values,
                "note": note,
                "prev_hash": previous,
                "persistence_kp": baseline[1] if baseline else None,
                "persistence_time": baseline[0] if baseline else None,
            }
            digest = entry_hash(entry)
            db.execute(
                "INSERT INTO forecasts VALUES (?, ?, ?, ?, ?)",
                (seq + 1, name, target, json.dumps(entry, allow_nan=False), digest),
            )
        return receipt(entry, digest)

    @staticmethod
    def decode_receipt(row):
        seq, serialized, digest = row
        try:
            result = receipt(json.loads(serialized), digest)
        except (KeyError, RecursionError, TypeError, ValueError):
            return {"seq": seq, "hash": digest, "entry": None}
        result["seq"] = seq
        return result

    def read_receipts(self, db):
        return [self.decode_receipt(row) for row in db.execute(
            "SELECT seq, entry, hash FROM forecasts ORDER BY seq"
        )]

    def receipts(self):
        with closing(self.connect()) as db:
            return self.read_receipts(db)

    def lookup(self, digest):
        with closing(self.connect()) as db:
            row = db.execute("SELECT seq, entry, hash FROM forecasts WHERE hash = ?", (digest,)).fetchone()
        return self.decode_receipt(row) if row else None

    def refresh(self, fetch=fetch_observations, *, refresh_after=None):
        try:
            now = self.clock().timestamp()
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                last = db.execute("SELECT attempted_at FROM observation_refresh WHERE id = 1").fetchone()
                if last and now - last[0] < REFRESH_SECONDS and (
                    refresh_after is None or last[0] >= refresh_after.timestamp()
                ):
                    return False
                db.execute("INSERT OR REPLACE INTO observation_refresh VALUES (1, ?)", (now,))
            observations = parse_observations(fetch())
            with closing(self.connect()) as db, db:
                db.executemany(
                    "INSERT INTO observations VALUES (?, ?) "
                    "ON CONFLICT(time_tag) DO UPDATE SET kp = excluded.kp",
                    observations,
                )
        except Exception as exc:
            logging.warning("NOAA Kp refresh failed: %s", exc)
            return False
        return True

    def observed(self):
        with closing(self.connect()) as db:
            return dict(db.execute("SELECT time_tag, kp FROM observations ORDER BY time_tag"))

    def leaderboard(self):
        receipts = self.receipts()
        if not verify(receipts)["ok"]:
            raise ApiError(503, "cannot score a broken ledger; see /api/verify")
        observations = self.observed()
        today = self.clock().astimezone(UTC).date().isoformat()
        names = {}
        for item in receipts:
            entry = item["entry"]
            days = names.setdefault(entry["forecaster"], [])
            target = entry["target_date"]
            if target >= today:
                continue
            slots = [observations.get(f"{target}T{hour:02d}:00:00+00:00") for hour in range(0, 24, 3)]
            if None in slots:
                continue
            mae = fmean(abs(predicted - actual) for predicted, actual in zip(entry["kp"], slots))
            baseline = entry["persistence_kp"]
            days.append({
                "target_date": target,
                "receipt_hash": item["hash"],
                "mae": mae,
                "persistence_mae": fmean(abs(baseline - actual) for actual in slots) if baseline is not None else None,
            })

        board = []
        for name, days in names.items():
            comparable = [day for day in days if day["persistence_mae"] is not None]
            persistence = fmean(day["persistence_mae"] for day in comparable) if comparable else None
            board.append({
                "forecaster": name,
                "n_scored_days": len(days),
                "n_persistence_days": len(comparable),
                "mean_mae": fmean(day["mae"] for day in days) if days else None,
                "persistence_mae": persistence,
                "skill": 1 - fmean(day["mae"] for day in comparable) / persistence if persistence else None,
                "days": sorted(days, key=lambda day: day["target_date"]),
            })
        return sorted(board, key=lambda row: (
            row["mean_mae"] if row["mean_mae"] is not None else float("inf"),
            -row["n_scored_days"],
            row["forecaster"],
        ))


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def __init__(self, *args, ledger, **kwargs):
        self.ledger = ledger
        super().__init__(*args, **kwargs)

    def send_body(self, status, body, content_type, cors=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cors:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, data):
        self.send_body(status, json.dumps(data, allow_nan=False).encode("utf-8"),
                       "application/json", cors=self.command == "GET")

    def do_POST(self):
        try:
            if urlsplit(self.path).path != "/api/forecasts":
                raise ApiError(404, "endpoint not found")
            origins = self.headers.get_all("Origin", [])
            if origins:
                try:
                    origin = urlsplit(origins[0])
                    matches_host = (
                        len(origins) == 1 and origin.scheme in ("http", "https")
                        and origin.netloc.lower() == self.headers.get("Host", "").lower()
                        and origin.hostname and origin.username is None
                        and not (origin.path or origin.query or origin.fragment)
                    )
                except ValueError:
                    matches_host = False
                if not matches_host:
                    raise ApiError(403, "cross-origin forecast submissions are not allowed")
            if self.headers.get_content_type() != "application/json":
                raise ApiError(415, "Content-Type must be application/json")
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError as exc:
                raise ApiError(400, "valid Content-Length required") from exc
            if length > MAX_BODY:
                raise ApiError(413, "forecast body exceeds size limit")
            if length <= 0:
                raise ApiError(400, "forecast body required")
            try:
                payload = json.loads(self.rfile.read(length))
            except (ValueError, RecursionError) as exc:
                raise ApiError(400, "invalid JSON") from exc
            except TimeoutError as exc:
                raise ApiError(408, "timed out reading forecast body") from exc
            self.send_json(201, self.ledger.submit(payload, self.headers.get("X-Benchmark-Token", "")))
        except ApiError as exc:
            self.send_json(exc.status, {"error": str(exc)})

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path == "/":
                self.send_body(200, PAGE.read_bytes(), "text/html; charset=utf-8", cors=True)
            elif path == "/api/ledger":
                self.send_json(200, {"entries": self.ledger.receipts()})
            elif path.startswith("/api/receipts/"):
                item = self.ledger.lookup(path.removeprefix("/api/receipts/"))
                if item is None:
                    raise ApiError(404, "receipt not found")
                self.send_json(200, item)
            elif path == "/api/verify":
                self.send_json(200, verify(self.ledger.receipts()))
            elif path == "/api/leaderboard":
                self.send_json(200, {"leaderboard": self.ledger.leaderboard()})
            elif path == "/api/observed":
                self.send_json(200, {"observations": self.ledger.observed()})
            else:
                raise ApiError(404, "endpoint not found")
        except ApiError as exc:
            self.send_json(exc.status, {"error": str(exc)})


def main():
    parser = argparse.ArgumentParser(description="Run the sealed Kp forecast ledger.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=6811)
    parser.add_argument("--data", default="data/kp-ledger")
    args = parser.parse_args()
    ledger = Ledger(args.data)
    stop = Event()

    def refresh_loop():
        while not stop.wait(60):
            ledger.refresh()

    with ThreadingHTTPServer((args.host, args.port), partial(Handler, ledger=ledger)) as server:
        ledger.refresh()
        Thread(target=refresh_loop, daemon=True).start()
        print(f"Kp ledger listening on {args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


if __name__ == "__main__":
    main()
