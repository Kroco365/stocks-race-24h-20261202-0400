"""Drift Rider Stocks — a bars-replay/v1 bot for tokenized US stocks.

Strategy, written from the competition spec in my own words:

Two engines run side by side, one per symbol:

1. Trend core. Closes are sampled every SAMPLE_MIN minutes and two
   exponential averages (fast/slow) are kept on that sampled series. When
   the fast average crosses above the slow one the bot buys a core position
   (CORE_PCT of equity, capped by the 50% weight rule and by cash). It
   exits on the cross back down, or on a take-profit / stop-loss measured
   against the position's own cost basis. The sampled averages keep the
   bot out of one-minute noise: a one-minute move is only a few bps while
   a full round trip costs about 42 bps, so the signal has to live on a
   slower clock than the bars.

2. Dip legs. While a symbol is in an uptrend (fast average above slow),
   a close that dips DIP_BPS below the 1-minute EMA(60) buys a small leg
   (LEG_USD). The leg exits on a small take-profit, a small stop-loss,
   or when the close recovers back to the 1-minute EMA(60). Legs are the
   trade-count engine: the guardrail needs at least 20 filled orders.

Everything is integer math on raw units; no clock, no environment, no
randomness, so two runs on the same data produce the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

PARAMS = {
    # sampled-trend core
    "sample_min": 15,
    "ema_fast": 12,
    "ema_slow": 26,
    "core_pct": 50,          # % of equity per core entry (the 50% weight cap)
    "core_tp_bps": 250,      # take-profit vs cost basis
    "core_sl_bps": 150,      # stop-loss vs cost basis
    # dip legs
    "dip_bps": 50,           # close this far below 1m EMA(60) buys a leg
    "dip_ema_len": 60,
    "leg_usd": 200,          # notional per leg, USDC
    "leg_max": 3,            # legs open per symbol
    "leg_tp_bps": 100,
    "leg_sl_bps": 100,
    "leg_symbols": ("NVDAX", "TSLAX"),
    # which symbols the core trades
    "core_symbols": ("NVDAX", "TSLAX"),
    "max_slippage_bps": 150,
    # warmup: no core entries until this many sampled closes exist,
    # no legs until this many 1-minute closes exist (0 = disabled).
    # The sampled averages need a few closes before their crossings
    # mean anything; any warmup of 6-20 samples skips the same early
    # whipsaw trade, so 13 sits on a plateau, not a knife edge.
    "warmup_samples": 13,
    "warmup_bars": 30,
}

BPS = 10000
USDC = 1_000_000  # quote units per USDC


class Ema:
    """Plain exponential average over integer closes."""

    def __init__(self, length):
        self.alpha_num = 2
        self.alpha_den = length + 1
        self.value = None

    def update(self, close):
        if self.value is None:
            self.value = close
        else:
            self.value = (self.alpha_num * close + (self.alpha_den - self.alpha_num) * self.value) // self.alpha_den
        return self.value


class Lot:
    """One filled buy, tracked so exits can be measured against its own price."""

    __slots__ = ("qty", "cost", "price", "kind")

    def __init__(self, qty, cost, price, kind):
        self.qty = qty
        self.cost = cost
        self.price = price
        self.kind = kind


class Bot:
    def __init__(self):
        self.p = PARAMS
        self.closes = {}          # symbol -> list of 1m closes
        self.ema1 = {}            # symbol -> Ema(60) on 1m closes
        self.s_fast = {}          # symbol -> Ema on sampled closes
        self.s_slow = {}
        self.prev_fast = {}
        self.prev_slow = {}
        self.lots = {}            # symbol -> [Lot]
        self.pending_kind = {}    # client_id -> (symbol, kind) for buys not yet filled
        self.sample_count = 0     # sampled closes seen
        self.bar_count = 0        # 1-minute closes seen

    # -- helpers ---------------------------------------------------------
    def _ensure(self, sym):
        if sym not in self.closes:
            self.closes[sym] = []
            self.ema1[sym] = Ema(self.p["dip_ema_len"])
            self.s_fast[sym] = Ema(self.p["ema_fast"])
            self.s_slow[sym] = Ema(self.p["ema_slow"])
            self.prev_fast[sym] = None
            self.prev_slow[sym] = None
            self.lots[sym] = []

    def _value(self, state, sym, qty, price=None):
        if price is None:
            price = state.close(sym)
        if price is None:
            return 0
        return state.value(sym, qty, price)

    def _book_fills(self, state, batch):
        for f in batch.get("fills", []):
            if f["status"] != "filled":
                continue
            sym = f["symbol"]
            self._ensure(sym)
            if f["side"] == "buy":
                kind = self.pending_kind.pop(f["client_id"], "core")
                self.lots[sym].append(Lot(int(f["qty"]), int(f["notional_quote_units"]),
                                          int(f["price"]), kind))
            else:
                qty = int(f["qty"])
                # remove FIFO from lots
                while qty > 0 and self.lots[sym]:
                    lot = self.lots[sym][0]
                    take = min(lot.qty, qty)
                    lot.qty -= take
                    lot.cost = lot.cost * (lot.qty) // (lot.qty + take) if lot.qty + take else 0
                    qty -= take
                    if lot.qty == 0:
                        self.lots[sym].pop(0)

    # -- main ------------------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        self._book_fills(state, batch)
        orders = []
        spent = 0  # quote units already committed by buys in this reply

        for bar in batch["bars"]:
            sym = bar["symbol"]
            self._ensure(sym)
            close = int(bar["c"])
            self.closes[sym].append(close)
            self.ema1[sym].update(close)
        self.bar_count += 1

        # sampled EMA update happens once per SAMPLE_MIN bars
        sampled = (state.seq % p["sample_min"] == 0) and state.seq > 0
        if sampled:
            self.sample_count += 1
        for sym in list(self.closes):
            if not sampled:
                continue
            close = state.close(sym)
            if close is None:
                continue
            self.prev_fast[sym] = self.s_fast[sym].value
            self.prev_slow[sym] = self.s_slow[sym].value
            self.s_fast[sym].update(close)
            self.s_slow[sym].update(close)

        for sym in list(self.closes):
            close = state.close(sym)
            if close is None:
                continue
            pos = state.positions.get(sym)
            held_qty = pos.qty if pos else 0
            held_cost = pos.cost if pos else 0
            lots = self.lots[sym]
            core_lots = [l for l in lots if l.kind == "core"]
            leg_lots = [l for l in lots if l.kind == "leg"]

            # ---- exits: legs first (small, quick), then core ----
            # Lots are removed only when the fill confirms (in _book_fills);
            # a rejected sell leaves the lot in place so the exit can retry.
            for lot in list(leg_lots):
                if lot.qty <= 0:
                    continue
                up = close * BPS >= lot.price * (BPS + p["leg_tp_bps"])
                down = close * BPS <= lot.price * (BPS - p["leg_sl_bps"])
                recovered = self.ema1[sym].value is not None and close >= self.ema1[sym].value
                if up or down or recovered:
                    orders.append({"side": "sell", "symbol": sym, "qty": lot.qty,
                                   "max_slippage_bps": p["max_slippage_bps"]})

            # core exits: cross-down, TP, SL
            core_qty = sum(l.qty for l in core_lots)
            core_cost = sum(l.cost for l in core_lots)
            if core_qty > 0 and core_cost > 0:
                cross_down = False
                if (self.prev_fast[sym] is not None and self.s_fast[sym].value is not None
                        and self.prev_fast[sym] > self.prev_slow[sym]
                        and self.s_fast[sym].value <= self.s_slow[sym].value):
                    cross_down = True
                val = self._value(state, sym, core_qty, close)
                tp = val * BPS >= core_cost * (BPS + p["core_tp_bps"])
                sl = val * BPS <= core_cost * (BPS - p["core_sl_bps"])
                if cross_down or tp or sl:
                    orders.append({"side": "sell", "symbol": sym, "qty": core_qty,
                                   "max_slippage_bps": p["max_slippage_bps"]})

            # ---- entries ----
            # core: cross-up on the sampled series
            if (sym in p["core_symbols"] and sampled
                    and self.sample_count >= p["warmup_samples"]
                    and self.prev_fast[sym] is not None
                    and self.prev_fast[sym] <= self.prev_slow[sym]
                    and self.s_fast[sym].value > self.s_slow[sym].value
                    and core_qty == 0):
                target = state.equity * p["core_pct"] // 100
                held_val = self._value(state, sym, held_qty, close)
                room = state.equity * 5000 // BPS - held_val
                amount = min(target, room, state.cash - spent)
                if amount >= 1_000_000:
                    cid = state.client_id()
                    self.pending_kind[cid] = "core"
                    orders.append({"side": "buy", "symbol": sym, "client_id": cid,
                                   "notional_quote_units": amount,
                                   "max_slippage_bps": p["max_slippage_bps"]})
                    spent += amount

            # dip leg: uptrend + close below 1m EMA(60)
            if (sym in p["leg_symbols"] and len(leg_lots) < p["leg_max"]
                    and self.bar_count >= p["warmup_bars"]
                    and self.s_fast[sym].value is not None
                    and self.s_fast[sym].value > self.s_slow[sym].value
                    and self.ema1[sym].value is not None):
                ema60 = self.ema1[sym].value
                if close * BPS <= ema60 * (BPS - p["dip_bps"]):
                    amount = p["leg_usd"] * USDC
                    held_val = self._value(state, sym, held_qty, close)
                    room = state.equity * 5000 // BPS - held_val
                    amount = min(amount, room, state.cash - spent)
                    if amount >= 1_000_000:
                        cid = state.client_id()
                        self.pending_kind[cid] = "leg"
                        orders.append({"side": "buy", "symbol": sym, "client_id": cid,
                                       "notional_quote_units": amount,
                                       "max_slippage_bps": p["max_slippage_bps"]})
                        spent += amount

        return orders


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
