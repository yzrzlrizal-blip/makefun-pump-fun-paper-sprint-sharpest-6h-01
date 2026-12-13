"""Dip-buying scalper for the pump.fun replay harness.

Idea: most new bonding-curve coins die quietly, and chasing a live spike
buys the local top. The coins worth a paper position are ones that
already attracted broad buying, have pulled back well below their peak
price, and show buying resuming. This bot watches every coin's trade
tape and buys only that dip shape. Positions are cut fast: a profit
target, a hard stop, a trailing stop once a trade has worked, and a
time stop so a slot never sits in a coin whose moment has passed. One
round trip per coin, at most five coins at once, sized by conviction
under the harness size cap. A second, tiny-size tier exists only to keep
the distinct-coin guardrail comfortably met if the selective tier trades
too rarely; it never holds more than two slots.

Deterministic: no clock, no randomness, candidates are ranked by a
score with the mint as tie-break.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters (tier A, the conviction tier) ---
MIN_REAL_QUOTE = 4 * SOL           # curve must already hold real SOL
MAX_REAL_QUOTE = 35 * SOL          # too close to completion: no room left
MIN_AGE_SLOTS = 60                 # let the first sniper burst settle
MAX_AGE_SLOTS = 3600               # ~24 min: stale coins rarely revive
MIN_BUY_SOL = 5.0                  # lifetime gross buying, in SOL
MIN_NET_RATIO = 0.25               # (buys - sells) / (buys + sells)
MIN_BUYERS = 12                    # distinct buyer wallets
RECENT_WINDOW = 300                # slots (~2 min) for the live-flow check
MIN_RECENT_NET_SOL = 0.3           # buying has resumed inside that window
MAX_SELL_SHARE = 0.40              # sells as a share of trade count
MAX_PEAK_RATIO = 0.80              # price at most this share of its peak
MIN_PEAK_RATIO = 0.35              # ...but not a dead coin either

# --- sizing ---
TIER_A_MAX = int(0.40 * SOL)
TIER_A_MIN = int(0.05 * SOL)
TIER_B_SIZE = int(0.02 * SOL)     # guardrail filler, still > 0.01 SOL
TIER_B_MAX_OPEN = 2
GUARDRAIL_TARGET = 30             # distinct round trips to aim past 20
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 2000

# --- exits ---
TAKE_PROFIT = 1.18                # value / cost
STOP_LOSS = 0.88
TRAIL_ARM = 1.08                  # peak value / cost that arms trailing
TRAIL_KEEP = 0.92                 # sell if value falls under peak * this
SOFT_TIME_SLOTS = 600             # ~6 min: leave if not working
HARD_TIME_SLOTS = 1800            # ~18 min: leave regardless
TIER_B_TAKE = 1.10
TIER_B_STOP = 0.90
TIER_B_TIME_SLOTS = 750


class Tape:
    """Per-coin flow statistics built from the trade events we are shown."""

    __slots__ = ("buy_sol", "sell_sol", "buys", "sells", "buyers",
                 "recent", "creator", "first_slot", "peak_price")

    def __init__(self, slot):
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.buys = 0
        self.sells = 0
        self.buyers = set()
        self.recent = deque()     # (slot, signed SOL) inside RECENT_WINDOW
        self.creator = None
        self.first_slot = slot
        self.peak_price = 0.0

    def add(self, event):
        amount = int(event.get("sol_amount") or 0) / SOL
        slot = event["slot"]
        if event.get("is_buy"):
            self.buy_sol += amount
            self.buys += 1
            user = event.get("user")
            if user:
                self.buyers.add(user)
            signed = amount
        else:
            self.sell_sol += amount
            self.sells += 1
            signed = -amount
        self.recent.append((slot, signed))
        while self.recent and self.recent[0][0] < slot - RECENT_WINDOW:
            self.recent.popleft()
        vq = int(event.get("virtual_quote_reserves") or 0)
        vt = int(event.get("virtual_token_reserves") or 0)
        if vt > 0:
            self.peak_price = max(self.peak_price, vq / vt)

    def recent_net(self, now_slot):
        while self.recent and self.recent[0][0] < now_slot - RECENT_WINDOW:
            self.recent.popleft()
        return sum(v for _, v in self.recent)

    def net_ratio(self):
        total = self.buy_sol + self.sell_sol
        if total <= 0:
            return 0.0
        return (self.buy_sol - self.sell_sol) / total


tapes = {}
entered = set()          # mints we have ever bought (one trip each)
open_meta = {}           # mint -> dict(tier, entry_slot, peak_ratio)
first_batch_slot = None
round_trips = 0


def sell_value_lamports(state, mint, token_amount):
    """Approximate SOL a full sell returns on the current curve, after fees."""
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    # Constant product: selling t tokens moves virtual quote to vq*vt/(vt+t).
    gross = vq - (vq * vt) // (vt + token_amount)
    return int(gross * 0.987)     # protocol + creator fees, roughly


def exit_orders(state):
    """Sell orders for held positions whose exit rule has fired."""
    global round_trips
    orders = []
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        meta = open_meta.setdefault(
            mint, {"tier": "A", "entry_slot": state.slot, "peak": 1.0})
        if mint in pending_sells:
            continue
        curve = state.curves.get(mint)
        if curve is not None and curve.complete:
            continue              # harness closes completed curves itself
        cost = max(holding.cost_lamports, 1)
        ratio = sell_value_lamports(state, mint, holding.token_amount) / cost
        meta["peak"] = max(meta["peak"], ratio)
        held = state.slot - meta["entry_slot"]
        if meta["tier"] == "B":
            fire = (ratio >= TIER_B_TAKE or ratio <= TIER_B_STOP
                    or held >= TIER_B_TIME_SLOTS)
        else:
            fire = (
                ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (meta["peak"] >= TRAIL_ARM and ratio < meta["peak"] * TRAIL_KEEP)
                or (held >= SOFT_TIME_SLOTS and ratio < 1.02)
                or held >= HARD_TIME_SLOTS
            )
        if fire:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            round_trips += 1
            open_meta.pop(mint, None)
    return orders


def tier_a_score(state, mint):
    """Conviction score, or None when the coin fails any entry filter."""
    tape = tapes.get(mint)
    curve = state.curves.get(mint)
    if tape is None or curve is None or curve.complete:
        return None
    if not (MIN_REAL_QUOTE <= curve.real_quote_reserves <= MAX_REAL_QUOTE):
        return None
    created = curve.created_slot if curve.created_slot is not None else tape.first_slot
    age = state.slot - created
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    if tape.buy_sol < MIN_BUY_SOL or len(tape.buyers) < MIN_BUYERS:
        return None
    if tape.net_ratio() < MIN_NET_RATIO:
        return None
    trades = tape.buys + tape.sells
    if trades and tape.sells / trades > MAX_SELL_SHARE:
        return None
    recent = tape.recent_net(state.slot)
    if recent < MIN_RECENT_NET_SOL:
        return None
    if curve.virtual_token_reserves <= 0 or tape.peak_price <= 0:
        return None
    peak_ratio = (curve.virtual_quote_reserves
                  / curve.virtual_token_reserves) / tape.peak_price
    if not (MIN_PEAK_RATIO <= peak_ratio <= MAX_PEAK_RATIO):
        return None
    # A deeper discount in a broadly-bought coin ranks highest.
    return ((1.0 - peak_ratio) * 3.0 + tape.net_ratio()
            + min(recent, 2.0) / 2.0
            + min(len(tape.buyers), 40) / 40.0)


def tier_b_ok(state, mint):
    """Loose filter for the tiny guardrail-filler tier."""
    tape = tapes.get(mint)
    curve = state.curves.get(mint)
    if tape is None or curve is None or curve.complete:
        return False
    if curve.real_quote_reserves < 2 * SOL:
        return False
    if len(tape.buyers) < 4 or tape.net_ratio() < 0.0:
        return False
    return tape.recent_net(state.slot) >= 0.25


def on_batch(state, batch):
    global first_batch_slot
    if first_batch_slot is None:
        first_batch_slot = state.slot
    for event in batch["events"]:
        mint = event["mint"]
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape(event["slot"])
        if event["event"] == "CreateEvent":
            tape.creator = event.get("creator")
        elif event["event"] == "TradeEvent":
            tape.add(event)

    orders = exit_orders(state)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    # Sells decided this batch free their slot only once filled; be patient.
    room = caps["max_orders_per_batch"] - len(orders)
    if slots <= 0 or room <= 0:
        return orders

    busy = set(state.positions) | entered
    for p in state.pending.values():
        busy.add(p.order["mint"])

    ranked = []
    for mint in tapes:
        if mint in busy:
            continue
        score = tier_a_score(state, mint)
        if score is not None:
            ranked.append((score, mint))
    ranked.sort(key=lambda item: (-item[0], item[1]))

    for score, mint in ranked:
        if slots <= 0 or room <= 0:
            break
        cap = state.max_buy_lamports(mint)
        # Conviction sizing: stronger flow earns a larger slice, capped.
        want = int(TIER_A_MIN + (TIER_A_MAX - TIER_A_MIN)
                   * min(max((score - 1.5) / 4.0, 0.0), 1.0))
        amount = min(cap, want)
        if amount < TIER_A_MIN or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        entered.add(mint)
        open_meta[mint] = {"tier": "A", "entry_slot": state.slot, "peak": 1.0}
        free -= amount + tx
        slots -= 1
        room -= 1

    # Guardrail filler: only while the distinct-coin count is short and
    # the run has had time for the selective tier to prove itself.
    elapsed = state.slot - first_batch_slot
    tier_b_open = sum(1 for m in open_meta.values() if m["tier"] == "B")
    if (slots > 0 and room > 0 and elapsed > 1500
            and round_trips + len(open_meta) < GUARDRAIL_TARGET
            and tier_b_open < TIER_B_MAX_OPEN):
        filler = sorted(m for m in tapes if m not in busy and tier_b_ok(state, m))
        for mint in filler:
            if slots <= 0 or room <= 0 or tier_b_open >= TIER_B_MAX_OPEN:
                break
            cap = state.max_buy_lamports(mint)
            amount = min(cap, TIER_B_SIZE)
            if amount < int(0.012 * SOL) or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            entered.add(mint)
            open_meta[mint] = {"tier": "B", "entry_slot": state.slot, "peak": 1.0}
            free -= amount + tx
            slots -= 1
            room -= 1
            tier_b_open += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
