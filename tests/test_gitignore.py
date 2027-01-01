"""#43: local market data, research outputs and exports must stay out of git.

Checks the ignore rules with ``git check-ignore`` on example paths, without
creating, reading or deleting any data file.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(),
    reason="needs a git checkout",
)

IGNORED = [
    "data/spy_daily.csv",
    "data/spy_daily_yahoo.csv",
    "data/minute/SPY.csv",
    "data/minute-2016/AAPL.csv",
    "data/iex-2020/QQQ.csv",
    "data/cm-v2-universe/bars.csv",
    "data/feedcheck-sip/SPY.csv",
    "data/alpaca_orders_export.csv",
    ".env",
    ".env.local",
    ".env.paper",
    "logs/trades.jsonl",
    "KILL_SWITCH",
    "reports/walk_forward.html",
    "research/out/run.json",
    "research/results/buffer_band.csv",
    "research/cache/bars.pkl",
    "artifacts/backtest.png",
    "exports/fidelity_positions.csv",
    "feedcheck.zip",
    "feedcheck-iex/SPY.csv",
    "feedcheck-sip/SPY.csv",
    "some/dir/minute_bars.parquet",
    "features.feather",
]

KEPT = [
    "data/README.md",
    "data/synthetic_spy_daily.csv",
    ".env.example",
    "research/registry.jsonl",
    "research/scanner_parity.py",
    "tests/fixtures/scanner_parity/example.json",
    "tests/fixtures/cdk_diff/pp57_daily.txt",
    "scripts/download_spy.py",
]


def _ignored(path: str) -> bool:
    result = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT)
    assert result.returncode in (0, 1), f"git check-ignore failed for {path}"
    return result.returncode == 0


@pytest.mark.parametrize("path", IGNORED)
def test_local_data_and_outputs_are_ignored(path):
    assert _ignored(path), f"{path} would be committable"


@pytest.mark.parametrize("path", KEPT)
def test_sources_fixtures_and_synthetic_data_stay_tracked(path):
    assert not _ignored(path), f"{path} is ignored but must stay committable"


def test_no_tracked_file_matches_an_ignore_rule():
    out = subprocess.run(["git", "ls-files", "-ci", "--exclude-standard"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    assert out.strip() == "", f"tracked files now ignored: {out}"
