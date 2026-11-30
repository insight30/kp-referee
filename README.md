# Kp Referee

A forecaster that has to show its receipts. It runs on a Fly Sprite, reads NOAA's
planetary Kp feed through a Sprites Custom API connector, seals each day's eight
three-hour forecasts with a SHA-256 hash chain before the day starts, and scores
them against NOAA observations afterwards, next to a simple persistence baseline.

- `bin/kp_sprite.py`: the agent
- `bin/kp_ledger.py`: sealing, locking and scoring
- `bin/kp_verify.py`: hash chain verification
- `bin/kp_judge.py`, `kp-judge.html`: read-only judge page
- `kp-sprite.html`: dashboard
- `deploy/kp-sprite.md`: how to deploy on a Sprite

Test (Python 3.9+):

```sh
python3 -m unittest discover -s test -p '*_test.py'
```

Data: NOAA Space Weather Prediction Center.
