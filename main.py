"""Dec 15 Pump.fun paper sprint: follow the crowd, but only a real one.

Thousands of mints launch in six hours and nearly all of them die
quietly. Buying everything donates the account to curve fees, and
selling every green candle early throws away the single runner
that pays for the whole sprint. This bot therefore waits for
proof before it spends anything.

A launch earns a first stake only while it is still young, only
after three different wallets besides the creator have bought in,
and only when the creator's own early buying stayed small. The
stake follows the curve's reserve cap so a thin pool never gets
an oversized order.

After entry the rules are mechanical. A position marked at twice
its cost is banked in full. A position marked a fifth under cost
is cut without debate. In between, strength is pressed: at sixty
percent up, and again at one-sixty, the bot adds a top-up the
size of the opening stake, so a genuine runner ends up carrying
roughly triple weight while a dud never gets a second coin.

Everything is deterministic. There is no clock reading, no random
choice and no network call in the decision path; the same event
batches always produce the same orders. The wire protocol lives
in vendor/makefun_bot.py, the kit SDK, and this file only decides.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Sizing: a first stake is capped at a twentieth of a SOL and never
# worth placing below a fiftieth, where fees would dominate.
STAKE_FLOOR = SOL // 50
STAKE_CEILING = SOL // 20

# Entry evidence: three distinct outside buyers, a creator who put
# in at most two SOL while young, all inside the age window below.
OUTSIDE_BUYERS = 3  # distinct wallets: a crowd, not one whale
CREATOR_CAP = 2 * SOL
FLOW_SLOTS = 480
AGE_SLOTS = 240

# Slippage tolerance in basis points: patient buying, urgent exits.
BUY_BPS = 1500
SELL_BPS = 10000

# Marks are quoted in basis points of blended cost, so 10000 is
# break-even, 20000 is a double and 8000 is a fifth underwater.
PRESS_AT = (16000, 26000)
BANK_AT = 20000
CUT_AT = 8000


class Launch:
    """What the bot remembers about one mint it has seen launch."""

    __slots__ = ("creator", "born", "creator_spent", "buys",
                 "settled", "stake", "presses")

    def __init__(self):
        self.creator = None
        self.born = None
        self.creator_spent = 0
        self.buys = []          # (slot, wallet) for outside buyers
        self.settled = False    # entered already, or ruled out
        self.stake = 0          # opening stake, reused for top-ups
        self.presses = 0        # how many top-ups have been placed


class FlowBot:
    def __init__(self):
        self.launches = {}

    # -- remembering -------------------------------------------------

    def remember(self, mint):
        row = self.launches.get(mint)
        if row is None:
            row = self.launches[mint] = Launch()
        return row

    def absorb(self, event):
        """Fold one stream event into the launch ledger."""
        mint = event.get("mint")
        if not mint:
            return
        row = self.remember(mint)
        slot = event.get("slot", 0)
        kind = event.get("event")
        if kind == "CreateEvent":
            row.creator = event.get("creator") or event.get("user")
            row.born = slot
            return
        if kind != "TradeEvent":
            return
        if row.creator is None:
            row.creator = event.get("creator")
        actor = event.get("user")
        if event.get("is_buy") and actor:
            young = row.born is None or slot - row.born <= AGE_SLOTS
            if row.creator and actor == row.creator:
                if young:
                    row.creator_spent += int(
                        event.get("quote_amount")
                        or event.get("sol_amount") or 0)
            else:
                row.buys.append((slot, actor))
        horizon = slot - FLOW_SLOTS
        row.buys = [buy for buy in row.buys if buy[0] >= horizon]

    def outside_buyers(self, row, slot):
        horizon = slot - FLOW_SLOTS
        return len({who for at, who in row.buys if at >= horizon})

    # -- pricing -----------------------------------------------------

    @staticmethod
    def curve_live(state, mint):
        curve = state.curves.get(mint)
        return curve is not None and not curve.complete

    @staticmethod
    def mark_bps(state, mint):
        """Position value against blended cost, in basis points."""
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            return None
        if holding.cost_lamports <= 0:
            return None
        value = (holding.token_amount * curve.virtual_quote_reserves
                 // curve.virtual_token_reserves)
        return value * 10000 // holding.cost_lamports

    # -- deciding ----------------------------------------------------

    def decide(self, state, batch):
        for event in batch["events"]:
            self.absorb(event)

        caps = state.hello["caps"]
        budget = caps["max_orders_per_batch"]
        fee = state.tx_fee_lamports()
        cash = state.free_cash_lamports()
        pending = {p.order["mint"]: p.order["side"]
                   for p in state.pending.values()}
        orders = []

        self._exits(state, budget, pending, orders)
        cash = self._presses(state, budget, pending, orders, cash, fee)
        self._entries(state, batch, caps, budget, pending, orders,
                      cash, fee)
        return orders

    def _exits(self, state, budget, pending, orders):
        """Bank doubles and cut losers before anything else."""
        for mint in sorted(state.positions):
            if len(orders) >= budget:
                return
            if pending.get(mint) == "sell":
                continue
            if not self.curve_live(state, mint):
                continue
            mark = self.mark_bps(state, mint)
            if mark is None:
                continue
            if BANK_AT <= mark or mark <= CUT_AT:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": state.positions[mint].token_amount,
                    "max_slippage_bps": SELL_BPS,
                })

    def _presses(self, state, budget, pending, orders, cash, fee):
        """Top up runners twice, each time by the opening stake."""
        for mint in sorted(state.positions):
            if len(orders) >= budget:
                break
            row = self.remember(mint)
            if mint in pending or row.presses >= len(PRESS_AT):
                continue
            if row.stake <= 0 or not self.curve_live(state, mint):
                continue
            mark = self.mark_bps(state, mint)
            if mark is None or mark < PRESS_AT[row.presses]:
                continue
            amount = min(row.stake, state.max_buy_lamports(mint))
            if amount < STAKE_FLOOR or cash < amount + fee:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_BPS,
            })
            row.presses += 1
            cash -= amount + fee
        return cash

    def _entries(self, state, batch, caps, budget, pending, orders,
                 cash, fee):
        """Open fresh positions only where flow is already proven."""
        room = caps["max_open_positions"] - state.committed_position_count()
        committed = set(state.positions) | {
            mint for mint, side in pending.items() if side == "buy"}

        # Mints touched by this batch, in first-seen order.
        touched = []
        for event in batch["events"]:
            mint = event.get("mint")
            if mint and mint not in touched:
                touched.append(mint)

        for mint in touched:
            if len(orders) >= budget or room <= 0:
                return
            row = self.launches.get(mint)
            if row is None or row.settled or mint in committed:
                continue
            if row.born is None:
                continue
            age = state.slot - row.born
            if age < 0 or age > AGE_SLOTS or row.creator_spent > CREATOR_CAP:
                row.settled = True
                continue
            if self.outside_buyers(row, state.slot) < OUTSIDE_BUYERS:
                continue
            if not self.curve_live(state, mint):
                row.settled = True
                continue
            cap = state.max_buy_lamports(mint)
            if cap < STAKE_FLOOR:
                continue
            stake = min(STAKE_CEILING, cap)
            if cash < stake + fee:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": BUY_BPS,
            })
            row.settled = True
            row.stake = stake
            cash -= stake + fee
            room -= 1


if __name__ == "__main__":
    makefun_bot.run(FlowBot().decide)
