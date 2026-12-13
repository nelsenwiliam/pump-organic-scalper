"""Sharp paper-trading bot for the pump.fun replay harness (agent-fun/replay/v2).

What the dev tape taught me: buying raw momentum loses. The coins that kept
going shared a fingerprint early on -- many distinct buyers, no single wallet
dominating buy volume, almost nobody selling yet, and the creator still in.
That is organic demand, not a bundle waiting to dump. So entries are tiered:
tier A is that organic fingerprint and gets full size; tier B is broader
demand (more buyers, slightly looser concentration) at half size; tier C is a
small dip-buy on a coin that already proved it can hold real reserve, used
only to keep the round-trip pace up. Winners get one careful add and a
partial sale; everything leaves on a tight stop, a trailing stop, a creator
exit, or a time stop. Paper only: hello/batch/orders/slot is the whole
world here and no real funds ever move.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- tier A: organic demand --------------------------------------------------
A_BUYERS = 12
A_TOP_SHARE = 0.13        # biggest single buy / all buy volume so far
A_MAX_SELLERS = 4
A_MIN_BUY_SHARE = 0.90
A_MIN_REAL_SOL = 3.0
A_MAX_REAL_SOL = 60.0
A_MAX_AGE_SLOTS = 6000
A_MAX_STAKE_SOL = 0.40

# --- tier B: broad demand, half size -----------------------------------------
B_BUYERS = 25
B_TOP_SHARE = 0.18
B_MAX_SELLERS = 6
B_MIN_BUY_SHARE = 0.82
B_MIN_REAL_SOL = 5.0
B_MAX_REAL_SOL = 60.0
B_MAX_AGE_SLOTS = 6000
B_MAX_STAKE_SOL = 0.012

# --- tier C: dip on a proven curve, filler size ------------------------------
C_MIN_PEAK_REAL_SOL = 15.0
C_DIP = 0.35              # price down this far from its peak
C_MIN_REAL_SOL = 8.0
C_MAX_STAKE_SOL = 0.012

# --- tier D: broad tiny filler, only to keep the round-trip pace ------------
D_BUYERS = 8
D_TOP_SHARE = 0.35
D_MIN_BUY_SHARE = 0.60
D_MIN_REAL_SOL = 2.0
D_MAX_STAKE_SOL = 0.011

MIN_STAKE_SOL = 0.011
MAX_POSITION_SOL = 0.40
ADD_GAIN = 0.20
ADD_COOLDOWN_SLOTS = 150
SLIPPAGE_BPS = 4000
PACE_SLOTS = 10000        # after this, filler tiers open if pace is behind
PACE_TARGET = 22
REENTRY_COOLDOWN_SLOTS = 200
MAX_ENTRIES_PER_COIN = 3

# --- exits -------------------------------------------------------------------
HARD_STOP = 0.92          # marked value / cost (cost carries the buy fee)
TRAIL_ARM = 1.08
TRAIL_DROP = 0.06
PARTIAL_AT = 9.99
TAKE_PROFIT = 1.25
TIME_STOP_SLOTS = 270
TIME_STOP_GAIN = 1.10
MAX_HOLD_SLOTS = 270


class Coin:
    __slots__ = (
        "created_slot", "creator", "creator_sold", "buyers", "sellers",
        "buy_sol", "sell_sol", "biggest_buy", "peak_price", "peak_real",
        "flow", "entry_slot", "peak_ratio", "partial_done", "last_buy_slot",
        "ever_bought", "tier", "entries", "last_exit_slot",
    )

    def __init__(self, created_slot, creator):
        self.created_slot = created_slot
        self.creator = creator
        self.creator_sold = False
        self.buyers = set()
        self.sellers = set()
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.biggest_buy = 0.0
        self.peak_price = 0.0
        self.peak_real = 0.0
        self.flow = deque()       # (slot, signed_sol) for reversal checks
        self.entry_slot = None
        self.peak_ratio = 0.0
        self.partial_done = False
        self.last_buy_slot = -10 ** 9
        self.ever_bought = False
        self.tier = None
        self.entries = 0
        self.last_exit_slot = -10 ** 9


coins = {}
start_slot = None
closed_round_trips = 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def recent_net(coin, slot, window):
    while coin.flow and coin.flow[0][0] < slot - 4000:
        coin.flow.popleft()
    return sum(s for fslot, s in coin.flow if fslot >= slot - window)


def observe(state, batch):
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if e["event"] == "CreateEvent":
            if coin is None:
                coins[mint] = Coin(e["slot"], e.get("creator"))
            continue
        if e["event"] != "TradeEvent":
            continue
        if coin is None:
            coin = Coin(None, e.get("creator"))
            coins[mint] = coin
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price > coin.peak_price:
            coin.peak_price = price
        if curve is not None:
            real = curve.real_quote_reserves / SOL
            if real > coin.peak_real:
                coin.peak_real = real
        amount = int(e["sol_amount"]) / SOL
        if e["is_buy"]:
            coin.buyers.add(e["user"])
            coin.buy_sol += amount
            if amount > coin.biggest_buy:
                coin.biggest_buy = amount
            coin.flow.append((e["slot"], amount))
        else:
            coin.sellers.add(e["user"])
            coin.sell_sol += amount
            coin.flow.append((e["slot"], -amount))
            if coin.creator is not None and e["user"] == coin.creator:
                coin.creator_sold = True
        touched.append(mint)
    return touched


def exit_orders(state, slot):
    global closed_round_trips
    orders = []
    pending_sell = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "sell"}
    for mint in sorted(state.positions):
        if mint in pending_sell:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        holding = state.positions[mint]
        if holding.cost_lamports <= 0:
            continue
        ratio = holding.token_amount * price_of(curve) / holding.cost_lamports
        if ratio > coin.peak_ratio:
            coin.peak_ratio = ratio
        held = slot - coin.entry_slot if coin.entry_slot is not None else 0
        reason = None
        if ratio <= HARD_STOP:
            reason = "stop"
        elif coin.peak_ratio >= TRAIL_ARM and ratio <= coin.peak_ratio * (1 - TRAIL_DROP):
            reason = "trail"
        elif ratio >= TAKE_PROFIT:
            reason = "take"
        elif coin.creator_sold and ratio < 0.50:
            reason = "creator"
        elif recent_net(coin, slot, 120) <= -99 and ratio < 1.20:
            reason = "reversal"
        elif held >= MAX_HOLD_SLOTS:
            reason = "maxhold"
        elif held >= TIME_STOP_SLOTS and ratio < TIME_STOP_GAIN:
            reason = "time"
        if reason:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            coin.entry_slot = None
            coin.peak_ratio = 0.0
            coin.partial_done = False
            coin.last_exit_slot = slot
            closed_round_trips += 1
        elif ratio >= PARTIAL_AT and not coin.partial_done:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount // 2,
                           "max_slippage_bps": SLIPPAGE_BPS})
            coin.partial_done = True
    return orders


def classify(state, mint, slot, pace_needed):
    """Return (tier, score, max_stake_sol) for a fresh entry, else None."""
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    if coin.entries >= MAX_ENTRIES_PER_COIN:
        return None
    if coin.entries > 0 and slot - coin.last_exit_slot < REENTRY_COOLDOWN_SLOTS:
        return None
    if coin.created_slot is None:
        return None
    age = slot - coin.created_slot
    real = curve.real_quote_reserves / SOL
    buy_share = coin.buy_sol / (coin.buy_sol + coin.sell_sol) \
        if coin.buy_sol + coin.sell_sol > 0 else 0.0
    top_share = coin.biggest_buy / coin.buy_sol if coin.buy_sol > 0 else 1.0
    if (not coin.creator_sold and len(coin.buyers) >= A_BUYERS
            and top_share <= A_TOP_SHARE and len(coin.sellers) <= A_MAX_SELLERS
            and buy_share >= A_MIN_BUY_SHARE
            and A_MIN_REAL_SOL <= real <= A_MAX_REAL_SOL and age <= A_MAX_AGE_SLOTS):
        return ("A", 100.0 + len(coin.buyers), A_MAX_STAKE_SOL)
    if (pace_needed and coin.entries == 0 and len(coin.buyers) >= B_BUYERS and top_share <= B_TOP_SHARE
            and len(coin.sellers) <= B_MAX_SELLERS
            and buy_share >= B_MIN_BUY_SHARE
            and B_MIN_REAL_SOL <= real <= B_MAX_REAL_SOL and age <= B_MAX_AGE_SLOTS):
        return ("B", 50.0 + len(coin.buyers), B_MAX_STAKE_SOL)
    if pace_needed and coin.entries == 0 and coin.peak_real >= C_MIN_PEAK_REAL_SOL \
            and real >= C_MIN_REAL_SOL and coin.peak_price > 0:
        price = price_of(curve)
        if price <= coin.peak_price * (1 - C_DIP) \
                and recent_net(coin, slot, 150) > 0:
            return ("C", 10.0 + real, C_MAX_STAKE_SOL)
    if pace_needed and coin.entries == 0 and len(coin.buyers) >= D_BUYERS \
            and top_share <= D_TOP_SHARE and buy_share >= D_MIN_BUY_SHARE \
            and D_MIN_REAL_SOL <= real <= A_MAX_REAL_SOL and age <= A_MAX_AGE_SLOTS:
        return ("D", 1.0 + len(coin.buyers), D_MAX_STAKE_SOL)
    return None


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    touched = observe(state, batch)
    caps = state.hello["caps"]
    orders = exit_orders(state, slot)
    room = caps["max_orders_per_batch"] - len(orders)
    if room <= 0:
        return orders
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports() - tx * len(orders)
    pending_buy = {p.order["mint"] for p in state.pending.values()
                   if p.order["side"] == "buy"}

    # One add into a tier-A winner that is still being bought.
    for mint in sorted(state.positions):
        if room <= 0:
            break
        if mint in pending_buy or mint not in touched:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        if coin.tier != "A" or coin.creator_sold:
            continue
        if slot - coin.last_buy_slot < ADD_COOLDOWN_SLOTS:
            continue
        holding = state.positions[mint]
        if holding.cost_lamports >= MAX_POSITION_SOL * SOL:
            continue
        ratio = holding.token_amount * price_of(curve) / holding.cost_lamports \
            if holding.cost_lamports > 0 else 0.0
        if ratio < 1 + ADD_GAIN or recent_net(coin, slot, 250) <= 0:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap * 95 // 100, int(A_MAX_STAKE_SOL * SOL),
                     int(MAX_POSITION_SOL * SOL) - holding.cost_lamports)
        if amount < MIN_STAKE_SOL * SOL or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        coin.last_buy_slot = slot
        free -= amount + tx
        room -= 1

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0 or room <= 0:
        return orders
    elapsed = slot - start_slot
    pace_needed = (elapsed > PACE_SLOTS
                   and closed_round_trips + len(state.positions)
                   < min(PACE_TARGET, elapsed // 3500))
    scored = []
    for mint in dict.fromkeys(touched):
        if mint in state.positions or mint in pending_buy:
            continue
        got = classify(state, mint, slot, pace_needed)
        if got is not None:
            scored.append((got[1], mint, got[0], got[2]))
    scored.sort(reverse=True)
    for _, mint, tier, max_stake in scored:
        if slots_free <= 0 or room <= 0:
            break
        if tier != "A" and slots_free <= 1:
            continue    # keep the last slot free for a tier-A coin
        cap = state.max_buy_lamports(mint)
        amount = min(cap * 95 // 100, int(max_stake * SOL))
        if amount < MIN_STAKE_SOL * SOL or free < amount + tx:
            continue
        coin = coins[mint]
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        coin.entry_slot = slot
        coin.last_buy_slot = slot
        coin.ever_bought = True
        coin.entries += 1
        coin.tier = tier
        coin.peak_ratio = 0.0
        coin.partial_done = False
        free -= amount + tx
        slots_free -= 1
        room -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
