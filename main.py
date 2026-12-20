"""Hourly Solana trading bot: trend-filtered momentum rotation.

Speaks agent-fun/bars-replay/v1 on stdin/stdout. Every few bars it ranks
the universe by recent momentum among assets trading above their slow
EMA, holds the strongest few at equal weight (under the 25% cap), cuts
positions that fall hard from entry, and otherwise sits in cash.
Deterministic: no randomness, no network, no files.
"""
import json
import sys

REBALANCE_EVERY = 6      # bars between portfolio reviews
MAX_HOLDINGS = 4
TARGET_WEIGHT = 0.22     # of equity, per holding (cap is 0.25)
STOP_LOSS = -0.06        # exit a holding down this much from cost
FAST = 6                 # fast EMA span, hours
SLOW = 24                # slow EMA span, hours
MOMENTUM = 12            # lookback for the ranking return, hours


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.quote_scale = 6
        self.closes = {}
        self.bar_count = 0
        self.order_seq = 0

    def on_hello(self, msg):
        self.symbols = [s["symbol"] for s in msg["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in msg["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in msg["symbols"]}
        self.quote_scale = msg["capital"]["quote_scale"]
        self.closes = {s: [] for s in self.symbols}

    def ema(self, values, span):
        if not values:
            return None
        k = 2.0 / (span + 1)
        out = values[0]
        for v in values[1:]:
            out = v * k + out * (1 - k)
        return out

    def score(self, symbol):
        closes = self.closes[symbol]
        if len(closes) < SLOW:
            return None
        price = closes[-1]
        fast = self.ema(closes[-FAST * 3:], FAST)
        slow = self.ema(closes, SLOW)
        if price <= slow or fast <= slow:
            return None  # no uptrend, no trade
        past = closes[-MOMENTUM - 1] if len(closes) > MOMENTUM else closes[0]
        momentum = price / past - 1.0 if past > 0 else 0.0
        trend = price / slow - 1.0
        return momentum + 0.5 * trend

    def next_id(self, symbol):
        self.order_seq += 1
        return "r%d-%s" % (self.order_seq, symbol)

    def on_batch(self, msg):
        for bar in msg["bars"]:
            symbol = bar["symbol"]
            scale = 10 ** self.price_scale.get(symbol, 6)
            self.closes.setdefault(symbol, []).append(int(bar["c"]) / scale)
        self.bar_count += 1
        account = msg["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: p for p in account["positions"]
                     if int(p["qty"]) > 0}
        orders = []
        # Stop-loss first: leave anything that has fallen hard from cost.
        stopped = set()
        for symbol, pos in positions.items():
            closes = self.closes.get(symbol) or []
            if not closes:
                continue
            qty = int(pos["qty"]) / (10 ** self.qty_scale.get(symbol, 6))
            cost = int(pos["cost_quote_units"]) / (10 ** self.quote_scale)
            if qty > 0 and cost > 0:
                value = qty * closes[-1]
                if value / cost - 1.0 <= STOP_LOSS:
                    orders.append({
                        "side": "sell", "client_id": self.next_id(symbol),
                        "symbol": symbol, "qty": pos["qty"],
                        "max_slippage_bps": 100})
                    stopped.add(symbol)
        if self.bar_count % REBALANCE_EVERY != 0 or equity <= 0:
            return orders
        ranked = []
        for symbol in self.symbols:
            s = self.score(symbol)
            if s is not None and s > 0:
                ranked.append((s, symbol))
        ranked.sort(reverse=True)
        wanted = [symbol for _, symbol in ranked[:MAX_HOLDINGS]]
        # Sell holdings that fell out of the wanted set.
        for symbol, pos in positions.items():
            if symbol not in wanted and symbol not in stopped:
                orders.append({
                    "side": "sell", "client_id": self.next_id(symbol),
                    "symbol": symbol, "qty": pos["qty"],
                    "max_slippage_bps": 100})
        # Buy wanted names we do not hold yet, sized to the target weight
        # and never beyond the cash on hand.
        target = int(equity * TARGET_WEIGHT)
        budget = cash
        for symbol in wanted:
            if symbol in positions or symbol in stopped:
                continue
            spend = min(target, budget)
            if spend < 2_000_000:  # keep clear of the min notional
                continue
            orders.append({
                "side": "buy", "client_id": self.next_id(symbol),
                "symbol": symbol, "notional_quote_units": str(spend),
                "max_slippage_bps": 100})
            budget -= spend
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
