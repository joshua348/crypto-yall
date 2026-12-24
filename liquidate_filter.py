"""Opt-in, read-only Liquidate.fun entry filter for the Aggressive oscillator.

These are explicit initial research hypotheses, not Astronomer's proprietary
indicator. The module never imports exchange clients, handles order secrets,
or submits orders. The executor retains all sizing, exit and halt rules.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import os
from urllib import error, parse, request

BASE = "https://mcp.liquidate.fun/v1/"
FULL_COVERAGE = frozenset({"BTC", "ETH", "SOL", "LINK", "XRP"})
FIVE_MIN = timedelta(minutes=5)
WINDOW = timedelta(hours=1)
# Initial uncalibrated thresholds; do not interpret them as model performance.
MIN_LIQ_FRACTION = 0.002  # reported liquidations / perp taker volume on sweep
MIN_OI_FLUSH = 0.003      # 0.30% decline in price-adjusted direct OI
MAX_PRICE_DRIFT = 0.005   # 0.50% divergence from final closed flow observation


class Unavailable(Exception):
    """A missing, stale or invalid data input; no new exposure."""


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        # The paid API key must never follow a redirect to any other origin.
        return None


def utc(value):
    if not isinstance(value, str):
        raise Unavailable("missing timestamp")
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if t.tzinfo is None:
            raise ValueError
        return t.astimezone(timezone.utc)
    except (ValueError, TypeError):
        raise Unavailable("invalid timestamp") from None


def number(value, positive=False, nonnegative=False):
    # Do not coerce absent values, booleans, NaN/inf or invalid strings to zero.
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        raise Unavailable("invalid numeric field")
    n = float(value)
    if not math.isfinite(n) or (positive and n <= 0) or (nonnegative and n < 0):
        raise Unavailable("invalid numeric field")
    return n


def stamp(data, coin, reference, max_age):
    if not isinstance(data, dict):
        raise Unavailable("invalid response")
    meta = data.get("meta")
    if not isinstance(meta, dict) or meta.get("coin") != coin:
        raise Unavailable("response coin mismatch")
    if meta.get("alerts") != []:
        raise Unavailable("provider data alerts or missing health metadata")
    as_of = utc(meta.get("as_of"))
    if as_of > reference + timedelta(seconds=5) or reference - as_of > max_age:
        raise Unavailable("stale or future data")
    return as_of


def floor5(t):
    return t.replace(minute=t.minute // 5 * 5, second=0, microsecond=0)


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


class LiquidateClient:
    def __init__(self, token=None, timeout=8):
        self.token = token if token is not None else os.environ.get("LIQUIDATE_FUN_API_KEY")
        self.timeout = timeout
        self.opener = request.build_opener(NoRedirect())

    def fetch(self, endpoint, coin, **params):
        if endpoint not in {"snapshot", "flow", "oi", "clusters", "health", "hl_anatomy"}:
            raise Unavailable("unexpected endpoint")
        if not self.token:
            raise Unavailable("Liquidate.fun API key is missing")
        url = BASE + endpoint + "?" + parse.urlencode({"coin": coin, **params})
        req = request.Request(url, headers={"Authorization": "Bearer " + self.token,
                                          "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise Unavailable("provider response too large")
                return json.loads(raw)
        except error.HTTPError as exc:
            # Never log response bodies, request headers or credential values.
            raise Unavailable(f"Liquidate.fun HTTP {exc.code}") from None
        except (OSError, ValueError):
            raise Unavailable("Liquidate.fun transport or JSON error") from None

    def observations(self, coin, now):
        # The map is frozen BEFORE the flow window, not reconstructed from today's levels.
        end = floor5(now)
        start = end - WINDOW
        prior_map = self.fetch("clusters", coin, only="clusters", at=iso(start))
        flow = self.fetch("flow", coin, minutes=60, bucket=5,
                          start=iso(start), end=iso(end))
        oi = self.fetch("oi", coin, hours=2, bucket=5,
                        start=iso(start - timedelta(minutes=10)), end=iso(end))
        snapshot = self.fetch("snapshot", coin)
        return snapshot, prior_map, flow, oi


def complete_flow(payload, start, end):
    rows = {}
    for b in payload.get("buckets", []):
        t = utc(b.get("t"))
        if t < start or t + FIVE_MIN > end:
            continue
        # The first/last rows can be explicitly partial according to the API.
        if (b.get("from") and utc(b["from"]) > t) or (
            b.get("to") and utc(b["to"]) < t + FIVE_MIN - timedelta(seconds=2)):
            continue
        if t in rows:
            raise Unavailable("duplicate flow bucket")
        rows[t] = b
    expected = [start + i * FIVE_MIN for i in range(12)]
    if sorted(rows) != expected:
        raise Unavailable("flow window incomplete")
    # Validate every field used for the decision before any arithmetic.
    return [(t, {key: number(rows[t].get(key), positive=key in {"open","close"},
                             nonnegative=key in {"perp_buy_usd","perp_sell_usd","liq_long_usd","liq_short_usd"})
                 for key in ("open","close","perp_buy_usd","perp_sell_usd","perp_net_usd",
                             "spot_net_usd","liq_long_usd","liq_short_usd")})
            for t in expected]


def oi_context(payload, sweep, end):
    rows = []
    for b in payload.get("buckets", []):
        t = utc(b.get("t"))
        if t < end:
            rows.append((t, b))
    rows.sort(key=lambda a:a[0])
    if len(set(t for t, _ in rows)) != len(rows):
        raise Unavailable("duplicate OI bucket")
    earlier = [r for r in rows if r[0] < sweep]
    if not earlier or not rows or rows[-1][0] <= sweep:
        raise Unavailable("missing before/after OI")
    t0, a = earlier[-1]
    t1, b = rows[-1]
    if sweep - t0 > 2 * FIVE_MIN or end - t1 > 2 * FIVE_MIN:
        raise Unavailable("stale OI observations")
    va, vb = a.get("by_venue"), b.get("by_venue")
    # Compare the identical direct-exchange set to avoid false flushes from missing venues.
    if not isinstance(va, dict) or not isinstance(vb, dict) or set(va)!=set(vb) or not va:
        raise Unavailable("OI venue coverage changed")
    q0 = sum(number(v, nonnegative=True) for v in va.values()) / number(a.get("price"), positive=True)
    q1 = sum(number(v, nonnegative=True) for v in vb.values()) / number(b.get("price"), positive=True)
    if q0 <= 0:
        raise Unavailable("zero prior OI")
    before_funding = number(a.get("funding_pct")) if a.get("funding_pct") is not None else None
    # Before-sweep positioning context, measured independently of the flush.
    # Use the same venues and at least 10 minutes of history; absence is not zero.
    build = None
    old = [r for r in earlier if r[0] <= t0 - 2 * FIVE_MIN]
    if old:
        _, prev = old[-1]
        vp = prev.get("by_venue")
        if isinstance(vp, dict) and set(vp) == set(va):
            prev_q = sum(number(v,nonnegative=True) for v in vp.values()) / number(prev.get("price"),positive=True)
            if prev_q>0: build=q0/prev_q-1
    return q1 / q0 - 1, build, before_funding


def oi_flush(payload, sweep, end):
    return oi_context(payload,sweep,end)[0]


def cluster_info(value, side):
    if not isinstance(value, dict) or value.get("side") != side:
        return None
    if value.get("cluster") is not True or value.get("swept") is not False:
        return None
    low = number(value.get("low"), positive=True)
    high = number(value.get("high"), positive=True)
    price = number(value.get("price"), positive=True)
    if not low <= price <= high:
        raise Unavailable("invalid cluster bounds")
    return {"side": side, "low": low, "high": high, "price": price,
            "cover": number(value.get("cover"), nonnegative=True),
            "estimated_usd": number(value.get("site_label_usd"), positive=True)}


def evaluate(coin, side, regime, observations, now, require_crowding=False):
    """Pure decision on fixed inputs. Returns (allowed, concise evidence).

    Regime excludes countertrend entries; a range permits either direction.
    Requires a *preexisting* cluster, observed close through then reclaim,
    actual reported liquidation flow, contracting price-adjusted OI, and
    confirming spot and perp flow. Opposite intact cluster is a reference,
    not a guaranteed price target. No partial exit execution here.
    """
    if side not in {"long", "short"} or regime not in {"up", "down", "range"}:
        return False, "missing direction or completed higher-timeframe regime", {}
    if (regime == "up" and side == "short") or (regime == "down" and side == "long"):
        return False, "countertrend to completed 4h regime", {}
    snapshot, prior_map, flow, oi = observations
    end = floor5(now); start = end - WINDOW
    stamp(snapshot, coin, now, timedelta(seconds=120))
    stamp(prior_map, coin, start, timedelta(minutes=5))
    if utc(prior_map.get("heat_at")) > start or start - utc(prior_map.get("heat_at")) > FIVE_MIN:
        raise Unavailable("historical map not frozen before window")
    # Historical end queries legitimately report as_of around the closed bucket boundary.
    stamp(flow, coin, end, timedelta(minutes=2))
    stamp(oi, coin, end, timedelta(minutes=5))
    raw_price = snapshot.get("price", {})
    price_time = utc(raw_price.get("at"))
    if price_time > now + timedelta(seconds=5) or now - price_time > timedelta(seconds=120):
        raise Unavailable("stale live price")
    price = number(raw_price.get("last"), positive=True)
    rows = complete_flow(flow, start, end)
    last = rows[-1][1]
    if abs(price / last["close"] - 1) > MAX_PRICE_DRIFT:
        return False, "price moved materially after closed flow window", {}
    if not isinstance(prior_map.get("levels"), list):
        raise Unavailable("missing historical cluster levels")
    side_liq = "liq_long_usd" if side == "long" else "liq_short_usd"
    other_liq = "liq_short_usd" if side == "long" else "liq_long_usd"
    candidates = []
    for raw in prior_map["levels"]:
        cluster = cluster_info(raw, side)
        if not cluster:
            continue
        lo, hi = cluster["low"], cluster["high"]
        # A close-through is observable in the data; do not pretend we know wick extremes.
        for i in range(1, len(rows)-2):
            t, b = rows[i]
            prev = rows[i-1][1]["close"]
            crossed = prev >= hi and b["close"] <= lo if side=="long" else prev<=lo and b["close"]>=hi
            if not crossed:
                continue
            total = b["perp_buy_usd"] + b["perp_sell_usd"]
            if total <= 0 or b[side_liq] <= b[other_liq] or b[side_liq]/total < MIN_LIQ_FRACTION:
                continue
            # Both of the final two full buckets must hold the reclaimed side.
            tail = rows[-2:]
            recovered = all(r["close"] > hi for _,r in tail) and price > hi if side=="long" else (
                        all(r["close"] < lo for _,r in tail) and price < lo)
            sign = 1 if side == "long" else -1
            if not recovered or any(sign*r["spot_net_usd"] <= 0 or sign*r["perp_net_usd"] <= 0 for _,r in tail):
                continue
            flush, build, pre_funding = oi_context(oi, t, end)
            if flush > -MIN_OI_FLUSH:
                continue
            # Astronomer mode asks for evidence of crowding *before* the sweep:
            # growing OI OR funding paid by the side that was forced out.
            # Funding is a positioning clue, not proof of a directional position.
            if require_crowding and not ((build is not None and build>=0.001) or
                     (pre_funding is not None and sign*pre_funding>0)):
                continue
            invalidation_price=min(lo,b["close"]) if side=="long" else max(hi,b["close"])
            candidates.append((t, cluster, b[side_liq], flush, build, pre_funding, invalidation_price))
    if not candidates:
        return False, "no confirmed liquidation sweep, reclaim and OI flush", {}
    # Latest qualifying sweep; no signal extrapolation or double counting.
    t, c, liquidated, flush, build, pre_funding, invalidation_price = max(candidates,key=lambda v:v[0])
    current_map = snapshot.get("liquidation_map")
    if not isinstance(current_map,dict): raise Unavailable("missing current liquidation map")
    target = cluster_info(current_map.get("cluster_above" if side=="long" else "cluster_below"),
                          "short" if side=="long" else "long")
    if target is None or (target["price"] <= price if side=="long" else target["price"] >= price):
        return False, "no intact opposing cluster beyond current price", {}
    evidence = {"regime": regime, "as_of": iso(now), "sweep_time": iso(t),
                "sweep_level": c["price"], "sweep_invalidation_price": invalidation_price,
                "sweep_reported_liq_usd": round(liquidated, 2),
                "sweep_cover": c["cover"], "adjusted_oi_change_pct": round(flush*100,4),
                "pre_sweep_oi_build_pct": None if build is None else round(build*100,4),
                "pre_sweep_funding_pct": pre_funding,
                "snapshot_price": price, "opposing_cluster_price": target["price"],
                "opposing_cluster_cover": target["cover"],
                "funding_pct": number(snapshot.get("funding_pct")),
                "accounts_long_pct": number(snapshot.get("accounts_long_pct")),
                "data_source": "Liquidate.fun"}
    return True, "confirmed sweep/reclaim with opposing cluster", evidence


def regime_from_candles(df, now):
    """Completed 4h closes only, aggregated from UTC 30m bars; no look-ahead."""
    import pandas as pd
    try:
        prices=df["Close"].copy()
        prices.index=pd.to_datetime(prices.index,utc=True)
        if prices.index.has_duplicates: return "unknown"
        prices=prices.sort_index()
        prices=prices[prices.index+pd.Timedelta(minutes=30)<=pd.Timestamp(now)]
        groups=prices.resample("4h",label="left",closed="left")
        complete=groups.count()==8
        closes=groups.last()[complete]
        boundary=pd.Timestamp(now).floor("4h")
        closes=closes[closes.index<boundary]
        expected=pd.date_range(end=boundary-pd.Timedelta(hours=4),periods=24,freq="4h",tz="UTC")
        if not closes.index[-24:].equals(expected): return "unknown"
        if not all(math.isfinite(float(v)) and float(v)>0 for v in closes.iloc[-24:]):
            return "unknown"
        sma=closes.rolling(20).mean()
        last=float(closes.iloc[-1]); mean=float(sma.iloc[-1]); prior=float(sma.iloc[-4])
        if last>mean and mean/prior-1>0.003: return "up"
        if last<mean and mean/prior-1<-0.003: return "down"
        return "range"
    except (ValueError, TypeError, IndexError, KeyError, ArithmeticError):
        return "unknown"


def check_entry(coin, side, regime, client=None, now=None, astronomer=False):
    """Fail closed for new exposure only, with no credentials in error output."""
    if coin not in FULL_COVERAGE:
        return False, "no full Liquidate.fun coverage for this asset", {}
    fixed_time = now is not None
    now = now or datetime.now(timezone.utc)
    if regime not in {"up","down","range"}:
        return False, "higher-timeframe regime unavailable", {}
    if (regime=="up" and side=="short") or (regime=="down" and side=="long"):
        return False, "countertrend to completed 4h regime", {}
    try:
        client = client or LiquidateClient()
        observations = client.observations(coin,now)
        evaluated_at = now if fixed_time else datetime.now(timezone.utc)
        if floor5(evaluated_at) != floor5(now):
            return False, "data collection crossed bucket boundary; retry next scheduled run", {}
        allowed, why, evidence = evaluate(coin,side,regime,observations,evaluated_at,require_crowding=astronomer)
        if allowed and astronomer:
            # HL tells us what was forced versus opened/closed. Single-venue
            # context, not a substitute for cross-venue flow and never a wallet read.
            end=floor5(evaluated_at)
            anatomy=client.fetch("hl_anatomy",coin,minutes=15,wallets="no",end=iso(end))
            stamp(anatomy,coin,end,timedelta(minutes=5))
            bought=anatomy["takers_bought"];sold=anatomy["takers_sold"]
            evidence.update({"hl_new_longs_usd":number(bought["opening_longs_usd"],nonnegative=True),
                             "hl_closing_shorts_usd":number(bought["closing_shorts_usd"],nonnegative=True),
                             "hl_new_shorts_usd":number(sold["opening_shorts_usd"],nonnegative=True),
                             "hl_closing_longs_usd":number(sold["closing_longs_usd"],nonnegative=True)})
        return allowed,why,evidence
    except Unavailable as exc:
        return False, str(exc), {}
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError, OverflowError):
        return False, "unexpected provider schema; entry blocked", {}
