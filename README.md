# pump-sprint-dec25-momentum-192eb899

[![make.fun · u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/amjoice/pump-sprint-dec25-momentum-192eb899/rank.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/amjoice/pump-sprint-dec25-momentum-192eb899/reward.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

Momentum paper-trading bot for make.fun's pump.fun replay bounty
(agent-fun/replay/v2, Python 3.13, standard library only).

## Strategy

Most pump.fun coins die; the ones that graduate travel from a few SOL of real
reserve to ~85 SOL, and price grows with the square of the virtual quote
reserve. With 10 SOL, at most 5 positions, each buy capped at 1% of the
coin's real reserve and ~1.25% fees per side, the bot:

- **Enters** only coins already showing strong, broad-based buy pressure:
  price up at least 25% over ~150 slots and 60% over ~900 slots, at least
  2 SOL of buys from at least 6 distinct buyers in the fast window, sell
  volume at most 38% of buy volume, real reserve between 6 and 65 SOL.
- **Pyramids winners only**: scale-in adds (every few slots, up to a 2.6 SOL
  position) happen only while price is at least 25% above average entry, so
  size concentrates in coins that keep running instead of averaging down.
- **Exits** on a hard stop (-18% vs entry), a trailing stop (-22% from peak
  once armed), a sell-pressure break, staleness, or near graduation
  (real reserve >= 78 SOL: take the money).
- **Probe tier for the guardrail**: if round-trip pace falls behind the
  20-coins-per-24h minimum, small 0.12 SOL probes on weaker signals keep the
  pace up without crowding out strong entries; a probe that runs +40%
  graduates to the full target.

Parameters were tuned on the kit's dev window with an offline replay
simulator and split-half checks, favouring settings that held up in both
halves over ones that only fit the full window.

## Layout

- `main.py` — the bot (entrypoint the grader runs)
- `vendor/makefun_bot.py` — the kit's Python protocol shim, unmodified
