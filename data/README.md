# Data

- `synthetic_spy_daily.csv` — **SYNTHETIC. NOT REAL SPY PRICES.** Randomly generated
  (seeded, regime-switching random walk with quarterly synthetic dividends) by
  `scripts/make_synthetic.py` so the demo and tests run offline. Results on it
  say nothing about SPY.
- `spy_daily.csv` — real SPY history written by `scripts/download_spy.py`.
  Not committed (git-ignored).
