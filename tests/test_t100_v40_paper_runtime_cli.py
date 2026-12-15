"""Integration test that invokes the continuous paper-runtime CLI itself."""
from __future__ import annotations

import json
import subprocess
import sys

BAR = 1800
T = 49 * BAR


def _prior_bars():
    return [
        {"open_ts": T - (49 - i) * BAR, "high": 100.0,
         "close": 100.0, "amount_usdt": 200000.0}
        for i in range(49)
    ]


def _scenario():
    return [
        {"ts": T,
         "signals": [{"symbol": "PIPPIN_USDT", "signal_id": 1, "entry_ts": T,
                      "entry_price": 100.0, "stage1_atr7_pct": 6.0,
                      "contract_size": "1", "volume_step": "1",
                      "min_volume": "1", "max_volume": "10000",
                      "prior_bars": _prior_bars()}],
         "candles": {"PIPPIN_USDT": [100, 100, 100, 100, 10000000]},
         "funding": {}},
        {"ts": T + BAR, "signals": [],
         "candles": {"PIPPIN_USDT": [100, 176, 99, 99, 20000]},
         "funding": {"PIPPIN_USDT": 0.0001}},
        {"ts": T + 2 * BAR, "signals": [],
         "candles": {"PIPPIN_USDT": [99, 99, 98, 98, 10000000]},
         "funding": {}},
    ]


def test_continuous_cli_replays_scenario_end_to_end(tmp_path):
    scenario = tmp_path / "scenario.json"
    checkpoint = tmp_path / "checkpoint.json"
    scenario.write_text(json.dumps(_scenario()), encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "app.t100_v40_paper_runtime",
         "--checkpoint", str(checkpoint), "--scenario", str(scenario)],
        capture_output=True, text=True, timeout=30, cwd=".", check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["closed_trades"] == 1
    assert report["open_positions"] == 0
    assert report["live_authorization"] is False
    assert report["exchange_posts"] == 0
    # The checkpoint file was persisted and is valid JSON.
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert saved["closed_trades"]  # the closed trade was persisted
    assert saved["last_bar_ts"] == T + 2 * BAR


def test_cli_requires_checkpoint_or_reports_clean_state(tmp_path):
    # No scenario, no checkpoint: the CLI still runs and reports a clean state.
    proc = subprocess.run(
        [sys.executable, "-m", "app.t100_v40_paper_runtime"],
        capture_output=True, text=True, timeout=30, cwd=".", check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["restored"] is False
    assert report["open_positions"] == 0
    assert report["live_authorization"] is False


def test_cli_health_check_reports_db_unreachable(tmp_path):
    import os

    # An unreachable database makes the health probe exit non-zero, with a
    # redacted status (never a connection string or exception text).
    env = dict(os.environ)
    env["DATABASE_URL"] = "postgresql://postgres:x@127.0.0.1:5999/none"
    proc = subprocess.run(
        [sys.executable, "-m", "app.t100_v40_paper_runtime",
         "--health-check", "--checkpoint", str(tmp_path / "ck.json")],
        capture_output=True, text=True, timeout=30, cwd=".", check=False, env=env,
    )
    assert proc.returncode == 1
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["status"] == "V40_HEALTH_DB_UNREACHABLE"
    assert report["live_authorization"] is False
    assert report["exchange_posts"] == 0
