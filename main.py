#!/usr/bin/env python3
"""Sprint bot for the Dec 14 six-hour pump.fun paper replay.

Idea in one breath: most bonding-curve coins die quietly, a few
burst and then collapse, so the money is in the middle of a burst
that has already shown real demand. This bot waits for that proof,
buys a small ticket, and leaves on the first of four exits: a
banked gain, a cut loss, a give-back from the peak, or old age.
It would rather hold five small maybes than one big conviction.

Everything is deterministic: mints are scanned in sorted order,
there is no clock and no dice anywhere in the file.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# Sizing: ten tickets of stack, half the stack always kept in cash.
TICKET_LAMPORTS = LAMPORTS // 10
SMALLEST_TICKET = 12_000_000
CASH_FLOOR = LAMPORTS // 2
MAX_POSITIONS = 5

# Entry gate: a curve with real money in it, already moving.
MIN_CURVE_SOL = 1.5
MAX_CURVE_SOL = 90
MIN_TRADES_SEEN = 5
MEMORY_BATCHES = 20
RISE_FLOOR = 0.02
RISE_CEILING = 0.35
STILL_CLIMBING = 0.004

# Exits, as fractions of entry cost.
BANK_AT = 0.13
CUT_AT = -0.07
TRAIL_ARMS_AT = 0.07
TRAIL_GIVES_BACK = 0.04
MAX_HOLD_BATCHES = 55
COOLDOWN_BATCHES = 120  # a sold mint rests before any re-entry


class Book:
    """Everything the bot remembers between batches."""

    def __init__(self):
        self.batch = 0
        self.prices = {}
        self.entry_batch = {}
        self.peak_gain = {}
        self.ever_bought = set()
        self.cooldown_until = {}


book = Book()


def curve_price(curve):
    """Spot price in lamports per token, or None for a dead curve."""
    if curve.virtual_token_reserves <= 0:
        return None
    if curve.virtual_quote_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def remember_prices(state):
    for mint in sorted(state.curves):
        curve = state.curves[mint]
        if curve.complete:
            continue
        price = curve_price(curve)
        if price is None:
            continue
        trail = book.prices.setdefault(mint, deque(maxlen=MEMORY_BATCHES))
        if trail and trail[-1][0] == book.batch:
            continue
        trail.append((book.batch, price))


def momentum(mint):
    """(rise over memory, rise over last few batches), or None."""
    trail = book.prices.get(mint)
    if not trail or len(trail) < 5:
        return None
    oldest = trail[0][1]
    recent = trail[-4][1]
    latest = trail[-1][1]
    if oldest <= 0 or recent <= 0:
        return None
    return latest / oldest - 1.0, latest / recent - 1.0


def position_gain(state, mint):
    held = state.positions[mint]
    curve = state.curves.get(mint)
    if held.token_amount <= 0 or held.cost_lamports <= 0 or curve is None:
        return None
    price = curve_price(curve)
    if price is None:
        return None
    return held.token_amount * price / held.cost_lamports - 1.0


def exit_orders(state):
    orders = []
    for mint in sorted(state.positions):
        gain = position_gain(state, mint)
        if gain is None:
            continue
        book.entry_batch.setdefault(mint, book.batch)
        peak = max(book.peak_gain.get(mint, gain), gain)
        book.peak_gain[mint] = peak
        aged_out = book.batch - book.entry_batch[mint] >= MAX_HOLD_BATCHES
        gave_back = peak >= TRAIL_ARMS_AT and gain <= peak - TRAIL_GIVES_BACK
        if gain >= BANK_AT or gain <= CUT_AT or gave_back or aged_out:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": 800,
            })
            book.cooldown_until[mint] = book.batch + COOLDOWN_BATCHES
            book.entry_batch.pop(mint, None)
            book.peak_gain.pop(mint, None)
    return orders


def candidate_score(state, mint):
    """Higher is better; None means do not touch this coin."""
    curve = state.curves[mint]
    if curve.complete or mint in state.positions:
        return None
    if book.batch < book.cooldown_until.get(mint, 0):
        return None
    curve_sol = curve.real_quote_reserves / LAMPORTS
    if curve_sol < MIN_CURVE_SOL or curve_sol > MAX_CURVE_SOL:
        return None
    if curve.trades < MIN_TRADES_SEEN:
        return None
    seen = momentum(mint)
    if seen is None:
        return None
    rise, recent = seen
    if rise < RISE_FLOOR or rise > RISE_CEILING:
        return None
    if recent < STILL_CLIMBING:
        return None
    if state.max_buy_lamports(mint) < SMALLEST_TICKET:
        return None
    novelty = 0.0 if mint in book.ever_bought else 10.0
    sweet_spot = 1.0 - abs(rise - 0.12)
    depth = min(curve_sol / 30.0, 1.0)
    return novelty + sweet_spot + depth * 0.25 + recent


def entry_orders(state, free_slots):
    if free_slots <= 0:
        return []
    scored = []
    for mint in sorted(state.curves):
        value = candidate_score(state, mint)
        if value is not None:
            scored.append((value, mint))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    orders = []
    spendable = state.free_cash_lamports() - CASH_FLOOR
    for _value, mint in scored:
        if len(orders) >= free_slots or spendable < SMALLEST_TICKET:
            break
        # Breadth first: cover many mints before revisiting any.
        if mint in book.ever_bought and len(book.ever_bought) < 24:
            continue
        cap = state.max_buy_lamports(mint) * 95 // 100
        size = min(TICKET_LAMPORTS, cap, spendable)
        if size < SMALLEST_TICKET:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": size,
            "max_slippage_bps": 600,
        })
        book.ever_bought.add(mint)
        book.entry_batch[mint] = book.batch
        book.peak_gain[mint] = 0.0
        spendable -= size + state.tx_fee_lamports()
    return orders


def on_batch(state, batch):
    book.batch += 1
    remember_prices(state)
    orders = exit_orders(state)
    leaving = {order["mint"] for order in orders}
    still_held = sum(1 for m in state.positions if m not in leaving)
    in_flight = sum(
        1 for pending in state.pending.values()
        if pending.order["side"] == "buy"
    )
    orders.extend(entry_orders(state, MAX_POSITIONS - still_held - in_flight))
    return orders[:state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
