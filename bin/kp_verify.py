import argparse
import hashlib
import json
from pathlib import Path
from urllib.request import urlopen

GENESIS = "0" * 64


def entry_hash(entry):
    canonical = json.dumps(entry, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify(receipts):
    previous = GENESIS
    for seq, receipt in enumerate(receipts, 1):
        try:
            entry = receipt["entry"]
            valid = (
                type(entry["seq"]) is int and entry["seq"] == seq == receipt["seq"]
                and entry["submitted_at"] == receipt["submitted_at"]
                and entry["prev_hash"] == previous == receipt["prev_hash"]
                and entry_hash(entry) == receipt["hash"]
            )
        except (KeyError, RecursionError, TypeError, ValueError):
            valid = False
        if not valid:
            return {"ok": False, "first_broken_seq": seq, "head_hash": previous}
        previous = receipt["hash"]
    return {"ok": True, "first_broken_seq": None, "head_hash": previous}


def main():
    parser = argparse.ArgumentParser(description="Verify the Kp ledger hash chain.")
    parser.add_argument("ledger", help="local file or HTTP(S) URL of /api/ledger output")
    args = parser.parse_args()
    try:
        if args.ledger.startswith(("https://", "http://")):
            with urlopen(args.ledger, timeout=15) as response:
                payload = json.load(response)
        else:
            payload = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
            raise ValueError("expected a JSON object containing an entries list")
        result = verify(payload["entries"])
    except (OSError, ValueError) as exc:
        parser.exit(2, f"Could not read ledger: {exc}\n")
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
