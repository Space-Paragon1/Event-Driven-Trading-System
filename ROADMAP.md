# Roadmap

This is the plan for the project from the first commit to 1.0 and beyond. Work happens in
phase order, top to bottom. An item is checked only when it meets the definition of done.

## Goal

A backtesting and paper-trading engine for US equities whose results can be trusted. The
same strategy code runs unchanged in a backtest, on a paper account and, after a gate, on a
live account.

"Top-tier" means the project is:

- **Correct.** No look-ahead, exact accounting, and every such property pinned by a test.
- **Reproducible.** The same config and data give the same result, every time.
- **Honest.** Research reports out-of-sample results after costs, including negative ones.
- **Operable.** The paper trader runs unattended, survives restarts and reports problems.
- **Usable.** It installs from PyPI and has a docs site, examples and an API reference.

## Scope

**In scope:** daily and intraday (1 minute and up) bars; US equities and ETFs; market, limit
and stop orders; long and short; one portfolio across many symbols; Alpaca as the broker.

**Out of scope:** tick-level or order-book simulation, high-frequency trading, options,
futures, crypto, a graphical trading app, and more than one broker before 1.0.

## Definition of done

An item is done when it is implemented, covered by tests, passes `make check` (ruff, strict
mypy, coverage at least 90%) and is committed. User-facing documentation is a release gate:
each release phase brings the README and changelog up to date with everything before it.

## Status

| Phase | Release | Status |
|---|---|---|
| 0. Foundations | 0.1.0 | Done |
| 1. Trustworthy backtester | 0.2.0 | Done |
| 2. Portfolio realism | 0.3.0 | Done |
| 3. Research tools | 0.3.0 | Done |
| 4. Paper trading | 0.3.0 | Done |
| 5. Release 0.3.0 | 0.3.0 | Done |
| 6. Paper trading as a service | 1.0.0 | Done except the four-week paper run |
| 7. Simulation realism | 1.0.0 | Done |
| 8. Research evidence | 1.0.0 | Done |
| 9. Docs and distribution | 1.0.0 | Done |
| 10. Live trading (gated) | after 1.0 | Gated: no strategy has passed Phase 8 |

Phases 6 to 8 were planned as 0.4.0 and 0.5.0 and shipped together in 1.0.0.

---

## Phase 0: Foundations (0.1.0)

- [x] Package under `src/trading`, `pyproject.toml`, MIT license
- [x] Typed, immutable event types and a FIFO publish/subscribe bus
- [x] Data feeds: synthetic, CSV and Yahoo Finance
- [x] Pipeline: strategy, order manager, risk manager, execution, portfolio, metrics
- [x] SQLite run store

## Phase 1: Trustworthy backtester (0.2.0)

- [x] Event loop that settles each bar's events before reading the next bar
- [x] Fills at the next bar's open, with adverse slippage and per-share commission
- [x] Average-cost accounting for longs, shorts and flips, with property-based tests
- [x] Target-position order manager that nets working orders
- [x] Risk manager: position limit, and a drawdown breaker that never blocks reducing risk
- [x] Metrics marked to market every bar: CAGR, volatility, Sharpe, Sortino, Calmar,
      drawdown depth and duration, round-trip stats, buy-and-hold benchmark
- [x] Typed, validated config with "did you mean" errors
- [x] `trading-backtest` CLI with JSON output
- [x] Strategies: MA crossover, Wilder RSI and a random baseline, behind a registry
- [x] Three-panel chart: price with fills, equity against benchmark, drawdown
- [x] CI on Linux, macOS and Windows for Python 3.11 to 3.14; ruff, strict mypy,
      pre-commit hooks, Makefile
- [x] README and changelog for 0.2.0

## Phase 2: Portfolio realism (0.3.0)

- [x] Several symbols traded as one portfolio, with correlated synthetic data
- [x] Limit and stop orders, with day and good-till-cancelled time in force
- [x] Partial fills capped at a share of each bar's volume; minimum commission
- [x] Position sizing: fixed shares, percent of equity, ATR risk
- [x] Protective exits: stop-loss (percent or ATR) and take-profit
- [x] Risk limits on position value per symbol and on gross leverage
- [x] Strategies: buy and hold, momentum rotation, pairs
- [x] Versioned SQLite schema for multi-symbol runs

## Phase 3: Research tools (0.3.0)

- [x] Parameter sweeps over a grid, run in parallel and ranked by any metric (`sweep`)
- [x] Walk-forward validation, rolling or anchored (`walk-forward`)
- [x] Sweeps and walk-forward results stored in SQLite; `runs` lists stored runs

## Phase 4: Paper trading (0.3.0)

- [x] One pipeline builder shared by backtests and paper trading (`build_components`)
- [x] Alpaca client: account, clock, positions, orders and bars, with retries and
      idempotent order IDs; paper endpoint only
- [x] Broker execution: one order in flight per symbol, orders resized for fills that arrive
      while they wait, protective exits checked on completed bars
- [x] Paper trader: pre-flight checks, indicator warm-up, trades only completed bars,
      cancels its orders on exit
- [x] Dry-run mode: live bars, simulated fills, nothing sent to the broker
- [x] Tests: client against a fake HTTP transport, execution against a fake broker, trader
      end to end with a fake clock
- [x] `paper` CLI command
- [x] `make check` green

## Phase 5: Release 0.3.0

- [x] Console script renamed to `trading`, with `trading-backtest` kept as an alias
- [x] Version bumped to 0.3.0 and the demo chart regenerated
- [x] README covers phases 2 to 4, with an up-to-date Limitations section
- [x] Changelog entry for 0.3.0
- [x] Tags `v0.1.0` and `v0.2.0` created (the changelog already links to them)
- [x] Pushed to `main` with CI green, tagged `v0.3.0`, GitHub release published

## Phase 6: Paper trading as a service (0.4.0)

- [x] `paper` section in the config file (timeframe, warm-up, polling, data feed)
- [x] Start each strategy in its current position: carry the last warm-up signal into
      trading, in backtests and paper trading alike (buy-and-hold used to never enter after
      a warm-up)
- [x] Late fills on a cancelled order are brought back to the target (the position used to
      drift until the next signal)
- [x] Protective exits rest at the broker as one-cancels-other orders, so they act within a
      bar and while the trader is down
- [x] Restart-safe: resumes from broker positions and orders without duplicating orders
- [x] Market calendar: waits for the open and skips holidays and early closes
- [x] Graceful shutdown on SIGTERM
- [x] Safety limits: maximum daily loss, maximum orders per day, kill switch
- [x] Structured JSON logs and a heartbeat
- [x] Alerts on errors and fills through a webhook
- [x] Dockerfile and Compose file, with secrets from the environment
- [x] Deployment guide for a small cloud VM
- [x] Daily report comparing paper fills with a backtest over the same bars
- [ ] Four weeks of unattended paper trading, with results recorded in `docs/`

## Phase 7: Simulation realism (0.5.0)

- [x] Exchange calendar for synthetic data: holidays and early closes
- [x] Short borrow fees and interest on cash
- [x] Buying-power check: orders the account cannot fund are rejected
- [x] Spread- and volume-based slippage model alongside fixed basis points
- [x] Local cache of downloaded bars with checksums, so research reruns offline

## Phase 8: Research evidence (0.5.0)

- [x] Benchmark-relative metrics: alpha, beta, information ratio
- [x] Bootstrap confidence intervals for Sharpe ratio and return
- [x] Multiple-testing correction for sweeps (deflated Sharpe ratio)
- [x] Walk-forward study of every built-in strategy on 10+ years of a liquid ETF basket,
      after costs
- [x] Research report in `docs/research/`, negative results included, rebuilt by one command

## Phase 9: Docs and distribution (1.0.0)

- [x] Documentation site on GitHub Pages: tutorial, architecture, config reference, API
      reference
- [x] Examples: custom strategy, sweep, walk-forward, paper trading
- [x] Published to PyPI from tagged releases with trusted publishing
- [x] Coverage reported from CI instead of a hard-coded badge
- [x] Throughput benchmark (bars per second) tracked in CI
- [x] CONTRIBUTING, SECURITY, code of conduct, issue and pull request templates
- [x] Dependabot for Python dependencies and GitHub Actions
- [x] Public API documented with a deprecation policy; 1.0.0 released

## Phase 10: Live trading (after 1.0, gated)

This phase starts only when both are true:

1. Phase 6 paper trading ran four weeks with fills tracking the backtest within an agreed
   bound.
2. Phase 8 found a strategy with positive out-of-sample risk-adjusted returns after costs.

- [ ] Live endpoint behind an explicit flag and an interactive confirmation
- [ ] Hard limits checked before every order: order value, daily loss, position size
- [ ] Small starting allocation, scaled up only on evidence
