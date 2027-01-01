# Data

- `synthetic_spy_daily.csv` — **SYNTHETIC. NOT REAL SPY PRICES.** Randomly generated
  (seeded, regime-switching random walk with quarterly synthetic dividends) by
  `scripts/make_synthetic.py` so the demo and tests run offline. Results on it
  say nothing about SPY.
- `spy_daily.csv` — real SPY history written by `scripts/download_spy.py`.
  Not committed (git-ignored).
- Everything else in this folder is git-ignored too (#43): real minute bars,
  feed checks, universes and any other download stay on the machine that made
  them. Only this README and `synthetic_*.csv` files are committable.
  `tests/test_gitignore.py` checks these rules.

## Before every commit

This repository is public, so check what you are about to publish:

1. Run `git diff --cached --name-only` and read the staged changes with
   `git diff --cached`.
2. Unstage anything that holds real market data, broker or account exports,
   logs, keys or other credentials, even when its name fits an exception such
   as `synthetic_*.csv`. The exceptions are a naming convention, not a privacy
   check.
3. Run `python -m pytest tests/test_gitignore.py`.
