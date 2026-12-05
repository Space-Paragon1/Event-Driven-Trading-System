# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.0.0] - 2026-12-05

The first stable release. The Python API on the documentation site's API reference, the
`trading` command, and the config and study file formats are now public API, changed only
as the [stability policy](https://space-paragon1.github.io/Event-Driven-Trading-System/stability/) describes. Since 0.3.0: costs modelled closer
to a broker (buying power, spread and market impact), benchmark-relative metrics,
bootstrap confidence intervals and the deflated Sharpe ratio, a reproducible walk-forward
study of every built-in strategy, examples, a documentation site, and releases on PyPI.

### Added

- **Alpha, beta, information ratio and tracking error** against the buy-and-hold
  benchmark, bar by bar. The benchmark buys every symbol at its first close in equal
  amounts and holds; a symbol not trading yet counts as cash. Alpha is Jensen's, annualised
  over `metrics.risk_free_rate`. The report adds `alpha_pct`, `beta`, `information_ratio`
  and `tracking_error_pct` (with defaults, so stored reports still load), and sweeps and
  walk-forward runs can rank by them, `tracking_error_pct` lowest first. Walk-forward's
  out-of-sample report chains each test window's benchmark, as it chains their equity.
  `PerformanceMetrics.benchmark_curve()` returns the benchmark's value at each bar, as
  does `BacktestResult.benchmark_curve`.
- **Documentation site** for GitHub Pages, built with MkDocs: a tutorial, the user guide
  (this README), an architecture guide, a configuration reference generated from
  `config/default.yaml` (every key now has a comment, and a test keeps it that way), the
  examples, the research study, the deployment guide, and an API reference generated from
  the docstrings. `make docs` builds it; CI builds it with `--strict` on every pull request
  and deploys it from `main`.
- **Stability policy** ([`docs/stability.md`](docs/stability.md)): what is public API (the
  names on the API reference page, the command line, the config and study formats),
  semantic versioning from 1.0.0, and deprecations that warn for at least one minor
  release and six months before a major release removes them.
- `trading` exports `Direction`, `MarketDataEvent`, `PortfolioStrategy` and `HOLD`, so a
  strategy needs one import.
- **Coverage from CI.** The docs workflow measures coverage on every push to `main` and
  publishes a badge with the site; the README's badge reads it instead of a number typed
  by hand. CI's job summary shows coverage by file.
- **Throughput benchmark** (`tools/benchmark.py`, `make bench`): bars a second for a
  ten-symbol, ten-year backtest. CI measures it on every push to `main`, keeps the history
  on the site's Benchmarks page, and warns when it falls below three quarters of the
  recent median.
- **Release workflow.** Pushing a tag `vX.Y.Z` checks it against the version and the
  changelog, runs the tests, publishes to PyPI with trusted publishing, and creates the
  GitHub release with the changelog's notes. [`RELEASING.md`](RELEASING.md) has the
  one-time PyPI setup and the steps of a release.
- **Examples** in [`examples/`](examples/README.md): a custom strategy backtested
  against buy and hold, a parallel sweep with its deflated Sharpe ratio, walk-forward
  validation with a bootstrap interval, and a custom strategy paper trading against Alpaca.
  They are type-checked, and the tests run each one.
- `trading --help` lists `trading study`.
- **Contributor guides:** `CONTRIBUTING.md` (setup, the change checklist, adding a
  strategy), `SECURITY.md` (private vulnerability reports and what is in scope), a code of
  conduct, issue forms for bugs and feature requests, and a pull request template.
- **Dependabot** opens a weekly pull request for each of the Python dependencies, the
  GitHub Actions and the Docker base image, with updates grouped.
- **`trading study SPEC`** runs a research study described in YAML (a base config, the
  walk-forward windows, and each strategy's overrides and grid): it walks every strategy
  forward, sweeps each over the whole period, and writes `README.md` and `equity.png`:
  out-of-sample results with bootstrap intervals, benchmark-relative metrics, generated
  findings, the whole-period sweep with its deflated Sharpe ratio, every fold, and the
  checksums of the cached data. `make research` rebuilds
  [`docs/research/`](docs/research/README.md), a study of every built-in strategy over
  2010–2024 on eight liquid ETFs, after costs. None beat buy and hold out of sample.
- **Deflated Sharpe ratio for sweeps** (Bailey and López de Prado, 2014): after the best
  run, a sweep prints the probability that its true Sharpe ratio is above zero, measured
  against the best Sharpe ratio luck alone would reach in as many trials and allowing for
  the skew and kurtosis of its returns. In `--json` output and the stored sweep summary
  as `deflated_sharpe`. Reports add `skewness` and `kurtosis` of per-bar returns (JSON
  only). `stats` gains `probabilistic_sharpe_ratio`, `expected_max_sharpe` and
  `deflated_sharpe_ratio`; the published example (0.9004) is a test.
- **Bootstrap confidence intervals** for the Sharpe ratio and total return:
  `--bootstrap N` (`metrics.bootstrap`) on a backtest or a walk-forward run resamples the
  per-bar returns `N` times with the stationary bootstrap (blocks of random length
  averaging `metrics.bootstrap_block`, by default the cube root of the bars) and prints
  the central `metrics.confidence` (0.95) range of each. Seeded, so reruns agree. In
  `--json` output as `confidence` (`out_of_sample_confidence` for walk-forward), and on
  `BacktestResult.confidence` and `WalkForwardResult.oos_confidence`. Sweeps never
  bootstrap their runs.
- A `paper` config section (`timeframe`, `warmup_bars`, `poll_seconds`, `settle_seconds`,
  `feed`), so a paper-trading session is described by one file. The `paper` command's
  options override it, and each stored session records the settings it ran with.
- **Resuming a paper session** (`trading paper --resume`, `paper.resume`). The trader
  continues the latest session stored for the same symbols instead of starting flat. It
  rebuilds that session's virtual cash and positions from the broker's fills, including
  fills made while it was down, and refuses to start if they do not match the paper account
  or if the symbols have orders it did not place. It then replaces the previous session's
  open orders, re-places exits (ATR stops keep their level) and completes orders it had
  not finished. Nothing is bought twice, and a position a protective exit closed stays
  closed until the next signal. With no earlier session it starts a new one.
- **Market calendar for paper trading.** The trader reads Alpaca's calendar and trades only
  bars in regular trading hours: pre- and post-market bars, bars after an early close, and
  bars on weekends and holidays are skipped. Once the market has closed and its last bar is
  in, it sleeps until a minute before the next open instead of polling all night. Adds a
  dependency on `tzdata`, for New York time where the system has no time zone database.
- **Safety limits for paper trading.** A kill switch (`paper.kill_switch`, a file whose
  existence stops the trader from starting and halts a running one) and a daily order limit
  (`paper.max_orders_per_day`, default 200). The limit counts orders sent to the broker in
  the traded symbols, including those sent earlier the same day. Once it is reached, new
  entries are refused, protective exits still go out, and the trader halts. A halted
  session reports `halted` and `trading paper` exits with status 1.
- `risk.max_daily_loss_pct`: refuses new exposure once equity has fallen this far below the
  previous trading day's close, until the next trading day. It applies to backtests and
  paper trading alike. Off by default.
- **Graceful shutdown.** SIGTERM (as sent by `docker stop` or `systemctl stop`) and Ctrl-C
  let the paper trader finish the step it is on, or cut its sleep short, then wind down as
  usual: open orders cancelled, protective exits left resting, the report printed and the
  run stored as finished. A second signal stops it at once. The session report says what
  stopped it (`stopped_by`).
- **Structured JSON logs.** `--log-format json`, or `TRADING_LOG_FORMAT=json` in the
  environment, writes each log line as a JSON object with `time`, `level`, `logger` and
  `message`. Lines about an event add `event` (such as `fill` or `risk_veto`) and the
  event's fields, and lines from a paper session add its `run_id`. Text stays the default.
- **Heartbeat for paper trading.** Every `paper.heartbeat_seconds` (default 300), while
  trading and while asleep, the trader logs its status: market open or closed, bars traded,
  equity, positions, working orders, orders sent today and broker failures in a row. With
  `paper.heartbeat_file` set it also rewrites that file with the status as JSON, so a
  health check can tell a working trader from a stuck one. A last beat records how the
  session ended (`stopped`, `halted` or `failed`).
- **Alerts through a webhook.** With `TRADING_ALERT_WEBHOOK` set, the paper trader posts
  each fill, each error (anything it logs at ERROR, such as a halt, and the error that ends
  a session or stops it from starting) and the start and end of each session as JSON, with
  a `text` field for Slack-style webhooks. `paper.alert_on` chooses which. A background
  thread sends them, with retries, so a slow webhook never holds up trading. The URL is
  read from the environment only: it is a secret, and the config is stored with each run.
  A session that fails now also logs its error, so it reaches JSON logs and alerts.
- **Docker.** A two-stage `Dockerfile` whose image runs as an unprivileged user and holds
  no secrets, and a `compose.yaml` that runs the paper trader as a service. Secrets come
  from a git-ignored `.env` (template: `.env.example`), settings from `config/paper.yaml`
  and state from a volume. It logs JSON, has a health check, and restarts after crashes
  and reboots. A trader that a safety limit stops from starting raises
  `SafetyLimitError`, which is logged as a warning rather than alerted, so Docker
  restarting a halted trader does not repeat the halt's alert.
- `trading health`: reads a paper trader's heartbeat file and exits 0 if the trader is
  running and on time, or 1 if it stopped, halted, failed or went quiet. The Compose
  health check uses it.
- **Download cache.** `--cache-dir DIR` (`simulation.cache_dir`) keeps each Yahoo
  Finance download as a CSV named after the symbol, interval and dates, with a SHA-256
  checksum beside it in `sha256sum` format. Later runs of the same request read the file
  instead of the network, so research reruns offline and on the same data. A file that no
  longer matches its checksum, or has none, raises `DataError` rather than being replaced.
  Ranges that have not ended yet in New York are not cached. Files are written under a
  temporary name and renamed after their checksum, so an interrupted write leaves nothing
  half-cached. Sweeps and walk-forward runs use the cache too.
- **Spread and market-impact slippage.** Beside the fixed `execution.slippage_bps`, fills
  can pay half of `execution.spread_bps`, a quoted spread, and a square-root market impact,
  `execution.impact × σ × sqrt(shares / ADV)`. σ (the stdev of close-to-close log returns)
  and ADV (average volume per bar) are measured over the `execution.volume_window` (20)
  bars before the fill bar, never the bar being traded, and each fill pays impact on the
  shares it fills. Both are 0 by default, so results do not change.
  `ExecutionSimulator.slippage(symbol, shares)` gives the current cost, and `fill_price`
  takes the symbol and shares too.
- **Buying-power check.** The execution simulator rejects an order the account cannot
  fund when it arrives: with it added, positions (at their last close) and open orders (at
  their limit, stop or reference price) may be worth at most `portfolio.margin_multiplier`
  times the latest equity. The new key defaults to 2 (Reg T margin); 1 is a cash account
  and `null` turns the check off. Orders that reduce exposure, protective exits included,
  always go through. A rejection is an `OrderCancelledEvent` with the reason
  `rejected: insufficient buying power: needs …, has …`. Dry runs check too; paper
  sessions leave it to the broker. The default backtest is unchanged: its
  `risk.max_gross_leverage` of 2 already kept it within twice its equity.
- **Interest on cash and short borrow fees.** `portfolio.interest_rate_pct` is paid on
  cash, `portfolio.margin_rate_pct` is charged on a negative balance and
  `portfolio.borrow_rate_pct` on the value of short positions. All are annual rates, 0 by
  default, accrued at each bar's close on calendar time (actual/360) from the balances
  held at the close before. Each payment is a new `CashFlowEvent`, stored in a new
  `cash_flows` table and logged at DEBUG. The report adds `interest` and `borrow_fees`.
  Borrow fees also count against the short trade that held the position, even when a fill
  has covered it since, and against the symbol's net P&L. A resumed paper session keeps the
  interest and fees of the one before.
- **`trading compare`**: a daily report on how a paper session differs from a backtest of
  its config over the same bars. The backtest warms up on the session's own warm-up bars
  and starts in its position. The report compares fill prices (in basis points, worse is
  positive, averaged by value) and quantities, lists fills on one side only and paper fills
  still waiting for their bar, and shows each day's equity, returns, commissions and the
  annualised tracking error. A resumed session is compared as a whole. `--json` prints it
  all, and `--alert` posts the day's report to the webhook as a new `report` alert kind
  (added to `paper.alert_on`'s default). Paper sessions now store their warm-up bars in a
  new `warmup_bars` table, so they can be replayed exactly. The schema version is
  unchanged, since the change only adds a table, which older versions ignore.
- A deployment guide, [`docs/deployment.md`](docs/deployment.md), from a fresh cloud VM to
  an unattended paper trader. It covers preparing and securing the VM, secrets, a dry run,
  daily operation, monitoring with a dead man's switch, nightly backups of the run store,
  updates and rollbacks, and troubleshooting. A test checks that every `trading` command
  in the guide and the README is valid.
- `TargetEvent`: the order manager publishes each change of a symbol's target position,
  and the run store records it in a new `targets` table.
- `runs.resumed_from` links a resumed session to the one it continued. The SQLite schema is
  at version 4; version 3 databases are migrated in place.

### Changed

- **The package is `event-trading-system` on PyPI**, as `event-driven-trading-system`
  belongs to another project there. `import trading` and the `trading` command are
  unchanged. The HTTP User-Agent, the Docker image and the install hints in error
  messages use the new name.
- **Synthetic bars follow the New York Stock Exchange's calendar.** There are no bars on
  its holidays, and its early-close days have a 3.5-hour session, with drift, variance and
  volume scaled to match. The calendar (`trading.market_data.nyse`) is worked out from the
  exchange's rules, including observed holidays, Good Friday and its unscheduled closures,
  and matches the published calendar for every trading day and early close from 2000 to
  2027. Seeded synthetic runs therefore give different results: `simulation.calendar:
  weekdays` restores the previous bars exactly.
- **Paper-trading stop-losses and take-profits rest at Alpaca.** A stop and a take-profit
  for one position are sent as a single one-cancels-other order, and a lone one as a plain
  `gtc` stop or limit order, so they act within a bar and while the trader is down. They
  used to be checked only against completed bars and only while the trader ran. Because
  Alpaca holds the shares behind a resting exit, exits come off the broker while another
  order for the symbol works and are checked on completed bars meanwhile; the same applies
  to exits Alpaca refuses. When the trader stops it still cancels its other orders, but
  leaves the exits resting to protect the positions it leaves behind.
- Dry-run paper sessions are stored as runs of kind `dry-run` instead of `paper`, so they
  are never resumed.
- Paper sessions record their start and finish times from the trader's clock.

### Fixed

- **Strategies started flat after a warm-up and waited for their next signal**, so
  buy-and-hold never entered in paper trading or in walk-forward test windows, and a
  crossover strategy sat out a trend that began during warm-up. Each symbol's last BUY,
  SELL or EXIT from the warm-up is now carried into trading, so the strategy starts in its
  current position. Walk-forward results change accordingly.
- **Late fills on a cancelled order left a paper position off target.** If the broker filled
  more of an order after it was cancelled and replaced, the replacement could not grow past
  what risk had approved, so the difference stayed until the next signal. The order manager
  now orders it back to the target once the replacement has finished, once per episode, and
  never after a protective exit. Broker execution also sizes waiting orders against the
  fills the pipeline had seen, not ones still queued. Backtests are unaffected: the
  simulator cancels synchronously.

## [0.3.0] - 2026-11-29

Portfolios, realistic orders, research tools and paper trading. Backtests that use only
0.2.0 features are unaffected: the README demo reproduces its 0.2.0 numbers exactly.

### Added

- **Portfolios.** Several symbols trade as one account (`simulation.symbols`, `--symbols`).
  Feeds are merged into time slices, the benchmark is equal-weight buy-and-hold, and the
  report adds a per-symbol breakdown. Synthetic symbols can share a market factor
  (`simulation.correlation`), and CSV paths take a `{symbol}` template.
- **Orders.** Limit and stop orders, day and good-till-cancelled time in force, reduce-only
  orders, fills capped at a share of bar volume (`execution.max_volume_pct`), a minimum
  commission, and cancellation through `CancelOrderEvent` and `OrderCancelledEvent`.
- **Position sizing.** `fixed`, `percent` of equity, or `atr` risk-based
  (`order_manager.sizing`, `--sizing`, `--percent`), with optional limit entries.
- **Exits.** Stop-loss (percent or ATR) and take-profit orders kept on every open position
  (`exits`, `--stop-loss`, `--take-profit`).
- **Risk limits** on position value per symbol and on gross leverage. Every limit can be
  disabled with `null`.
- **Strategies:** `buy_and_hold`, and the cross-sectional `momentum_rotation` and `pairs`,
  built on the new `PortfolioStrategy` base class. Strategies can emit `EXIT` to go flat.
- **Research.** `trading sweep` runs a parameter grid in parallel and ranks the results;
  `trading walk-forward` tunes on rolling or anchored windows and reports chained
  out-of-sample performance and walk-forward efficiency. Both are stored in SQLite, and
  `trading runs` lists everything stored.
- **Paper trading.** `trading paper` runs any strategy on live Alpaca bars against an
  Alpaca paper account (paper endpoint only), with pre-flight checks, indicator warm-up,
  idempotent order submission and a `--dry-run` mode that simulates fills.
- Turnover and risk-veto count in the performance report.
- A [roadmap](ROADMAP.md) from foundations to 1.0.

### Changed

- The command is now `trading`. `trading-backtest` still works as an alias.
- `simulation.symbols` replaces `simulation.symbol`, which is still accepted.
- `PortfolioUpdateEvent` describes the whole portfolio: cash, equity and one
  `PositionSnapshot` per symbol, in place of the single-position fields.
- A new signal cancels the symbol's working orders and replaces them with one order sized
  against the filled position.
- The SQLite schema is at version 3. Version 2 databases are migrated in place. Runs record
  a `kind` (`backtest` or `paper`), and new tables hold positions, cancellations and sweeps.
- The backtest engine accepts a warm-up period that primes the strategy and indicators
  without trading.

## [0.2.0] - 2026-11-17

This release fixes bugs that made 0.1.0 backtest results meaningless, so results from 0.1.0
are not comparable with this version.

### Fixed

- **Every order was priced off the final bar.** Feeds published all bars to the bus before
  it was drained, so every signal, order and fill was processed after the last bar. All
  fills happened at roughly the final close, and P&L was essentially commissions. The
  engine now drives the bus one bar at a time.
- **Look-ahead bias.** Orders filled at the close of the bar that generated them. They now
  fill at the next bar's open.
- **Short-position accounting.** Selling from flat booked the full sale notional as realized
  P&L with an average cost of 0. Position accounting now handles longs, shorts, partial
  closes and flips.
- **Metrics on a trade-sampled curve.** Equity was recorded only on fills, which hid drawdowns
  between trades, and Sharpe was annualised with √252 regardless of bar size. Equity is now
  marked to market every bar, and annualisation follows the data interval.
- **Win rate counted fills, not trades.** A buy above the previous average cost counted as a
  "win". Win rate, profit factor and average P&L now use closed round trips, net of
  commission.
- **Exposure stacking.** Every BUY signal added another fixed-size lot, without limit. Orders
  are now sized to a target position, net of working orders.
- **Risk checks used stale positions**, and the drawdown check blocked orders that would
  reduce risk. Both are fixed.
- **Unknown strategy names silently ran the random strategy.** They now raise a config error
  with a suggestion.
- **The package could not be installed** (invalid build backend). `pip install .` now works.

### Added

- `trading-backtest` console script, `python -m trading`, and `--json`, `--csv`, `--source`,
  `--quantity`, `--allow-short`, `--db`, `-v`/`-q` and `--version` flags.
- Typed, validated configuration (`BacktestConfig`) with "did you mean" hints for unknown
  keys.
- `Strategy` base class, strategy registry, and incremental `SMA` / Wilder `RSI` indicators.
- Long/short support (`order_manager.allow_short`).
- Metrics: CAGR, volatility, Sortino, Calmar, drawdown duration, profit factor, exposure,
  buy-and-hold benchmark, total commission, configurable risk-free rate.
- `BacktestResult` with the equity curve, prices, fills and trades for programmatic use.
- A three-panel chart (price with fills, equity vs. benchmark, drawdown) that renders
  headless.
- CSV data source wired into config and the CLI, with column, date-order and value
  validation.
- SQLite `runs` table and per-row `run_id`, a single-transaction write with rollback on
  error, and schema versioning.
- Optional dependency extras: `[data]` (yfinance), `[viz]` (matplotlib), `[all]`, `[dev]`.
- Strict mypy, ruff, pre-commit hooks, a Makefile and GitHub Actions CI (Linux, macOS and
  Windows; Python 3.11–3.14).
- 220+ tests, including end-to-end causality and accounting invariants, property-based
  tests, and a regression test for each fix above.

### Changed

- The synthetic feed now generates daily business-day bars from a geometric Brownian motion
  (`n_bars`, `annual_drift`, `annual_volatility`). It previously produced a minute-bar
  random walk.
- Slippage is adverse (buys pay more, sells receive less) instead of symmetric random noise.
- Order and fill IDs are sequential (`O000001`, `F000001`), so runs are reproducible.
- Per-bar log lines moved to DEBUG, and logs now go to stderr.
- `simulation.n_ticks` was renamed to `simulation.n_bars`. `--ticks` still works as an alias
  for `--bars`.
- `SignalGenerator` was renamed to `RandomStrategy`, and `MarketDataFeed` to `SyntheticFeed`.

### Removed

- `requirements.txt`. Dependencies live in `pyproject.toml` only.
- Generated artifacts (`trading.db`, chart PNGs) are no longer committed.

## [0.1.0]

- Initial event-driven pipeline: event bus, synthetic, CSV and Yahoo Finance feeds,
  MA-crossover, RSI and random strategies, order manager, risk manager, execution
  simulator, portfolio tracker, metrics, SQLite persistence and an equity chart.

[Unreleased]: https://github.com/Space-Paragon1/Event-Driven-Trading-System/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/Space-Paragon1/Event-Driven-Trading-System/compare/v0.3.0...v1.0.0
[0.3.0]: https://github.com/Space-Paragon1/Event-Driven-Trading-System/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Space-Paragon1/Event-Driven-Trading-System/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Space-Paragon1/Event-Driven-Trading-System/releases/tag/v0.1.0
