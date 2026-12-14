#!/usr/bin/env python3
"""Dec 14 paper sprint bot: catch the middle of a burst, leave early.

Revised exits: take-profit banked a touch earlier.

Bonding-curve bursts overshoot then collapse, so this bot buys only
after a coin has proven demand (a moderate rise over recent batches,
still climbing, real SOL in the curve), keeps tickets small so no
single rug matters, and exits on take-profit, a tight stop, a
trailing give-back, or a hard time stop, whichever fires first.
Breadth across many distinct mints beats conviction in one.

Deterministic throughout: sorted scans, no clock, no randomness.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

TICKET = SOL // 10
MIN_TICKET = 12_000_000
MAX_HELD = 5  # breadth across mints, never one big bet
RESERVE = SOL // 2
QUOTE_MIN = 3 * SOL // 2
QUOTE_MAX = 90 * SOL
TRADES_MIN = 5
WINDOW = 20
RISE_LO = 0.02
RISE_HI = 0.35
RECENT_LO = 0.004
TAKE = 0.13  # revised: bank gains a touch earlier
STOP = -0.07
TRAIL_ON = 0.07
TRAIL_GIVE = 0.04
HOLD_MAX = 55
REST = 120  # batches before a sold mint may be re-entered

history = {}
marks = {}
seen_mints = set()
rest_until = {}
batch_no = 0


def spot(curve):
    if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def track(state):
    for mint in sorted(state.curves):
        curve = state.curves[mint]
        if curve.complete:
            continue
        price = spot(curve)
        if price is None:
            continue
        rows = history.setdefault(mint, deque(maxlen=WINDOW))
        if not rows or rows[-1][0] != batch_no:
            rows.append((batch_no, price))


def moves(mint):
    rows = history.get(mint)
    if not rows or len(rows) < 5 or rows[0][1] <= 0 or rows[-4][1] <= 0:
        return None
    return rows[-1][1] / rows[0][1] - 1.0, rows[-1][1] / rows[-4][1] - 1.0


def sells(state):
    orders = []
    for mint in sorted(state.positions):
        held = state.positions[mint]
        curve = state.curves.get(mint)
        if held.token_amount <= 0 or held.cost_lamports <= 0 or curve is None:
            continue
        price = spot(curve)
        if price is None:
            continue
        gain = held.token_amount * price / held.cost_lamports - 1.0
        mark = marks.setdefault(mint, {"batch": batch_no, "peak": gain})
        mark["peak"] = max(mark["peak"], gain)
        stale = batch_no - mark["batch"] >= HOLD_MAX
        trailed = mark["peak"] >= TRAIL_ON and gain <= mark["peak"] - TRAIL_GIVE
        if gain >= TAKE or gain <= STOP or trailed or stale:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": held.token_amount,
                           "max_slippage_bps": 800})
            rest_until[mint] = batch_no + REST
            marks.pop(mint, None)
    return orders


def score(state, mint):
    curve = state.curves[mint]
    if curve.complete or mint in state.positions:
        return None
    if batch_no < rest_until.get(mint, 0):
        return None
    if not QUOTE_MIN <= curve.real_quote_reserves <= QUOTE_MAX:
        return None
    if curve.trades < TRADES_MIN:
        return None
    got = moves(mint)
    if got is None:
        return None
    window_rise, recent_rise = got
    if not RISE_LO <= window_rise <= RISE_HI or recent_rise < RECENT_LO:
        return None
    if state.max_buy_lamports(mint) < MIN_TICKET:
        return None
    fresh = 0.0 if mint in seen_mints else 10.0
    shape = 1.0 - abs(window_rise - 0.12)
    depth = min(curve.real_quote_reserves / (30 * SOL), 1.0)
    return fresh + shape + depth * 0.25 + recent_rise


def buys(state, slots):
    if slots <= 0:
        return []
    ranked = []
    for mint in sorted(state.curves):
        value = score(state, mint)
        if value is not None:
            ranked.append((value, mint))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]))
    orders = []
    budget = state.free_cash_lamports() - RESERVE
    for _value, mint in ranked:
        if len(orders) >= slots or budget < MIN_TICKET:
            break
        if mint in seen_mints and len(seen_mints) < 24:
            continue
        size = min(TICKET, state.max_buy_lamports(mint) * 95 // 100, budget)
        if size < MIN_TICKET:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": size, "max_slippage_bps": 600})
        seen_mints.add(mint)
        marks[mint] = {"batch": batch_no, "peak": 0.0}
        budget -= size + state.tx_fee_lamports()
    return orders


def on_batch(state, batch):
    global batch_no
    batch_no += 1
    track(state)
    out = sells(state)
    leaving = {order["mint"] for order in out}
    held_after = len([m for m in state.positions if m not in leaving])
    pending = sum(1 for p in state.pending.values() if p.order["side"] == "buy")
    out.extend(buys(state, MAX_HELD - held_after - pending))
    return out[:state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
