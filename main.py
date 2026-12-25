"""Pump.fun paper-sprint bot: momentum entries, scale-ins, trailing exits.

agent-fun/replay/v2. Capital 10 SOL, at most 5 open positions, each buy capped
at 1% of the coin's real quote reserve, ~1.25% fees per side plus a small tx
fee, 2-slot latency. Net PnL over an unseen 24h window is the score; at least
20 coins need a >=0.01 SOL round trip and drawdown must stay under 50%.

Idea: most pump.fun coins die, but the ones that graduate travel from a few
SOL of real reserve to ~85 SOL, and price grows with the square of the virtual
quote reserve. So: only buy coins already showing strong, broad-based buy
pressure at a meaningful reserve, scale in while momentum persists (the 1%
cap forces many small adds), and leave on a trailing stop, a hard stop, a
sell-pressure break, or staleness. Never hold a dying coin hoping.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

PARAMS = {
    # entry gates
    "min_rq": 6.0,            # real quote reserve, SOL
    "max_rq": 65.0,
    "max_age_slots": 30000,   # ~3.3h at 0.4s/slot
    "gain_fast": 0.25,        # price gain over fast window
    "fast_slots": 150,
    "gain_slow": 0.60,        # price gain over slow window
    "slow_slots": 900,
    "min_buy_vol": 2.0,       # SOL bought in fast window
    "max_sell_ratio": 0.38,   # sell vol / buy vol in fast window
    "min_buys": 8,
    "min_buyers": 6,
    "min_score": 0.0,
    # probe tier: weaker signal, small stake, pyramids only if it proves out.
    # Also keeps the >=20 round-trip guardrail pace up in a quiet window.
    "probe_gain_fast": 0.18,
    "probe_gain_slow": 0.45,
    "probe_min_buy_vol": 1.5,
    "probe_min_buys": 6,
    "probe_min_buyers": 5,
    "probe_max_sell_ratio": 0.45,
    "probe_target_sol": 0.12,
    "probe_min_free_slots": 3,
    # probes only fire when round-trip pace is behind 20 per 24h window
    # (216k slots), so they never crowd out strong signals in a busy window
    "window_slots": 216000,
    "probe_pace_factor": 1.15,
    "probe_max_age_slots": 15000,
    "pyramid_gain": 0.40,     # probe graduates to full target above this gain
    # sizing
    "target_sol": 2.6,        # max cost per position
    "add_gap_slots": 5,      # min slots between buys on one coin
    "add_min_gain": 0.25,     # only add if price >= entry*(1+this): pyramid winners
    "reserve_cash_sol": 0.4,  # keep this much cash unspent
    # exits
    "trail": 0.22,            # sell if price falls this far from peak
    "trail_arm": 0.12,        # ...once peak is this far above entry
    "stop": 0.18,             # hard stop below average entry
    "stale_slots": 4500,
    "stale_gain": 0.10,
    "lock_rq": 78.0,          # near graduation: take the money
    "pressure_drop": 0.08,    # sell-pressure exit needs this drop from peak
    "reentry_cooldown": 6000,
    "max_entries_per_coin": 2,
}


class Coin:
    __slots__ = ("mint", "created", "hist", "trades", "peak", "entry_slot",
                 "last_buy_slot", "sell_pending_slot", "entries", "last_exit_slot",
                 "bought_cost", "probe")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = slot
        # hist rows: (slot, price, rq_sol, cum_buy_vol, cum_sell_vol, cum_buys)
        self.hist = deque()
        self.trades = deque()  # (slot, is_buy, vol_sol, user)
        self.peak = 0.0
        self.entry_slot = None
        self.last_buy_slot = -10**9
        self.sell_pending_slot = None
        self.entries = 0
        self.last_exit_slot = -10**9
        self.bought_cost = 0
        self.probe = False


class Strategy:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.coins = {}
        self.cum = {}  # mint -> [buy_vol, sell_vol, buys]
        self.round_trips = 0
        self.start_slot = None

    # -- bookkeeping -----------------------------------------------------
    def _coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
            self.cum[mint] = [0.0, 0.0, 0]
        return c

    def _ingest(self, state, batch):
        slot = state.slot
        if self.start_slot is None:
            self.start_slot = slot
        touched = []
        for e in batch["events"]:
            mint = e["mint"]
            c = self._coin(mint, e["slot"])
            if e["event"] == "CreateEvent":
                c.created = e["slot"]
            elif e["event"] == "TradeEvent":
                vol = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
                cum = self.cum[mint]
                if e["is_buy"]:
                    cum[0] += vol
                    cum[2] += 1
                else:
                    cum[1] += vol
                c.trades.append((e["slot"], bool(e["is_buy"]), vol, e.get("user", "")))
                curve = state.curves.get(mint)
                if curve is not None and curve.virtual_token_reserves > 0:
                    price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                    rq = curve.real_quote_reserves / SOL
                    if not c.hist or c.hist[-1][0] != e["slot"]:
                        c.hist.append((e["slot"], price, rq, cum[0], cum[1], cum[2]))
                    else:
                        c.hist[-1] = (e["slot"], price, rq, cum[0], cum[1], cum[2])
                touched.append(mint)
            # prune old history (keep a little beyond the slow window)
            cutoff = slot - self.p["slow_slots"] - 300
            while len(c.hist) > 2 and c.hist[0][0] < cutoff:
                c.hist.popleft()
            while c.trades and c.trades[0][0] < slot - self.p["fast_slots"] - 50:
                c.trades.popleft()
        return touched

    def _price_at(self, c, slot):
        """Last recorded price at or before slot, or None."""
        best = None
        for row in c.hist:
            if row[0] > slot:
                break
            best = row[1]
        return best

    def _window(self, c, slot, span):
        """(buy_vol, sell_vol, buys, unique_buyers) over the last span slots."""
        bv = sv = 0.0
        buys = 0
        buyers = set()
        for s, is_buy, vol, user in c.trades:
            if s < slot - span:
                continue
            if is_buy:
                bv += vol
                buys += 1
                buyers.add(user)
            else:
                sv += vol
        return bv, sv, buys, len(buyers)

    # -- decisions -------------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        slot = state.slot
        touched = self._ingest(state, batch)
        orders = []
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()

        # exits first: they free position slots
        for mint, holding in list(state.positions.items()):
            c = self._coin(mint, slot)
            curve = state.curves.get(mint)
            if curve is None or curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            if c.entry_slot is None:
                c.entry_slot = slot
                c.peak = price
            c.peak = max(c.peak, price)
            entry_price = holding.cost_lamports / max(1, holding.token_amount)
            gain = price / entry_price - 1.0 if entry_price > 0 else 0.0
            rq = curve.real_quote_reserves / SOL
            reason = None
            if curve.complete or rq >= p["lock_rq"]:
                reason = "lock"
            elif gain <= -p["stop"]:
                reason = "stop"
            elif c.peak >= entry_price * (1 + p["trail_arm"]) and \
                    price <= c.peak * (1 - p["trail"]):
                reason = "trail"
            elif slot - c.entry_slot >= p["stale_slots"] and gain < p["stale_gain"]:
                reason = "stale"
            elif price <= c.peak * (1 - p["pressure_drop"]):
                bv, sv, _, _ = self._window(c, slot, p["fast_slots"])
                if sv > bv * 1.2 and sv > 0.8:
                    reason = "pressure"
            if reason and c.sell_pending_slot is None and len(orders) < max_orders:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": 9000})
                c.sell_pending_slot = slot
                free -= tx

        # clear sell-pending flags for coins no longer held
        for mint, c in self.coins.items():
            if c.sell_pending_slot is not None and mint not in state.positions \
                    and slot - c.sell_pending_slot > 4:
                c.sell_pending_slot = None
                if c.entry_slot is not None:
                    c.entry_slot = None
                    c.peak = 0.0
                    c.last_exit_slot = slot
                    self.round_trips += 1

        slots_free = caps["max_open_positions"] - state.committed_position_count()
        # count sells just sent as freeing a slot only next batches; be safe
        candidates = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in state.positions:
                continue
            seen.add(mint)
            c = self.coins[mint]
            if c.entries >= p["max_entries_per_coin"]:
                continue
            if slot - c.last_exit_slot < p["reentry_cooldown"]:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
                continue
            rq = curve.real_quote_reserves / SOL
            if not (p["min_rq"] <= rq <= p["max_rq"]):
                continue
            if slot - c.created > p["max_age_slots"]:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            fast_ref = self._price_at(c, slot - p["fast_slots"])
            slow_ref = self._price_at(c, slot - p["slow_slots"])
            if fast_ref is None:
                continue
            gain_fast = price / fast_ref - 1.0
            gain_slow = price / slow_ref - 1.0 if slow_ref else gain_fast
            bv, sv, buys, buyers = self._window(c, slot, p["fast_slots"])
            sell_ratio = sv / bv if bv > 0 else 9.9
            strong = gain_fast >= p["gain_fast"] and gain_slow >= p["gain_slow"] \
                and bv >= p["min_buy_vol"] and buys >= p["min_buys"] \
                and buyers >= p["min_buyers"] and sell_ratio <= p["max_sell_ratio"]
            probe = gain_fast >= p["probe_gain_fast"] \
                and gain_slow >= p["probe_gain_slow"] \
                and bv >= p["probe_min_buy_vol"] and buys >= p["probe_min_buys"] \
                and buyers >= p["probe_min_buyers"] \
                and sell_ratio <= p["probe_max_sell_ratio"] \
                and slot - c.created <= p["probe_max_age_slots"]
            if not strong and not probe:
                continue
            score = gain_fast * 2 + gain_slow + min(bv, 12.0) / 12.0 - sell_ratio
            if strong:
                score += 10.0  # strong signals always outrank probes
            if score >= p["min_score"]:
                candidates.append((score, mint, not strong))
        candidates.sort(reverse=True)

        elapsed = slot - (self.start_slot or slot)
        pace_needed = 20.0 * elapsed / p["window_slots"] * p["probe_pace_factor"]
        probe_allowed = elapsed > 30000 and \
            (self.round_trips + len(state.positions)) < pace_needed
        for score, mint, is_probe in candidates:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            if is_probe and (not probe_allowed
                             or slots_free < p["probe_min_free_slots"]):
                continue  # keep slots open for strong signals
            cap = state.max_buy_lamports(mint)
            tier_target = p["probe_target_sol"] if is_probe else p["target_sol"]
            amount = min(cap, int(tier_target * SOL))
            if amount < SOL // 100:  # need >=0.01 SOL for the round-trip bar
                continue
            if free - amount - tx < int(p["reserve_cash_sol"] * SOL):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": 6000})
            c = self.coins[mint]
            c.last_buy_slot = slot
            c.probe = is_probe
            c.entries += 1
            if c.entry_slot is None:
                c.entry_slot = slot
            free -= amount + tx
            slots_free -= 1

        # scale-ins on held coins whose momentum is intact
        for mint, holding in list(state.positions.items()):
            if len(orders) >= max_orders:
                break
            c = self.coins.get(mint)
            if c is None or c.sell_pending_slot is not None:
                continue
            if slot - c.last_buy_slot < p["add_gap_slots"]:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
                continue
            rq = curve.real_quote_reserves / SOL
            if rq > p["max_rq"] + 25:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            entry_price = holding.cost_lamports / max(1, holding.token_amount)
            gain_now = price / entry_price - 1.0 if entry_price > 0 else 0.0
            if gain_now < p["add_min_gain"]:
                continue
            # a probe that has run hard graduates to the full target
            eff_target = p["target_sol"] if (not c.probe
                                             or gain_now >= p["pyramid_gain"]) \
                else p["probe_target_sol"]
            if holding.cost_lamports >= int(eff_target * SOL):
                continue
            bv, sv, buys, buyers = self._window(c, slot, p["fast_slots"])
            if bv < p["min_buy_vol"] * 0.5 or (bv > 0 and sv / bv > 0.55):
                continue
            cap = state.max_buy_lamports(mint)
            room = int(eff_target * SOL) - holding.cost_lamports
            amount = min(cap, room)
            if amount < SOL // 200:
                continue
            if free - amount - tx < int(p["reserve_cash_sol"] * SOL):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": 6000})
            c.last_buy_slot = slot
            free -= amount + tx

        return orders


_strategy = Strategy()


def on_batch(state, batch):
    return _strategy.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
