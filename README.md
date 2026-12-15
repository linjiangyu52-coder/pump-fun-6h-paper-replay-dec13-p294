# Survivor Pullback — Pump.fun 6h Paper Replay Bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/pump-fun-6h-paper-replay-dec13-p294/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/pump-fun-6h-paper-replay-dec13-p294/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by `net_pnl`), entered in
[Pump.fun 6h Free Paper Replay: Top 10 Bots Share $2 (Dec 13)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
on [make.fun](https://make.fun). Paper money only; no real funds are traded.

## Strategy

Most fresh pump.fun curves die within minutes, so the bot never buys a launch
and never chases a vertical. It buys only a survivor's pullback:

- **Survivor filter** — at least 15 SOL of real reserves, 20+ distinct
  buyers, at least 800 slots old, virtual quote reserves under 72 SOL, and
  the creator has never sold.
- **Pullback entry** — price at least 18% under the coin's peak while recent
  (700-slot) flow has already turned buy-dominant again (buys at least 1.6x
  sells and at least 1.5 SOL bought). One main attempt per coin, ever.
- **Sizing** — 0.20 SOL tickets, bounded by the harness cap of 1% of real
  reserves per batch. Pyramid adds are implemented but disabled: local dev
  grading showed adds and larger tickets both hurt through slippage into
  strength.
- **Exits** — stop-loss at -12%, trailing stop 12% under the peak once up
  25%, half banked at +50%, plus quiet-tape and age-out exits, and an
  immediate exit if the creator sells into a weak position.
- **Probe sleeve** — 0.012 SOL probes on broadly-bought coins until 21
  distinct mints have traded, keeping the round-trip guardrail fed.

Decisions depend only on the hello caps and each batch's events; orders are
emitted in a fixed order and no clock, environment or randomness is read, so
the two graded executions produce byte-identical action logs.

## Layout

- `main.py` — the bot (entrypoint, Python 3.13, standard library only)
- `vendor/makefun_bot.py` — the official make.fun Python SDK shim from the
  competition kit, vendored unchanged
- `.makefun/owner.json` — wallet claim file for this repository
- `LICENSE` — MIT

## Local grading

With the competition kit unpacked:

```sh
node cli/makefun.mjs grade-local --kit <kit> --bot . --driver process --worktree
```

Dev-window result at submission time: net PnL about +0.13 SOL, max drawdown
about 1.3%, guardrails met (30 coins with a round trip of at least 0.01 SOL).
