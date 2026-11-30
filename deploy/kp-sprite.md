# Kp Referee on Fly Sprites

Kp measures planetary geomagnetic activity on a 0–9 scale. This personal agent
forecasts tomorrow's eight three-hour Kp values. It adapts the latest completed
estimate toward the median of recent completed estimates with a 12-hour
half-life. Starting at 18:00 UTC it tries to seal once for tomorrow; it skips
the day rather than backdating or submitting without fresh NOAA data. The
ledger locks at midnight UTC and scores after the day ends and all eight NOAA
estimates arrive. Persistence repeats the Kp estimate known at sealing.

## Deploy

Use Python 3.9 or later. Create a dedicated Sprite and use a new directory, for
example `/home/sprite/kp-referee`. Copy only `kp-sprite.html`,
`bin/kp_sprite.py`, `bin/kp_ledger.py`, and `bin/kp_verify.py`, preserving
those paths. The agent does not call any Oracle endpoint. Its persistent
database is `<data>/sprite-ledger/ledger.sqlite3`.

In your [Fly.io dashboard](https://fly.io/dashboard), open your organization
and select **Sprites → Connectors → Add connector → Custom API**:

| Setting | Value |
| --- | --- |
| Name | `kp-referee-noaa` |
| Base URL | `https://services.swpc.noaa.gov` |
| Test URL | `https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json` |
| Authentication | Custom header: `X-Kp-Connector` |
| Token field | `public-noaa` (a non-secret placeholder; this NOAA feed requires no key) |
| Sprite access | Turn off “Allow all sprites”. Use your referee's full name as the name prefix. |

Test and save the connector. From its **API Usage** panel copy the gateway
base (stop before `/products/`). Its credential stays in Fly. Test from
inside the Sprite before launching; the agent intentionally has no direct
NOAA fallback.

```sh
cd ~/kp-referee
GATEWAY='paste the gateway base URL here'
curl -fsS "$GATEWAY/products/noaa-planetary-k-index.json" |
  python3 -c 'import json,sys; print(len(json.load(sys.stdin)), "NOAA rows")'

# Set a future UTC cutoff within three days; remove the final two arguments
# if using a separate wake schedule. This example covers the contest.
SPRITE_RUN_UNTIL=2026-11-30T08:00:00Z
sprite-env services create kp-referee --dir "$PWD" --cmd python3 --http-port 8080 \
  --args "bin/kp_sprite.py,--host,0.0.0.0,--port,8080,--data,var,--gateway,$GATEWAY,--awake-until,$SPRITE_RUN_UNTIL"
```

The [bounded Tasks API hold](https://docs.fly.io/sprites/keeping-sprites-running)
lets the Sprite tick without visitors until the cutoff. Awake CPU, memory and
storage can be billed; the agent never renews the hold past the configured
deadline. Afterwards, use scheduled GETs to the Sprite's `/api/verify`
(authenticate if the URL is private; e.g. 00:17, 12:17, 18:17, 21:17, and
23:17 UTC) if you want
it to keep sealing and scoring while other traffic is absent. A sleeping
Sprite cannot run an internal cron job and a missed past window is never
replayed into its live ledger.

The Fly URL is private by default. Sign in as an org member or forward
`sprite proxy 8080:8080`. Don't make the full dashboard public to share
it with judges; use the separate evidence-only view below.

## Stage a judge view (private)

Copy `bin/kp_judge.py` and `kp-judge.html` into the same deployment directory.
With the full dashboard already running on port 8080, stage the judge view
on loopback without registering an HTTP port:

```sh
sprite-env services create kp-judge --cmd python3 \
  --args "$PWD/bin/kp_judge.py" --needs kp-referee
curl --fail http://127.0.0.1:8081/api/verify
```

Only after the owner approves anonymous access, move HTTP ingress while
Fly URL authentication is still on:

1. Save the service arguments privately. Stop the judge, then the referee.
   Delete their service definitions, not the files or the ledger.
2. Recreate `kp-referee` with the same database, gateway, and deadline
   arguments, changing its bind address to `127.0.0.1:8080` and leaving out
   `--http-port`. Recreate `kp-judge` with `--host 0.0.0.0`, HTTP port
   8081, and dependency `kp-referee`. In-place updates may retain the
   original port registration.
3. Verify the judge route and that the full dashboard is loopback-only.
   Then run `sprite config update --url-auth public` on the target Sprite
   with a Fly account allowed to manage URL settings. Check the judge view
   in a signed-out browser. To reverse, first set `--url-auth sprite`.

The judge view exposes only the page, all canonical Sprite receipts (including
their values, notes, UTC timestamps, forecaster, and hashes), verification,
and aggregate and per-day forecast and persistence scores. It does not expose
the full dashboard, raw observation feed, forecast submission, Oracle, or
connector settings or credentials. Public means anyone can open or copy the
evidence; the no-index header is not access control.

## Replay and verify

```sh
curl -fsS https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json -o /tmp/noaa-kp.json
python3 bin/kp_sprite.py --replay /tmp/noaa-kp.json
# Open http://localhost:8080
```

Replay uses archived observations in a temporary ledger with a simulated UTC
clock. It feeds only observations whose three-hour slots had ended at each
simulated seal; historical NOAA revisions may be present. It cannot populate
the live ledger. The page explicitly labels replay records.

- Open a receipt hash to inspect all eight immutable forecasts and the previous hash.
- Export `/api/ledger` and run `python3 bin/kp_verify.py ledger.json` independently.
- Open `/api/leaderboard` and `/api/observed` to recompute the two mean absolute errors.

Save a receipt hash independently if you need to detect a rewritten history.
The service has no third-party timestamp. NOAA can revise its estimates.
