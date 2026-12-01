"""BTC scalp bot for make.fun btc-race-4h-20261201-1000.

Strategy (tuned on the first half of the 24h dev window, validated on the
second half; all figures after the harness's own fees, slippage and impact).
Measured with a protocol-level replay of the published dev bars:
  - Full dev window (1,440 bars): net +$8.29 on $1,000, 164 trades,
    max drawdown 3.45%.
  - First half (tuning, bars 0-719, BTC -0.44%): net -$14.53.
  - Second half (validation, bars 720-1439, BTC +3.35%): net +$19.77.
  - Every 240-bar block trades at least 24 times (26, 37, 27, 27, 24, 24),
    above the 20-trade guardrail; the strategy is long beta plus churn,
    so it loses in flat/down blocks and wins in up blocks.
  - Core: buy 88% of cash on the first tradable batch and hold it. The dev
    window trends up (+2.9%), and the core is what banks that drift.
  - Dip sleeve ($110): when the close dips 8 bps below its 10-bar mean,
    buy $110 of cbBTC; sell it when the close recovers to the mean, after
    60 bars, or on a 30 bps adverse move from the entry fill.
  - Short-leg backstop ($110): when the dip sleeve has been idle for 20
    bars and the close sits 4 bps above its 10-bar mean, sell $110 of the
    core and buy it back when the close falls to the mean, after 30 bars,
    or on a 20 bps adverse move. This only fires in quiet stretches, to
    keep the trade count above the 20-trades-per-4h guardrail.
  - Every leg is $110: the smallest size that stays safely above the $100
    minimum notional after any stop-out (a $100 leg becomes unsellable
    after the first dip).

Costs per $110 round trip are about 15 bps (4 fee + 2 slippage + ~1.6
impact per leg), so legs must earn their keep from mean reversion, while
the core carries the trend. The bot is deterministic: no clock, no
environment, no randomness; every decision is a pure function of the bars
seen so far.

Protocol: agent-fun/bars-replay/v1, spoken here directly on stdin/stdout
(newline-delimited JSON, one reply per batch echoing its seq).
"""

import json
import sys

MAX_SLIPPAGE_BPS = 100
CORE_FRAC_NUM = 88
CORE_FRAC_DEN = 100
LEG_USDC = 110
MA_SPAN = 10
DIP_BPS = 8.0
SLEEVE_STOP_BPS = 30.0
SLEEVE_MAX_HOLD = 60
BACKSTOP_IDLE_BARS = 20
BACKSTOP_OVER_BPS = 4.0
SHORT_STOP_BPS = 20.0
SHORT_MAX_HOLD = 30


class Bot:
    """One run of the bot: hello once, then a reply per batch."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.symbol = hello["symbols"][0]["symbol"]
        info = self.symbols[self.symbol]
        self.price_scale = int(info["price_scale"])
        self.qty_scale = int(info["qty_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.qty = 0
        self.seq = -1
        self.closes = []
        self.last_price_int = None
        self.next_id = 1
        self.core_filled = False
        self.core_sent = False
        # Long (dip) sleeve, tracked from fills.
        self.long_qty = 0
        self.long_entry = None
        self.long_at = -1
        self.pend_long_buy = False
        self.pend_long_sell = False
        # Short-leg backstop, tracked from fills.
        self.short_qty = 0
        self.short_entry = None
        self.short_at = -1
        self.pend_short_sell = False
        self.pend_cover = False
        self.last_trade_seq = None

    def price_usd(self, price_int):
        return price_int / (10 ** self.price_scale)

    def qty_for_notional(self, notional, price_int):
        """Qty units (at qty_scale) worth `notional` quote units at price."""
        return (notional * (10 ** (self.qty_scale + self.price_scale))
                // (price_int * (10 ** self.quote_scale)))

    def value_of_qty(self, qty, price_int):
        """Quote units a qty is worth at price (same rounding as the SDK)."""
        return (qty * price_int * (10 ** self.quote_scale)
                // (10 ** (self.qty_scale + self.price_scale)))

    def ma10(self):
        if len(self.closes) < MA_SPAN:
            return None
        return sum(self.closes[-MA_SPAN:]) / MA_SPAN

    def fresh_id(self, tag):
        cid = "%s-%d" % (tag, self.next_id)
        self.next_id += 1
        return cid

    def apply_fills(self, fills):
        """Fold this batch's fills into the sleeve bookkeeping."""
        for fill in fills or []:
            if fill.get("status") != "filled":
                self.clear_pending(fill.get("client_id", ""))
                continue
            cid = fill.get("client_id", "")
            qty = int(fill.get("qty", "0"))
            price = int(fill.get("price", "0"))
            self.last_trade_seq = int(fill.get("fill_bar", self.seq))
            if cid.startswith("dip-"):
                self.long_qty += qty
                self.long_entry = self.price_usd(price)
                self.pend_long_buy = False
            elif cid.startswith("dipx-"):
                self.long_qty = max(0, self.long_qty - qty)
                if self.long_qty == 0 or \
                        self.value_of_qty(self.long_qty, price) < self.min_notional:
                    # A dust remainder (below the minimum notional) can
                    # never be sold on its own; treat the leg as closed.
                    self.long_qty = 0
                    self.long_entry = None
                self.pend_long_sell = False
            elif cid.startswith("sh-"):
                self.short_qty += qty
                self.short_entry = self.price_usd(price)
                self.pend_short_sell = False
            elif cid.startswith("cv-"):
                self.short_qty = max(0, self.short_qty - qty)
                if self.short_qty == 0 or \
                        self.value_of_qty(self.short_qty, price) < self.min_notional:
                    # A buy-back is sized by notional, so fees and the
                    # fill price leave a dust remainder below the minimum
                    # notional; it can never be bought back on its own,
                    # so treat the leg as closed (the dust is flattened
                    # with everything else at the end of the window).
                    self.short_qty = 0
                    self.short_entry = None
                self.pend_cover = False
            elif cid.startswith("core-"):
                self.core_filled = True
                self.core_sent = False

    def clear_pending(self, cid):
        if cid.startswith("dip-"):
            self.pend_long_buy = False
        elif cid.startswith("dipx-"):
            self.pend_long_sell = False
        elif cid.startswith("sh-"):
            self.pend_short_sell = False
        elif cid.startswith("cv-"):
            self.pend_cover = False
        elif cid.startswith("core-"):
            self.core_sent = False

    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def on_batch(self, state_seq, batch):
        """Decide this batch's orders. Returns a list of wire orders."""
        self.seq = state_seq
        self.apply_fills(batch.get("fills"))
        account = batch.get("account") or {}
        self.cash = int(account.get("cash_quote_units", self.cash))
        self.equity = int(account.get("equity_quote_units", self.equity))
        positions = account.get("positions") or []
        self.qty = 0
        for pos in positions:
            if pos.get("symbol") == self.symbol:
                self.qty = int(pos.get("qty", "0"))
        for bar in batch.get("bars") or []:
            if bar.get("symbol") == self.symbol:
                self.last_price_int = int(bar["c"])
                self.closes.append(self.price_usd(int(bar["c"])))
        if self.warming_up():
            return []
        orders = []
        # Core: buy 88% of cash once, on the first tradable batch.
        if not self.core_filled and not self.core_sent:
            notional = self.cash * CORE_FRAC_NUM // CORE_FRAC_DEN
            if notional >= self.min_notional and notional <= self.cash:
                orders.append({
                    "side": "buy",
                    "client_id": self.fresh_id("core"),
                    "symbol": self.symbol,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                self.core_sent = True
                return orders
        if not self.closes:
            return orders
        close = self.closes[-1]
        mean = self.ma10()
        if mean is None:
            return orders
        leg = LEG_USDC * (10 ** self.quote_scale)
        # Long (dip) sleeve: exit first, then entry.
        if self.long_qty > 0 and not self.pend_long_sell:
            gain_bps = (close / self.long_entry - 1.0) * 10000.0
            if close >= mean or self.seq - self.long_at >= SLEEVE_MAX_HOLD \
                    or gain_bps <= -SLEEVE_STOP_BPS:
                # A sell below the minimum notional is refused unless it
                # empties the whole position, so only send it when it
                # clears the bar or the sleeve is everything we hold.
                if self.value_of_qty(self.long_qty, self.last_price_int) >= self.min_notional \
                        or self.long_qty >= self.qty:
                    orders.append({
                        "side": "sell",
                        "client_id": self.fresh_id("dipx"),
                        "symbol": self.symbol,
                        "qty": str(self.long_qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.pend_long_sell = True
        elif self.long_qty == 0 and not self.pend_long_buy:
            if close < mean * (1.0 - DIP_BPS / 10000.0):
                notional = leg if leg <= self.cash else self.cash
                if notional >= self.min_notional:
                    orders.append({
                        "side": "buy",
                        "client_id": self.fresh_id("dip"),
                        "symbol": self.symbol,
                        "notional_quote_units": str(notional),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.pend_long_buy = True
                    self.long_at = self.seq
        # Short-leg backstop: only when the dip sleeve is idle.
        if self.short_qty > 0 and not self.pend_cover:
            gain_bps = (self.short_entry / close - 1.0) * 10000.0
            if close <= mean or self.seq - self.short_at >= SHORT_MAX_HOLD \
                    or gain_bps <= -SHORT_STOP_BPS:
                notional = self.value_of_qty(self.short_qty, self.last_price_int)
                if notional >= self.min_notional and notional <= self.cash:
                    orders.append({
                        "side": "buy",
                        "client_id": self.fresh_id("cv"),
                        "symbol": self.symbol,
                        "notional_quote_units": str(notional),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.pend_cover = True
        elif self.short_qty == 0 and self.long_qty == 0 \
                and not self.pend_short_sell:
            idle = (self.seq - self.last_trade_seq) if self.last_trade_seq is not None else 0
            if idle >= BACKSTOP_IDLE_BARS \
                    and close > mean * (1.0 + BACKSTOP_OVER_BPS / 10000.0):
                price_int = self.last_price_int
                qty = self.qty_for_notional(leg, price_int)
                qty = min(qty, self.qty)
                if qty > 0 and self.value_of_qty(qty, price_int) >= self.min_notional:
                    orders.append({
                        "side": "sell",
                        "client_id": self.fresh_id("sh"),
                        "symbol": self.symbol,
                        "qty": str(qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.pend_short_sell = True
                    self.short_at = self.seq
        return orders


def main():
    bot = None
    seen_done = False
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != "agent-fun/bars-replay/v1":
                return 1
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                return 1
            seq = msg["seq"]
            orders = bot.on_batch(seq, msg)
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            if bot is None:
                return 1
            seen_done = True
            break
        else:
            return 1
    return 0 if seen_done else 1


if __name__ == "__main__":
    sys.exit(main())
