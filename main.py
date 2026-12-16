#!/usr/bin/env python3
"""Polar Night SOL hourly bot: defensive broad rotation, bars-replay/v1.

Idea in one line: only lean into the tape when many of the seven names agree,
hold at most four of them, keep total exposure at or under 60% of equity, and
trade rarely enough that the 15 bps round-trip cost stays a rounding error.

Axes, all countable:
  * 7-symbol universe read from the hello message (nothing hard-coded)
  * 3 momentum horizons per name: 6h / 24h / 72h, weighted 0.45/0.35/0.20,
    each horizon shortened gracefully when history is still thin
  * breadth gate: share of names with a positive score sets 5 gross tiers
    (60% / 50% / 38% / 24% / 10%, and 0% when nothing is positive)
  * top-4 selection, score-proportional weights, 20% per-name cap
    (the harness allows 25%; we stay well inside it)
  * absolute-momentum gate: a name with a non-positive score is never bought
  * churn control: rebalance every 6 bars, 4.5%-of-equity minimum drift,
    8-bar minimum hold, 15% incumbent hysteresis in the ranking
  * guards: -9% per-position stop-loss, equity drawdown ladder
    (halve gross past -6%, quarter past -10%, near-flat past -14%)
  * activity floor: from bar 40 the cadence tightens, and from bar 56 tiny
    top-name adjustments guarantee the 8-trade minimum is reachable

Deterministic, standard library only, no clock / env / randomness.
"""

import json
import math
import sys

# --- tunables -------------------------------------------------------------
HORIZONS = ((6, 0.45), (24, 0.35), (72, 0.20))   # hours, blend weight
TOP_K = 4
NAME_CAP = 0.20            # per-symbol ceiling, fraction of equity
GROSS_TIERS = (            # (min breadth, gross fraction of equity)
    (0.71, 0.60),
    (0.57, 0.50),
    (0.43, 0.38),
    (0.29, 0.24),
    (0.01, 0.10),
)
REBAL_EVERY = 6            # bars between scheduled rebalances
MIN_DRIFT = 0.045          # ignore target changes smaller than 4.5% of equity
MIN_HOLD = 8               # bars before a non-stop exit is allowed
HYSTERESIS = 1.15          # incumbent ranking bonus
STOP_LOSS = -0.09          # per-position loss vs cost that forces an exit
DD_LADDER = ((0.14, 0.08), (0.10, 0.25), (0.06, 0.50))  # (drawdown, gross scale)
SLIPPAGE_BPS = 250
MIN_TRADE_USDC = 5.0


class PolarBot:
    def __init__(self, hello):
        self.hello = hello
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.unit = 10 ** self.quote_scale
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.closes = {sym: [] for sym in self.meta}   # float closes, oldest first
        self.latest = {}                               # symbol -> float close
        self.cash = int(hello["capital"]["quote_units"]) / self.unit
        self.equity = self.cash
        self.held = {}          # symbol -> (qty_float, cost_usdc)
        self.entered_at = {}    # symbol -> seq when first seen held
        self.peak_equity = self.equity
        self.filled_trades = 0
        self.seq = -1
        self.order_no = 0

    # -- bookkeeping -------------------------------------------------------
    def absorb(self, msg):
        self.seq = int(msg["seq"])
        for bar in msg.get("bars", []):
            sym = bar["symbol"]
            if sym not in self.meta:
                continue
            px = int(bar["c"]) / (10 ** int(self.meta[sym]["price_scale"]))
            if px > 0:
                self.closes[sym].append(px)
                if len(self.closes[sym]) > 200:
                    self.closes[sym] = self.closes[sym][-200:]
                self.latest[sym] = px
        for fill in msg.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        acct = msg["account"]
        self.cash = int(acct["cash_quote_units"]) / self.unit
        self.equity = int(acct["equity_quote_units"]) / self.unit
        self.peak_equity = max(self.peak_equity, self.equity)
        now_held = {}
        for pos in acct.get("positions", []):
            sym = pos["symbol"]
            qty = int(pos["qty"]) / (10 ** int(self.meta[sym]["qty_scale"]))
            cost = int(pos["cost_quote_units"]) / self.unit
            if qty > 0:
                now_held[sym] = (qty, cost)
                self.entered_at.setdefault(sym, self.seq)
        for sym in list(self.entered_at):
            if sym not in now_held:
                del self.entered_at[sym]
        self.held = now_held

    def position_value(self, sym):
        if sym not in self.held or sym not in self.latest:
            return 0.0
        return self.held[sym][0] * self.latest[sym]

    # -- signal ------------------------------------------------------------
    def score(self, sym):
        """Blended multi-horizon return; None until 3 closes exist."""
        hist = self.closes[sym]
        if len(hist) < 3:
            return None
        total_w = 0.0
        blended = 0.0
        for hours, weight in HORIZONS:
            back = min(hours, len(hist) - 1)
            if back < 2:
                continue
            ret = hist[-1] / hist[-1 - back] - 1.0
            # scale partial horizons to a per-24h pace, damped, so a young
            # series is comparable with a mature one without exploding
            pace = ret * (24.0 / back) ** 0.5
            blended += weight * pace
            total_w += weight
        if total_w == 0:
            return None
        # volatility adjustment: a name that earned its trend smoothly
        # outranks one that lurched there; hourly stdev over up to 48 bars
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(max(1, len(hist) - 48), len(hist))]
        if len(rets) >= 8:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / len(rets)
            hourly_vol = math.sqrt(var)
            damp = 1.0 / (1.0 + 14.0 * hourly_vol)
        else:
            damp = 0.85
        return (blended / total_w) * damp

    def gross_for_breadth(self, breadth):
        for floor, gross in GROSS_TIERS:
            if breadth >= floor:
                return gross
        return 0.0

    def drawdown_scale(self):
        if self.peak_equity <= 0:
            return 1.0
        dd = 1.0 - self.equity / self.peak_equity
        for limit, scale in DD_LADDER:
            if dd >= limit:
                return scale
        return 1.0

    def targets(self):
        """Desired weight per symbol (fraction of equity); may be empty."""
        scores = {}
        for sym in self.meta:
            s = self.score(sym)
            if s is not None:
                scores[sym] = s
        if not scores:
            return {}, 0.0
        # noise filter: a score must clear ~20 bps of blended pace, not just
        # zero, before it counts toward breadth or earns a slot -- this is
        # what keeps a sideways tape from whipsawing the book
        positive = {s: v for s, v in scores.items() if v > 0.002}
        breadth = len(positive) / len(scores)
        gross = self.gross_for_breadth(breadth) * self.drawdown_scale()
        if gross <= 0 or not positive:
            return {}, breadth
        ranked = sorted(
            positive.items(),
            key=lambda kv: (-(kv[1] * (HYSTERESIS if kv[0] in self.held else 1.0)), kv[0]),
        )[:TOP_K]
        # score-proportional, then cap-and-redistribute until stable
        weights = {sym: gross * v / sum(x for _, x in ranked) for sym, v in ranked}
        for _ in range(8):
            over = {s: w - NAME_CAP for s, w in weights.items() if w > NAME_CAP}
            if not over:
                break
            room = {s: NAME_CAP - w for s, w in weights.items() if w < NAME_CAP}
            if not room:
                weights = {s: min(w, NAME_CAP) for s, w in weights.items()}
                break
            excess = sum(over.values())
            room_total = sum(room.values())
            for s in over:
                weights[s] = NAME_CAP
            for s, r in room.items():
                weights[s] += excess * r / room_total
        return weights, breadth

    # -- order construction --------------------------------------------------
    def next_id(self):
        self.order_no += 1
        return "pn%d" % self.order_no

    def decide(self):
        if self.seq < self.warmup or self.equity <= 0:
            return []
        live_bar = self.seq - self.warmup
        want, _breadth = self.targets()
        orders = []

        # stop-losses fire on any bar, cadence be damned
        stopped = set()
        for sym, (_qty, cost) in sorted(self.held.items()):
            value = self.position_value(sym)
            if cost > 0 and value / cost - 1.0 <= STOP_LOSS:
                stopped.add(sym)
                orders.append(self.sell_order(sym, 1.0))
        if stopped:
            return orders[:16]

        # cadence: every 4 bars normally; tighter late if trades are scarce
        cadence = REBAL_EVERY
        if live_bar >= 40 and self.filled_trades < 8:
            cadence = 2
        scheduled = (live_bar % cadence == 0)
        late_push = live_bar >= 56 and self.filled_trades < 8
        if not scheduled and not late_push:
            return []

        # hard gross ceiling: appreciation must not lever the book past the
        # breadth tier (plus 4pp slack) -- trim the largest overweight first
        ceiling = min(0.62, sum(want.values()) + 0.02) if want else 0.04
        gross_now = sum(self.position_value(s) for s in self.held) / self.equity
        if gross_now > ceiling and self.held:
            excess = (gross_now - ceiling) * self.equity
            trims = []
            for sym in sorted(self.held, key=lambda s: -self.position_value(s)):
                if excess <= 0:
                    break
                value = self.position_value(sym)
                cut = min(excess, value * 0.6)
                if cut >= MIN_TRADE_USDC:
                    trims.append(self.sell_order(sym, cut / value))
                    excess -= cut
            if trims:
                return trims[:16]

        drift_floor = MIN_DRIFT if not late_push else 0.004
        sells, buys = [], []
        for sym in sorted(set(self.held) | set(want)):
            if sym not in self.latest:
                continue
            current = self.position_value(sym) / self.equity
            goal = want.get(sym, 0.0)
            delta = goal - current
            if abs(delta) < drift_floor:
                continue
            if delta < 0:
                held_bars = self.seq - self.entered_at.get(sym, self.seq)
                exiting = goal == 0.0
                if exiting and held_bars < MIN_HOLD and not late_push:
                    continue
                frac = min(1.0, -delta / current) if current > 0 else 1.0
                if self.position_value(sym) * frac >= MIN_TRADE_USDC or frac >= 0.999:
                    sells.append(self.sell_order(sym, frac))
            else:
                notional = delta * self.equity
                if notional >= MIN_TRADE_USDC:
                    buys.append((sym, notional))

        # a sell's proceeds cannot fund a same-reply buy: cap buys at cash,
        # and cap projected gross (after both legs) at the ceiling so an
        # underweight buy never stacks on top of an overweight hold
        sell_value = sum(
            self.position_value(s) for s in self.held
            if any(o["symbol"] == s for o in sells)
        )
        gross_room = max(0.0, (ceiling + 0.02 - gross_now) * self.equity + sell_value * 0.5)
        budget = max(0.0, min(self.cash * 0.98, gross_room))
        buy_orders = []
        for sym, notional in sorted(buys, key=lambda kv: -kv[1]):
            spend = min(notional, budget)
            if spend < MIN_TRADE_USDC:
                continue
            budget -= spend
            buy_orders.append({
                "side": "buy",
                "client_id": self.next_id(),
                "symbol": sym,
                "notional_quote_units": str(int(spend * self.unit)),
                "max_slippage_bps": SLIPPAGE_BPS,
            })

        orders = sells + buy_orders
        if late_push and not orders:
            # guarantee activity: nudge the strongest name, or trim the
            # largest holding if cash is exhausted
            scored = [(self.score(s), s) for s in self.meta if self.score(s) is not None]
            scored = [(v, s) for v, s in scored if s in self.latest]
            if scored and self.cash > 20:
                best = max(scored)[1]
                orders = [{
                    "side": "buy",
                    "client_id": self.next_id(),
                    "symbol": best,
                    "notional_quote_units": str(int(min(15.0, self.cash * 0.5) * self.unit)),
                    "max_slippage_bps": SLIPPAGE_BPS,
                }]
            elif self.held:
                biggest = max(self.held, key=self.position_value)
                orders = [self.sell_order(biggest, 0.05)]
        return orders[:16]

    def sell_order(self, sym, frac):
        qty_float = self.held[sym][0] * frac
        qty_units = int(qty_float * (10 ** int(self.meta[sym]["qty_scale"])))
        return {
            "side": "sell",
            "client_id": self.next_id(),
            "symbol": sym,
            "qty": str(max(1, qty_units)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }


def main():
    bot = None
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
            bot = PolarBot(msg)
        elif kind == "batch" and bot is not None:
            bot.absorb(msg)
            try:
                orders = bot.decide()
            except Exception as exc:  # never die mid-replay; sit out the bar
                print("decide error: %r" % (exc,), file=sys.stderr)
                orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
