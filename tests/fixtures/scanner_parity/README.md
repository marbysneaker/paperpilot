# Scanner parity fixtures (issue #45)

**SYNTHETIC. Not market data.** These fixtures exist so the live 09:45 scan and
the backtest scanner can be compared offline on the same one-minute bars.

The catalog is `catalog.json`. Bar construction lives in
`research/scanner_parity.py` so the sessions stay deterministic and small enough
for CI. No API keys, account numbers, or paper fills are stored here.

Historical SIP/IEX minute files and live scan STATE records are not in this
folder. See `research/scanner_parity.md` for the unavailable-evidence list.
