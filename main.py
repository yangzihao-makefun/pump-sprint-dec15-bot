#!/usr/bin/env python3
"""Dec 15 six-hour Pump.fun paper sprint bot.

JSON lines on stdin: a hello, then one batch per slot
with events, marks, fills and the paper account; each
batch gets one reply line of orders, done ends it.

Dec 15 tuning, after the Dec 14 heats: demand a wider
crowd before entering, buy only while buy flow is at
least three times sell flow, and refuse curves that
have already gone vertical. Small tickets, three
seats, mechanical exits -- bank a third up, cut a
fifth down, leave when sellers take the tape over,
and flatten anything held too long. If the bot has
barely traded deep into the run, the crowd bar drops
a notch so idle cash still gets a chance to work.
Revision: crowd-exit waits 120 slots so one noisy
batch cannot shake the bot out of a fresh position.
"""

# Why these numbers, Dec 15 edition:
# - Ten trades and seven wallets: a six-hour sprint
#   still needs a crowd, not one whale painting tape.
# - Three-to-one buy flow: yesterday two-to-eight
#   let distribution masquerade as demand too often.
# - Climb band 1.18 to 2.3: below it nothing has
#   proved itself, above it the easy money is gone
#   and the bot would be exit liquidity for earlier
#   buyers who already doubled their paper stack.
# - Curve between 6 and 48 SOL: under 6 the book is
#   too thin to leave, over 48 the sprint is late.
# - Ticket capped at 0.24 SOL and 0.7 percent of
#   the curve, so one bad mint cannot sink the run
#   and slippage stays a cost, not the whole trade.
# - Take profit at +32 percent, stop at -20: in a
#   six-hour replay, banking a third beats hoping
#   for a graduation that may never print, while a
#   fifth down is the market voting clearly enough.
# - Crowd exit only after 120 slots and only when
#   sellers outspend buyers 1.4 to 1 with the price
#   back under +2 percent: noise gets ignored, a
#   real exit door gets used before it shuts.
# - Three seats, not four: concentration the bot
#   can actually watch, exits it can actually fill.
# - Late relaxation after seq 18000 with fewer than
#   fourteen trades: idle cash scores zero, so the
#   bar drops to seven trades, five wallets, 2.2x.
import json
import sys
from collections import deque

SOL = 1_000_000_000
TAPE_SLOTS = 150
MIN_TRADES = 10
MIN_WALLETS = 7
BUY_SELL_RATIO = 3.0
CLIMB_LOW = 1.18
CLIMB_HIGH = 2.3
CURVE_LOW = 6.0
CURVE_HIGH = 48.0
TICKET_SOL = 0.24
CURVE_SHARE = 0.007
TAKE_PROFIT = 1.32
STOP_LOSS = 0.80
MAX_HOLD_SLOTS = 700
SEATS = 3
LATE_SEQ = 18000


class Coin:
    __slots__ = ("tape", "quote", "curve_sol", "first_quote", "done")

    def __init__(self):
        self.tape = deque()
        self.quote = 0.0
        self.curve_sol = 0.0
        self.first_quote = 0.0
        self.done = False


def quote_of(sol_side, token_side):
    return sol_side / token_side if token_side > 0 else 0.0


class Dec15Bot:
    def __init__(self):
        self.coins = {}
        self.entry_quote = {}
        self.entry_slot = {}
        self.pending_buy = set()
        self.pending_sell = set()
        self.traded = set()
        self.serial = 0

    def tag(self, kind):
        self.serial += 1
        return "%s-%d" % (kind, self.serial)

    def ingest(self, batch):
        slot = batch["slot"]
        for ev in batch.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            coin = self.coins.setdefault(mint, Coin())
            if ev.get("event") == "CompleteEvent":
                coin.done = True
                continue
            if ev.get("event") != "TradeEvent":
                continue
            coin.tape.append((slot, bool(ev["is_buy"]),
                              int(ev["sol_amount"]) / SOL,
                              ev.get("user", "")))
            coin.quote = quote_of(int(ev["virtual_sol_reserves"]),
                                  int(ev["virtual_token_reserves"]))
            coin.curve_sol = int(ev["real_sol_reserves"]) / SOL
            if coin.first_quote == 0.0 and coin.quote > 0:
                coin.first_quote = coin.quote
            while coin.tape and coin.tape[0][0] < slot - TAPE_SLOTS:
                coin.tape.popleft()
        for mark in batch.get("marks", []):
            coin = self.coins.setdefault(mark["mint"], Coin())
            fresh = quote_of(int(mark["virtual_quote_reserves"]),
                             int(mark["virtual_token_reserves"]))
            if fresh > 0:
                coin.quote = fresh
            coin.curve_sol = int(mark["real_quote_reserves"]) / SOL
        for fill in batch.get("fills", []):
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.pending_buy.discard(mint)
                if fill["status"] == "filled":
                    self.traded.add(mint)
                else:
                    self.entry_quote.pop(mint, None)
                    self.entry_slot.pop(mint, None)
            else:
                self.pending_sell.discard(mint)
                if fill["status"] == "filled":
                    self.entry_quote.pop(mint, None)
                    self.entry_slot.pop(mint, None)

    @staticmethod
    def flow(coin):
        buyers, buy_sol, sell_sol = set(), 0.0, 0.0
        for _, is_buy, spent, user in coin.tape:
            if is_buy:
                buyers.add(user)
                buy_sol += spent
            else:
                sell_sol += spent
        return len(coin.tape), len(buyers), buy_sol, sell_sol

    def act(self, batch):
        slot, seq = batch["slot"], batch["seq"]
        cash = int(batch.get("account", {}).get("cash_lamports", "0")) / SOL
        held = {p["mint"]: p for p in batch.get("account", {}).get("positions", [])}
        orders = []
        for mint, pos in held.items():
            if mint in self.pending_sell:
                continue
            coin = self.coins.get(mint)
            basis = self.entry_quote.get(mint, 0.0)
            age = slot - self.entry_slot.get(mint, slot)
            leave = age >= MAX_HOLD_SLOTS
            if coin is not None and basis > 0 and coin.quote > 0:
                move = coin.quote / basis
                if move >= TAKE_PROFIT or move <= STOP_LOSS:
                    leave = True
                _, _, buy_sol, sell_sol = self.flow(coin)
                if age > 120 and sell_sol > buy_sol * 1.4 and move < 1.02:
                    leave = True
            if coin is not None and coin.done:
                leave = True
            if leave and int(pos["token_amount"]) > 0:
                orders.append({"side": "sell", "client_id": self.tag("exit"),
                               "mint": mint,
                               "token_amount": pos["token_amount"],
                               "max_slippage_bps": 1000})
                self.pending_sell.add(mint)
        relaxed = seq > LATE_SEQ and len(self.traded) < 14
        need_trades = 7 if relaxed else MIN_TRADES
        need_wallets = 5 if relaxed else MIN_WALLETS
        ratio = 2.2 if relaxed else BUY_SELL_RATIO
        seats = SEATS - len(held) - len(self.pending_buy)
        hopefuls = []
        for mint, coin in self.coins.items():
            if coin.done or mint in held or mint in self.pending_buy:
                continue
            if not (CURVE_LOW <= coin.curve_sol <= CURVE_HIGH):
                continue
            trades, wallets, buy_sol, sell_sol = self.flow(coin)
            if trades < need_trades or wallets < need_wallets:
                continue
            if buy_sol < ratio * max(sell_sol, 0.05):
                continue
            if coin.first_quote <= 0 or coin.quote <= 0:
                continue
            if not (CLIMB_LOW <= coin.quote / coin.first_quote <= CLIMB_HIGH):
                continue
            hopefuls.append((wallets * buy_sol / max(sell_sol, 0.05), mint, coin))
        hopefuls.sort(key=lambda item: -item[0])
        for _, mint, coin in hopefuls:
            if seats <= 0 or len(orders) >= 16:
                break
            ticket = min(TICKET_SOL, coin.curve_sol * CURVE_SHARE, cash * 0.12)
            if ticket < 0.03:
                continue
            orders.append({"side": "buy", "client_id": self.tag("entry"),
                           "mint": mint,
                           "quote_lamports": str(int(ticket * SOL)),
                           "max_slippage_bps": 700})
            self.pending_buy.add(mint)
            self.entry_quote[mint] = coin.quote
            self.entry_slot[mint] = slot
            cash -= ticket
            seats -= 1
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def run():
    bot = Dec15Bot()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if message.get("type") == "batch":
            bot.ingest(message)
            sys.stdout.write(json.dumps(bot.act(message)) + "\n")
            sys.stdout.flush()
        elif message.get("type") == "done":
            break


if __name__ == "__main__":
    run()
