# Configuration

Every setting has a default, so a config file only needs what it changes:

```yaml
# my.yaml
simulation:
  symbols: [SPY, TLT]
  data_source: yfinance
  start: "2015-01-01"
  end: "2025-01-01"
strategy:
  type: momentum_rotation
```

```bash
trading --config my.yaml                  # options on the command line override the file
trading --config my.yaml --strategy rsi
```

In Python, start from the defaults or a file and override with dotted keys:

```python
from trading import BacktestConfig

config = BacktestConfig.from_yaml("my.yaml").with_overrides({"risk.max_drawdown_pct": 15})
```

**Validation.** Every value is checked when the config is built, with the key in the
message. Unknown keys are refused with a suggestion (`unknown config key
'strategy.fast_perod' (did you mean 'fast_period'?)`), so a typo cannot silently fall back
to a default. Settings that
contradict each other are refused too, such as a `pairs` strategy without exactly two
symbols or without `order_manager.allow_short`.

**Sweeps** vary any key below except those in `simulation`, `persistence` and
`visualization`, which every run of a sweep shares.

**Environment variables.** Secrets never go in config files:

| Variable | Used by |
|---|---|
| `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY` | `trading paper`: Alpaca paper-trading keys |
| `TRADING_ALERT_WEBHOOK` | Paper trading and `trading compare --alert`: a Slack-compatible webhook |
| `TRADING_LOG_FORMAT` | The default of `--log-format`: `text` or `json` |

## Reference

Generated from [`config/default.yaml`](https://github.com/Space-Paragon1/Event-Driven-Trading-System/blob/main/config/default.yaml),
whose values a test holds equal to the built-in defaults. `null` turns a setting off.

<!-- config-reference -->
