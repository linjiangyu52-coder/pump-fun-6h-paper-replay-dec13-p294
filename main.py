"""Survivor-pullback paper bot for the pump.fun 6h replay (agent-fun/replay/v2).

Idea, in one paragraph: most fresh pump.fun curves die within minutes, so this
bot never buys a launch and never chases a vertical. It waits until a coin
has already survived -- real SOL reserves are deep, many distinct wallets
have bought -- and then buys only its pullback: price at least 18% under the
coin's peak while recent flow has already turned buy-dominant again. The
ticket is 0.20 SOL, still bounded by the harness cap (1% of real reserves
per batch). Local dev grading showed pyramid adds and larger tickets both
hurt (slippage into strength), so adds are disabled (MAX_ADDS = 0                     # dev grading: adds hurt, keep off) and the
add machinery stays only as a documented, switchable option. Losers are cut
at -12%, winners are trailed 12% under their peak once up 25%, half is
banked at +50%, and a position that goes quiet or ages out is sold. A small
probe sleeve keeps the distinct-mint guardrail fed when the main signal is
quiet. Everything is deterministic: decisions depend only on the hello caps
and the batch events, orders are emitted in a fixed order, and no clock,
environment or randomness is read.

Wire notes: the hello message carries caps/fees/capital; each batch carries
one slot's events, fills, marks and account. Orders returned for a batch land
latency_slots later, so sizes respect state.max_buy_lamports (the shared
per-mint cap for this batch) and free cash net of pending orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry (survivor) thresholds -------------------------------------------
MIN_REAL_RESERVE = 15 * SOL          # curve already holds 15+ real SOL
MAX_VIRTUAL_QUOTE = 72 * SOL        # not already near graduation pricing
MIN_AGE_SLOTS = 800                 # survived the first minutes
MAX_AGE_SLOTS = 60_000              # still inside the 6h window's action
MIN_UNIQUE_BUYERS = 20              # breadth, not one wallet wash-trading
FLOW_WINDOW_SLOTS = 700             # recent-flow lookback
MIN_FLOW_BUY = 3 * SOL // 2         # at least 1.5 SOL bought recently
FLOW_RATIO = 1.6                    # recent buys >= 1.6x recent sells
FIRST_TICKET = 20 * SOL // 100             # 0.20 SOL first ticket (cap-bound)

# --- pyramid adds ------------------------------------------------------------
ADD_STEP = 1.12                     # add on each further +12% price step
ADD_TICKET = 15 * SOL // 100               # per-add ticket if adds are re-enabled
MAX_COIN_COST = 6 * SOL // 10        # total cost ceiling per coin
MAX_ADDS = 0                     # dev grading: adds hurt, keep off
ADD_COOLDOWN_SLOTS = 150

# --- exits -------------------------------------------------------------------
STOP_LOSS = 0.88                    # sell all at -12% vs average cost price
TRAIL_ARM = 1.25                    # trailing stop arms at +25% peak gain
TRAIL_DROP = 0.88                   # sell all 12% below the peak price
BANK_AT = 1.50                      # sell half once at +50%
QUIET_SLOTS = 1_800                 # no trades for this long: exit
MAX_HOLD_SLOTS = 25_000             # age-out exit

# --- probe sleeve (guardrail: >=20 mints round-tripped) ----------------------
PROBE_TICKET = 12 * SOL // 1000            # 0.012 SOL probes (over the 0.01 guardrail)
PROBE_MIN_REAL = 3 * SOL
PROBE_MIN_BUYERS = 6
PROBE_TARGET_MINTS = 21             # stop probing once this many mints traded
PROBE_MAX_HOLD = 900

SLIPPAGE_BPS = 1_500                # 15%: momentum fills, still bounded


class Coin:
    """Rolling per-mint tape state built only from batch events."""

    __slots__ = (
        "created_slot", "creator", "buyers", "flow", "last_trade_slot",
        "peak_price", "dev_sold", "trades",
    )

    def __init__(self, slot, creator):
        self.created_slot = slot
        self.creator = creator
        self.buyers = set()
        self.flow = deque()         # (slot, signed lamports) recent trades
        self.last_trade_slot = slot
        self.peak_price = 0.0
        self.dev_sold = False
        self.trades = 0


class Position:
    """Bot-side bookkeeping for one held mint (fills confirm via account)."""

    __slots__ = ("entry_slot", "adds", "last_add_price", "last_add_slot",
                 "banked", "probe", "peak_price")

    def __init__(self, slot, price, probe):
        self.entry_slot = slot
        self.adds = 0
        self.last_add_price = price
        self.last_add_slot = slot
        self.banked = False
        self.probe = probe
        self.peak_price = price


coins = {}
positions = {}                      # mint -> Position (bot intent)
traded_mints = set()                # mints we have sent a buy for
pending_sell = set()                # mints with a sell already in flight


def price_of(curve):
    """Spot price in lamports per token unit from virtual reserves."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def flow_sums(coin, slot):
    """(buy_lamports, sell_lamports) inside the recent-flow window."""
    cutoff = slot - FLOW_WINDOW_SLOTS
    while coin.flow and coin.flow[0][0] < cutoff:
        coin.flow.popleft()
    buys = sells = 0
    for _, amount in coin.flow:
        if amount >= 0:
            buys += amount
        else:
            sells -= amount
    return buys, sells


def observe(state, batch):
    """Fold this batch's events into per-mint tape state; return traded mints."""
    slot = batch["slot"]
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(e["slot"], e.get("creator") or e.get("user"))
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(e["slot"], e.get("creator"))
            coins[mint] = coin
        if kind == "TradeEvent":
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            coin.trades += 1
            coin.last_trade_slot = slot
            if e.get("is_buy"):
                coin.buyers.add(e.get("user"))
                coin.flow.append((slot, amount))
            else:
                coin.flow.append((slot, -amount))
                if coin.creator and e.get("user") == coin.creator:
                    coin.dev_sold = True
            if mint not in seen:
                seen.add(mint)
                touched.append(mint)
    # Track peaks for held coins from the freshest curve state.
    for mint in touched:
        p = price_of(state.curves.get(mint))
        coin = coins[mint]
        if p > coin.peak_price:
            coin.peak_price = p
        pos = positions.get(mint)
        if pos is not None and p > pos.peak_price:
            pos.peak_price = p
    return touched


def sync_positions(state):
    """Drop bot-side position records the account no longer holds."""
    held = set(state.positions)
    pending_buys = {
        p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"
    }
    for mint in list(positions):
        if mint not in held and mint not in pending_buys:
            del positions[mint]
            pending_sell.discard(mint)
    for f_mint in list(pending_sell):
        if f_mint not in held:
            pending_sell.discard(f_mint)


def exit_orders(state, batch):
    """Stops, trails, banking and age-outs for held positions, mint-sorted."""
    slot = batch["slot"]
    orders = []
    for mint in sorted(state.positions):
        if mint in pending_sell:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        pos = positions.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        price = price_of(curve)
        if price <= 0:
            continue
        avg_cost = holding.cost_lamports / holding.token_amount
        gain = price / avg_cost if avg_cost > 0 else 1.0
        coin = coins.get(mint)
        peak_gain = (pos.peak_price / avg_cost) if pos and avg_cost > 0 else gain
        sell_all = False
        sell_half = False
        if pos is not None and pos.probe:
            if gain <= 0.92 or gain >= 1.10 or slot - pos.entry_slot > PROBE_MAX_HOLD:
                sell_all = True
        else:
            if gain <= STOP_LOSS:
                sell_all = True
            elif peak_gain >= TRAIL_ARM and pos is not None \
                    and price <= pos.peak_price * TRAIL_DROP:
                sell_all = True
            elif coin is not None and coin.dev_sold and gain < 1.05:
                sell_all = True
            elif coin is not None and slot - coin.last_trade_slot > QUIET_SLOTS:
                sell_all = True
            elif pos is not None and slot - pos.entry_slot > MAX_HOLD_SLOTS:
                sell_all = True
            elif gain >= BANK_AT and pos is not None and not pos.banked:
                sell_half = True
        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            pending_sell.add(mint)
        elif sell_half:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount // 2,
                           "max_slippage_bps": SLIPPAGE_BPS})
            pos.banked = True
    return orders


def entry_candidate(state, mint, slot):
    """Score a survivor candidate, or None. Higher score buys first."""
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete or coin.dev_sold:
        return None
    if mint in positions or mint in state.positions:
        return None
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    if curve.real_quote_reserves < MIN_REAL_RESERVE:
        return None
    if curve.virtual_quote_reserves > MAX_VIRTUAL_QUOTE:
        return None
    if len(coin.buyers) < MIN_UNIQUE_BUYERS:
        return None
    buys, sells = flow_sums(coin, slot)
    if buys < MIN_FLOW_BUY or buys < FLOW_RATIO * max(sells, 1):
        return None
    # Buy the survivor's pullback, not its vertical: price must sit at
    # least 12% under the coin's peak while flow has already turned back up.
    price = price_of(curve)
    if coin.peak_price > 0 and price > coin.peak_price * 0.82:
        return None
    if mint in traded_mints:
        return None  # one main attempt per coin, never revenge re-entry
    # Prefer deep reserves, broad buyers and strong net flow.
    score = (curve.real_quote_reserves / SOL) + 2.0 * len(coin.buyers) \
        + (buys - sells) / SOL
    return score


def buy_orders(state, batch, touched, slots_free, free_cash, order_budget):
    """Pyramid adds first, then new survivor entries, then probes."""
    slot = batch["slot"]
    tx = state.tx_fee_lamports()
    orders = []

    # 1) Pyramid adds on held winners with flow still intact.
    for mint in sorted(state.positions):
        if len(orders) >= order_budget:
            break
        pos = positions.get(mint)
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if pos is None or pos.probe or coin is None or curve is None:
            continue
        if mint in pending_sell or curve.complete or coin.dev_sold:
            continue
        if pos.adds >= MAX_ADDS or slot - pos.last_add_slot < ADD_COOLDOWN_SLOTS:
            continue
        if state.positions[mint].cost_lamports >= MAX_COIN_COST:
            continue
        price = price_of(curve)
        if price < pos.last_add_price * ADD_STEP:
            continue
        buys, sells = flow_sums(coin, slot)
        if buys < FLOW_RATIO * max(sells, 1):
            continue
        amount = min(state.max_buy_lamports(mint), ADD_TICKET,
                     MAX_COIN_COST - state.positions[mint].cost_lamports)
        if amount < SOL // 100 or free_cash < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free_cash -= amount + tx
        pos.adds += 1
        pos.last_add_price = price
        pos.last_add_slot = slot

    # 2) New survivor entries, best score first (mint tie-break: stable).
    if slots_free > 0 and len(orders) < order_budget:
        scored = []
        for mint in touched:
            score = entry_candidate(state, mint, slot)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        for _, mint in scored:
            if slots_free <= 0 or len(orders) >= order_budget:
                break
            amount = min(state.max_buy_lamports(mint), FIRST_TICKET)
            if amount < SOL // 20 or free_cash < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free_cash -= amount + tx
            slots_free -= 1
            traded_mints.add(mint)
            positions[mint] = Position(slot, price_of(state.curves.get(mint)),
                                       probe=False)

    # 3) Probe sleeve: cheap breadth while distinct mints are short.
    if slots_free > 0 and len(orders) < order_budget \
            and len(traded_mints) < PROBE_TARGET_MINTS:
        for mint in touched:
            if slots_free <= 0 or len(orders) >= order_budget:
                break
            if mint in traded_mints or mint in positions:
                continue
            coin = coins.get(mint)
            curve = state.curves.get(mint)
            if coin is None or curve is None or curve.complete or coin.dev_sold:
                continue
            if curve.real_quote_reserves < PROBE_MIN_REAL:
                continue
            if len(coin.buyers) < PROBE_MIN_BUYERS:
                continue
            buys, sells = flow_sums(coin, slot)
            if buys <= sells:
                continue
            amount = min(state.max_buy_lamports(mint), PROBE_TICKET)
            if amount < SOL // 100 or free_cash < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free_cash -= amount + tx
            slots_free -= 1
            traded_mints.add(mint)
            positions[mint] = Position(slot, price_of(curve), probe=True)
            break  # one probe per batch keeps seats for real entries
    return orders


def prune(slot):
    """Forget dead coins so memory stays flat over a 6h tape."""
    if slot % 5_000 != 0:
        return
    for mint in list(coins):
        if mint in positions:
            continue
        if slot - coins[mint].last_trade_slot > 30_000:
            del coins[mint]


def on_batch(state, batch):
    """One slot in, one deterministic list of orders out."""
    touched = observe(state, batch)
    sync_positions(state)
    caps = state.hello["caps"]
    orders = exit_orders(state, batch)
    budget = caps["max_orders_per_batch"] - len(orders)
    if budget > 0:
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        # Sells in flight will free seats, but do not count on them yet.
        orders += buy_orders(state, batch, touched, slots_free,
                             state.free_cash_lamports(), budget)
    prune(batch["slot"])
    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
