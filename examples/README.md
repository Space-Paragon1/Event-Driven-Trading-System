# Examples

Each one runs on synthetic data in a few seconds, except the paper trader, which needs
Alpaca paper keys. Run them from the repository root after `pip install -e .`:

| Example | Shows |
|---|---|
| [`custom_strategy.py`](custom_strategy.py) | Writing a strategy and backtesting it against buy and hold |
| [`sweep.py`](sweep.py) | A parameter sweep in parallel, and the deflated Sharpe ratio of its winner |
| [`walk_forward.py`](walk_forward.py) | Walk-forward validation with a bootstrap interval for the result |
| [`paper_trading.py`](paper_trading.py) | A custom strategy on live bars, against an Alpaca paper account |

```bash
python examples/custom_strategy.py
python examples/paper_trading.py --iterations 3   # dry run; needs APCA_API_KEY_ID and APCA_API_SECRET_KEY
```

The tests run every example, so they stay in step with the code.
