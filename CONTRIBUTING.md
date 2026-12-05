# Contributing

Thanks for helping. Bug reports, fixes, strategies, docs and research are all welcome.

## Setting up

```bash
git clone https://github.com/Space-Paragon1/Event-Driven-Trading-System.git
cd Event-Driven-Trading-System
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
make install                                         # editable install, dev tools, git hooks
make check                                           # what CI runs
```

`make check` runs Ruff (lint and format), strict mypy over `src/`, and the tests with
branch coverage, which must stay at or above 90 %. Run `make help` for the other targets.

## Making a change

1. **Open an issue first** for anything larger than a fix, so we can agree on the approach
   before you write it. [`ROADMAP.md`](ROADMAP.md) lists what is planned.
2. **Write the test with the change.** A test should fail without the change. Where it
   matters, check that it does: break the line the test is about and watch it fail. Tests
   that pass whatever the code does are worse than none.
3. **Keep the engine causal.** Nothing may use a bar before it has closed: orders placed on
   bar *t* fill on a later bar, sizes use the previous slice's equity, and warm-up data never
   reaches the portfolio. If a change touches timing, add a test that would catch
   look-ahead.
4. **Update the docs in the same change:** the README for anything a user sees, and an entry
   under `Unreleased` in [`CHANGELOG.md`](CHANGELOG.md). Tick the roadmap item if it closes
   one.
5. **Run `make check`** and open a pull request. CI runs the tests on Linux, macOS and
   Windows, and Python 3.11 to 3.14.

## Style

- Ruff formats the code; `make format` applies it.
- Every function in `src/` is typed, and mypy runs in strict mode.
- Docstrings say what a thing does and why, not how; comments explain what the code cannot.
- Commit messages: a short imperative subject ("Reject orders the account cannot fund"),
  then a body saying what changed and why.

## Adding a strategy

Subclass `Strategy` (one symbol at a time) or `PortfolioStrategy` (every symbol of a time
slice), register it in [`signal/registry.py`](src/trading/signal/registry.py), add its
parameters to `StrategyConfig`, and test it against hand-made bars whose correct signals
you can work out. If you claim it works, add it to
[`docs/research/study.yaml`](docs/research/study.yaml) and run `make research`: the report
shows how it does out of sample, after costs.

## Conduct and security

Everyone taking part agrees to the [code of conduct](CODE_OF_CONDUCT.md). Report security
problems privately, as [`SECURITY.md`](SECURITY.md) explains, not in a public issue.
