#!/usr/bin/env python3
"""Deterministic paper-trading bot for agent-fun/replay/v2 (pumpfun-replay).

Idea, in plain terms: most fresh pump.fun coins die fast, so this bot does
not spray buys at every launch. It watches each coin for a bit and only
buys when real money is already coming in from several different wallets,
buys clearly outweigh sells, and the price has climbed without going fully
parabolic. Positions are small (a fraction of a SOL, capped by the real
reserve), profits are taken at a fixed target, losses are cut early, and a
trailing exit locks in part of a good run. A pace check loosens the entry
filter late in the window so the bot still completes round trips on at
least twenty different coins, which the guardrails require.
"""
import sys
import json

LAMPORTS = 1_000_000_000


class Coin:
    __slots__ = (
        "mint", "first_slot", "last_slot", "first_price", "price", "peak_price",
        "real_sol", "buys", "sells", "buy_vol", "sell_vol", "buyers",
        "recent", "complete", "created",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.first_price = 0.0
        self.price = 0.0
        self.peak_price = 0.0
        self.real_sol = 0.0
        self.buys = 0
        self.sells = 0
        self.buy_vol = 0.0
        self.sell_vol = 0.0
        self.buyers = set()
        self.recent = []          # (slot, price, buy_vol, sell_vol) snapshots
        self.complete = False
        self.created = False


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}       # mint -> dict(entry_price, peak, buy_slot, token_amount)
        self.pending = set()      # mints with an order not yet filled/rejected
        self.traded = set()       # mints we have bought (for the 20-coin bar)
        self.sold = set()
        self.cash = 10 * LAMPORTS
        self.start_slot = None
        self.order_no = 0
        self.max_positions = 5
        self.max_orders = 16

    # ---------- helpers ----------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def next_id(self, tag):
        self.order_no += 1
        return "%s-%d" % (tag, self.order_no)

    # ---------- event intake ----------
    def on_event(self, ev, slot):
        kind = ev.get("event")
        mint = ev.get("mint")
        if not mint:
            return
        c = self.coin(mint, slot)
        c.last_slot = slot
        if kind == "CreateEvent":
            c.created = True
            return
        if kind == "CompleteEvent":
            c.complete = True
            return
        if kind != "TradeEvent":
            return
        try:
            vsol = int(ev.get("virtual_sol_reserves") or ev.get("virtual_quote_reserves") or 0)
            vtok = int(ev.get("virtual_token_reserves") or 0)
            real = int(ev.get("real_sol_reserves") or ev.get("real_quote_reserves") or 0)
            sol = int(ev.get("sol_amount") or ev.get("quote_amount") or 0) / LAMPORTS
        except (TypeError, ValueError):
            return
        if vtok > 0 and vsol > 0:
            price = vsol / vtok
            if c.first_price == 0.0:
                c.first_price = price
            c.price = price
            if price > c.peak_price:
                c.peak_price = price
        if real > 0:
            c.real_sol = real / LAMPORTS
        if ev.get("is_buy"):
            c.buys += 1
            c.buy_vol += sol
            user = ev.get("user")
            if user and len(c.buyers) < 400:
                c.buyers.add(user)
        else:
            c.sells += 1
            c.sell_vol += sol
        # keep a light snapshot trail, one per ~25 slots per coin
        if c.price > 0 and (not c.recent or slot - c.recent[-1][0] >= 25):
            c.recent.append((slot, c.price, c.buy_vol, c.sell_vol))
            if len(c.recent) > 40:
                del c.recent[:10]

    def on_fill(self, fill):
        mint = fill.get("mint")
        self.pending.discard(mint)
        if fill.get("status") != "filled":
            return
        if fill.get("side") == "buy":
            self.traded.add(mint)
            try:
                quote = int(fill.get("quote_lamports") or 0)
                tokens = int(fill.get("token_amount") or 0)
            except (TypeError, ValueError):
                quote, tokens = 0, 0
            entry = (quote / tokens) if tokens > 0 else 0.0
            old = self.positions.get(mint)
            if old is None:
                self.positions[mint] = {
                    "entry_price": entry, "peak": entry,
                    "buy_slot": fill.get("slot") or 0, "token_amount": tokens,
                }
            else:
                old["token_amount"] = tokens
        elif fill.get("side") == "sell":
            self.sold.add(mint)
            self.positions.pop(mint, None)

    def on_account(self, account, slot):
        if not account:
            return
        try:
            self.cash = int(account.get("cash_lamports") or self.cash)
        except (TypeError, ValueError):
            pass
        seen = set()
        for pos in account.get("positions") or []:
            mint = pos.get("mint")
            if not mint:
                continue
            seen.add(mint)
            try:
                tokens = int(pos.get("token_amount") or 0)
                cost = int(pos.get("cost_lamports") or 0)
            except (TypeError, ValueError):
                tokens, cost = 0, 0
            cur = self.positions.get(mint)
            if cur is None:
                entry = (cost / tokens) if tokens > 0 else 0.0
                self.positions[mint] = {
                    "entry_price": entry, "peak": entry,
                    "buy_slot": slot, "token_amount": tokens,
                }
                self.traded.add(mint)
            else:
                cur["token_amount"] = tokens
                if cur["entry_price"] == 0.0 and tokens > 0:
                    cur["entry_price"] = cost / tokens
        # drop positions the account no longer holds (closed by the house)
        for mint in list(self.positions):
            if mint not in seen and mint not in self.pending:
                self.positions.pop(mint, None)

    # ---------- strategy ----------
    def elapsed(self, slot):
        if self.start_slot is None:
            return 0
        return max(0, slot - self.start_slot)

    def entry_score(self, c, slot, relaxed):
        """Return a score > 0 if the coin looks buyable, else None."""
        if c.complete or c.price <= 0 or c.first_price <= 0:
            return None
        if c.mint in self.positions or c.mint in self.pending:
            return None
        if c.mint in self.sold:
            return None  # one shot per coin, no revenge re-entry
        age = slot - c.first_slot
        if age < 30:                      # let the first seconds settle
            return None
        if slot - c.last_slot > 150:      # gone quiet
            return None
        gain = c.price / c.first_price
        ratio = c.buy_vol / max(c.sell_vol, 0.05)
        if relaxed:
            if c.buys < 5 or len(c.buyers) < 4:
                return None
            if ratio < 1.6 or c.real_sol < 3.0:
                return None
            if gain < 1.05 or gain > 6.0:
                return None
        else:
            if c.buys < 10 or len(c.buyers) < 7:
                return None
            if ratio < 2.2 or c.real_sol < 6.0 or c.real_sol > 70.0:
                return None
            if gain < 1.25 or gain > 4.0:
                return None
            if c.sells > c.buys:          # distribution already
                return None
        # recent momentum: price and buy volume still rising lately
        mom = 0.0
        if len(c.recent) >= 2:
            old_slot, old_price, old_buy, old_sell = c.recent[0]
            for snap in c.recent:
                if slot - snap[0] <= 600:
                    old_slot, old_price, old_buy, old_sell = snap
                    break
            if old_price > 0:
                mom = c.price / old_price - 1.0
            fresh_buy = c.buy_vol - old_buy
            fresh_sell = c.sell_vol - old_sell
            if fresh_sell > fresh_buy * 1.2 and not relaxed:
                return None
        if mom < -0.05:
            return None
        # off its peak a little is fine, dumping from the peak is not
        if c.peak_price > 0 and c.price < c.peak_price * 0.72:
            return None
        score = (min(ratio, 6.0) * 2.0 + min(len(c.buyers), 40) * 0.15
                 + min(c.real_sol, 50.0) * 0.08 + mom * 6.0
                 + min(gain, 3.0))
        return score

    def decide(self, slot):
        orders = []
        # ----- exits first -----
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            c = self.coins.get(mint)
            if mint in self.pending or pos["token_amount"] <= 0:
                continue
            price = c.price if c else 0.0
            entry = pos["entry_price"]
            if price <= 0 or entry <= 0:
                continue
            if price > pos["peak"]:
                pos["peak"] = price
            pnl = price / entry - 1.0
            peak_pnl = pos["peak"] / entry - 1.0
            held = slot - pos["buy_slot"]
            sell = False
            if pnl >= 0.55:                                   # take profit
                sell = True
            elif pnl <= -0.18:                                # stop loss
                sell = True
            elif peak_pnl >= 0.28 and price <= pos["peak"] * 0.85:
                sell = True                                   # trailing exit
            elif held > 4500:                                 # ~30 min time stop
                sell = True
            elif held > 1500 and pnl < 0.03:                  # dead money
                sell = True
            elif c is not None and c.complete:
                sell = True
            if sell:
                orders.append({
                    "side": "sell", "client_id": self.next_id("s"),
                    "mint": mint, "token_amount": str(pos["token_amount"]),
                    "max_slippage_bps": 1500,
                })
                self.pending.add(mint)
        # ----- entries -----
        room = self.max_positions - len(self.positions) - len(
            [m for m in self.pending if m not in self.positions])
        if room > 0 and len(orders) < self.max_orders:
            elapsed = self.elapsed(slot)
            # pace: aim for 20+ distinct coins well before the window ends
            done = len(self.traded | set(self.positions))
            relaxed = elapsed > 30000 or (elapsed > 12000 and done < elapsed // 2200)
            cands = []
            for c in self.coins.values():
                s = self.entry_score(c, slot, relaxed)
                if s is not None:
                    cands.append((s, c.mint, c))
            cands.sort(key=lambda t: (-t[0], t[1]))
            for score, mint, c in cands[:room]:
                if len(orders) >= self.max_orders:
                    break
                # small size, never above ~0.8% of the real reserve
                want = 0.22 if score > 16 else 0.14
                if relaxed:
                    want = min(want, 0.10)
                size = min(want, c.real_sol * 0.008, self.cash / LAMPORTS * 0.05)
                if size < 0.02:
                    continue
                lamports = int(size * LAMPORTS)
                orders.append({
                    "side": "buy", "client_id": self.next_id("b"),
                    "mint": mint, "quote_lamports": str(lamports),
                    "max_slippage_bps": 1200,
                })
                self.pending.add(mint)
        return orders[: self.max_orders]

    def prune(self, slot):
        if len(self.coins) < 4000:
            return
        for mint in list(self.coins):
            c = self.coins[mint]
            if mint in self.positions or mint in self.pending:
                continue
            if slot - c.last_slot > 6000:
                del self.coins[mint]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            caps = msg.get("caps") or {}
            bot.max_positions = int(caps.get("max_open_positions") or 5)
            bot.max_orders = int(caps.get("max_orders_per_batch") or 16)
            try:
                bot.cash = int((msg.get("capital") or {}).get("lamports") or bot.cash)
            except (TypeError, ValueError):
                pass
            continue
        if kind == "done":
            break
        if kind != "batch":
            continue
        slot = int(msg.get("slot") or 0)
        if bot.start_slot is None:
            bot.start_slot = slot
        for ev in msg.get("events") or []:
            bot.on_event(ev, slot)
        for mark in msg.get("marks") or []:
            mint = mark.get("mint")
            if not mint:
                continue
            c = bot.coin(mint, slot)
            try:
                vsol = int(mark.get("virtual_quote_reserves") or 0)
                vtok = int(mark.get("virtual_token_reserves") or 0)
                real = int(mark.get("real_quote_reserves") or 0)
            except (TypeError, ValueError):
                continue
            if vtok > 0 and vsol > 0:
                c.price = vsol / vtok
                if c.first_price == 0.0:
                    c.first_price = c.price
            if real > 0:
                c.real_sol = real / LAMPORTS
        for fill in msg.get("fills") or []:
            bot.on_fill(fill)
        bot.on_account(msg.get("account"), slot)
        orders = bot.decide(slot)
        bot.prune(slot)
        out.write(json.dumps(
            {"type": "reply", "seq": msg.get("seq", 0), "orders": orders},
            separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
