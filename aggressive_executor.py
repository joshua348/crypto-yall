"""
aggressive_executor.py — 30-min trade executor with pyramiding.

Higher trade frequency than the standard intraday bot. Tighter stops,
tighter drawdown halt, more max positions. Operates on a completely
separate capital pool and state Gist.

Required environment variables:
    HL_PRIVATE_KEY / HL_ACCOUNT_ADDRESS / HL_TESTNET
    GIST_TOKEN / AGGRESSIVE_GIST_ID    (separate from daily & intraday Gists)
    AGGRESSIVE_CAPITAL                  (capital pool, e.g. 3000)
    AGGRESSIVE_MAX_POSITIONS            (defaults to 4)
    AGGRESSIVE_DD_PCT                   (defaults to 3 — tighter than others)
    AGGRESSIVE_KILL_SWITCH              ("OFF" halts aggressive only)
    GMAIL_USER / GMAIL_APP_PASSWORD / NOTIFY_EMAILS
    TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID
"""

from decimal import Decimal, ROUND_UP
import json
import os
import sys
import datetime as dt

import requests

from intraday_data_loader import fetch_all_intraday, HL_SYMBOL_MAP
from aggressive_strategy import generate_aggressive_signals, classify_aggressive_signal
from hyperliquid_executor import (
    ASSETS,
    execution_summary,
    get_client,
    get_account_equity,
    get_open_positions,
    get_mid_price,
    get_size_decimals,
    _parse_response,
    _send_email,
    _send_telegram,
)
from backtester import get_asset_profile
from liquidate_filter import check_entry, regime_from_candles, MAX_PRICE_DRIFT
from astronomer_management import (plan_position, matches_position, next_action,
                                  confirmed_partial, MIN_NOTIONAL_USD, TARGET_SLIPPAGE)


STATE_FILENAME = "aggressive_state.json"
ORDER_USD = Decimal("25")
COIN_LIMIT = Decimal("100")


def entry_plan(info, exchange, trade, capital, max_positions):
    """Size by dollar exposure, never by leverage. Only called for new risk."""
    leverage = int(os.environ.get("AGGRESSIVE_LEVERAGE", "3"))
    if not 3 <= leverage <= 10:
        raise ValueError("Aggressive leverage must be an integer from 3 to 10")
    coin = trade["hl_coin"]
    address = exchange.account_address
    positions = get_open_positions(info, address)
    position = positions.get(coin)
    adding = trade["action"].startswith("pyramid_")
    if adding:
        if not position or (position["size"] > 0) != (trade["side"] == "long"):
            raise ValueError("Position changed before add")
        if not position["unrealized_pnl"] > 0:
            raise ValueError("No additions to losing or flat positions")
    elif position or len(positions) >= max_positions:
        raise ValueError("Position exists or no free slot")
    if any(order["coin"] == coin for order in info.open_orders(address)):
        raise ValueError("Pending order on coin")
    mid = Decimal(str(get_mid_price(info, coin)))
    digits = get_size_decimals(info, coin)
    if not mid.is_finite() or mid <= 0 or not 0 <= digits <= 8:
        raise ValueError("Invalid price or precision")
    qty = (ORDER_USD / mid).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_UP)
    held = abs(Decimal(str(position["size"]))) if position else Decimal(0)
    # Reserve a buffer for price movement, including on existing exposure.
    if (held + qty) * mid * Decimal("1.05") > COIN_LIMIT:
        raise ValueError("Would exceed per-coin exposure cap")
    budget = Decimal(str(capital))
    available = Decimal(str(info.user_state(address)["withdrawable"]))
    if not all(v.is_finite() and v > 0 for v in (budget, available)):
        raise ValueError("Invalid margin or capital")
    if qty * mid * Decimal("1.06") / leverage > min(budget, available):
        raise ValueError("Insufficient available margin or configured capital")
    return float(qty), leverage


# ── State persistence (separate Gist) ───────────────────────────────────────

def load_state() -> dict:
    gist_token = os.environ.get("GIST_TOKEN")
    gist_id = os.environ.get("AGGRESSIVE_GIST_ID")
    if not gist_token or not gist_id:
        raise RuntimeError("Aggressive state credentials are required")
    resp = requests.get(
        f"https://api.github.com/gists/{gist_id}",
        headers={"Authorization": f"token {gist_token}"},
        timeout=15,
    )
    resp.raise_for_status()
    files = resp.json().get("files", {})
    if STATE_FILENAME not in files:
        raise RuntimeError("Aggressive state file is missing; refusing to trade")
    try:
        state = json.loads(files[STATE_FILENAME]["content"])
        if not isinstance(state, dict):
            raise ValueError("Expected a state object")
        return state
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError("Cannot read Aggressive state; refusing to trade") from exc


def save_state(state: dict):
    gist_token = os.environ.get("GIST_TOKEN")
    gist_id = os.environ.get("AGGRESSIVE_GIST_ID")
    if not gist_token or not gist_id:
        raise RuntimeError("Aggressive state credentials are required")
    resp = requests.patch(
        f"https://api.github.com/gists/{gist_id}",
        headers={"Authorization": f"token {gist_token}"},
        json={"files": {STATE_FILENAME: {"content": json.dumps(state, indent=2)}}},
        timeout=15,
    )
    resp.raise_for_status()


def adopt_open_positions(state, positions, adoption_id):
    """One-time bookkeeping only: never place orders or change leverage."""
    if not adoption_id or state.get("position_adoption", {}).get("id") == adoption_id:
        return False
    supported = {HL_SYMBOL_MAP[t] for t in ASSETS}
    unsupported = set(positions) - supported
    if unsupported:
        raise RuntimeError(f"Cannot manage unsupported positions: {sorted(unsupported)}")
    previous = set(state.get("owned_coins", []))
    newly_owned = set(positions) - previous
    pyramids = {c: n for c, n in state.get("pyramid_state", {}).items() if c in positions}
    # Imported positions have unknown add-on history; don't add more exposure.
    for coin in newly_owned:
        pyramids[coin] = 2
    state["owned_coins"] = sorted(positions)
    state["open_positions"] = {c: dict(p) for c, p in positions.items()}
    state["pyramid_state"] = pyramids
    state["position_adoption"] = {
        "id": adoption_id,
        "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        "coins": sorted(positions),
        "newly_owned": sorted(newly_owned),
    }
    return True


# ── Signal computation ─────────────────────────────────────────────────────

def signal_mode() -> str:
    # Empty variable keeps the legacy oscillator. Invalid values cannot add risk.
    return os.environ.get("AGGRESSIVE_SIGNAL_MODE", "").strip().lower() or "oscillator"


def compute_aggressive_signals() -> dict:
    """Fetch 30-min candles and compute aggressive signals per asset."""
    all_data = fetch_all_intraday(list(ASSETS.keys()), interval="30m", lookback_hours=1000)
    current = {}
    mode = signal_mode()
    now = dt.datetime.now(dt.timezone.utc)

    for ticker in ASSETS:
        try:
            df = all_data.get(ticker)
            if df is None or df.empty or len(df) < 50:
                continue

            profile = get_asset_profile(ticker)
            sig = generate_aggressive_signals(df, allow_short=profile["allow_short"])

            last = int(sig["Signal"].iloc[-1])
            prev = int(sig["Signal"].iloc[-2]) if len(sig) >= 2 else last
            action = classify_aggressive_signal(last, prev)
            price = float(df["Close"].iloc[-1])
            osc = float(sig["TwoPole_Osc"].iloc[-1]) if "TwoPole_Osc" in sig.columns else 0.0
            pyramid = int(sig["Pyramid"].iloc[-1]) if "Pyramid" in sig.columns else 0
            prev_pyramid = int(sig["Pyramid"].iloc[-2]) if len(sig) >= 2 and "Pyramid" in sig.columns else pyramid

            current[ticker] = {
                "signal": last,
                "action": action,
                "price": price,
                "osc": osc,
                "pyramid": pyramid,
                "pyramid_added": pyramid > prev_pyramid,  # fresh pyramid this bar
            }
            if mode in {"liquidity_filter", "astronomer"}:
                # Baseline exit signals remain untouched.
                current[ticker]["liquidity_regime"] = regime_from_candles(df, now)
        except Exception as e:
            print(f"Error on {ticker}: {e}")

    return current


# ── Trade decisions ─────────────────────────────────────────────────────────

def decide_trades(signals: dict, open_positions: dict, max_positions: int,
                  pyramid_state: dict) -> list[dict]:
    """Decide trades, including pyramid adds on existing winners."""
    trades = []

    # Close out positions that should exit
    for ticker, info in signals.items():
        hl_coin = HL_SYMBOL_MAP[ticker]
        pos = open_positions.get(hl_coin)
        if pos is None:
            continue
        is_long = pos["size"] > 0
        is_short = pos["size"] < 0

        action = info["action"]
        if action == "flat" or (action == "sell_exit" and is_long) or \
           (action == "cover_short" and is_short) or \
           (action == "buy" and is_short) or \
           (action == "enter_short" and is_long):
            trades.append({
                "ticker": ticker, "hl_coin": hl_coin,
                "action": "close",
                "side": "long" if is_long else "short",
                "reason": f"{action} signal",
            })

    closes = {t["hl_coin"] for t in trades if t["action"] == "close"}
    remaining = {c: p for c, p in open_positions.items() if c not in closes}

    # Pyramid adds on existing winners — these don't count toward max_positions
    for ticker, info in signals.items():
        hl_coin = HL_SYMBOL_MAP[ticker]
        if hl_coin not in remaining:
            continue
        if not info.get("pyramid_added") or (remaining[hl_coin]["size"] > 0) != (info["signal"] == 1):
            continue
        # Limit pyramid count
        current_pyramid = pyramid_state.get(hl_coin, 0)
        if current_pyramid >= 2:
            continue
        side = "long" if remaining[hl_coin]["size"] > 0 else "short"
        trades.append({
            "ticker": ticker, "hl_coin": hl_coin,
            "action": f"pyramid_{side}",
            "side": side,
            "reason": f"pyramid add #{current_pyramid + 1} (osc re-entry)",
        })

    slots = max(0, max_positions - len(remaining))

    # Open new positions, prioritized by oscillator magnitude
    candidates = []
    for ticker, info in signals.items():
        hl_coin = HL_SYMBOL_MAP[ticker]
        if hl_coin in remaining:
            continue
        action = info["action"]
        if action in ("buy", "hold_long"):
            reason = "buy signal" if action == "buy" else "sync to hold_long"
            candidates.append({
                "ticker": ticker, "hl_coin": hl_coin,
                "action": "open_long", "side": "long",
                "reason": reason,
                "priority": abs(info["osc"]),
            })
        elif action in ("enter_short", "hold_short"):
            reason = "enter_short signal" if action == "enter_short" else "sync to hold_short"
            candidates.append({
                "ticker": ticker, "hl_coin": hl_coin,
                "action": "open_short", "side": "short",
                "reason": reason,
                "priority": abs(info["osc"]),
            })

    candidates.sort(key=lambda c: c["priority"], reverse=True)
    trades.extend(candidates[:slots])
    return trades


def execute_trade(info, exchange, trade: dict, capital: float, max_positions: int) -> dict:
    coin = trade["hl_coin"]
    if trade["action"] == "close":
        resp = exchange.market_close(coin)
        return _parse_response(trade, resp, info, coin)

    try:
        size, leverage = entry_plan(info, exchange, trade, capital, max_positions)
    except (ValueError, KeyError, TypeError, ArithmeticError) as e:
        return {**trade, "status": "skipped", "reason": str(e)}

    # Do not open at an unintended leverage if the exchange rejects the setting.
    try:
        leverage_result = exchange.update_leverage(int(leverage), coin, True)
        if not isinstance(leverage_result, dict) or leverage_result.get("status") != "ok":
            return {**trade, "status": "error", "error": f"Leverage update rejected: {leverage_result}"}
    except Exception as e:
        return {**trade, "status": "error", "error": f"Leverage update failed: {e}"}

    is_buy = trade["action"] in ("open_long", "pyramid_long")
    resp = exchange.market_open(coin, is_buy, size, slippage=0.01)
    return _parse_response(trade, resp, info, coin)


# ── Guardrails ──────────────────────────────────────────────────────────────

def kill_switch_off() -> bool:
    return os.environ.get("AGGRESSIVE_KILL_SWITCH", "").strip().upper() != "ON"


def check_daily_drawdown(state: dict, equity: float, threshold: float) -> tuple[bool, dict]:
    today = dt.date.today().isoformat()
    key = f"day_start_{today}"
    start = state.get(key)
    update = {}
    if start is None:
        update[key] = equity
        return False, update
    dd = (equity - start) / start * 100 if start > 0 else 0
    if dd <= -threshold:
        update["halted_today"] = today
        update["halt_reason"] = f"Aggressive DD {dd:.2f}% exceeded {-threshold}%"
        return True, update
    return False, update


def management_trades(info, signals, managed_positions, plans, baseline_trades):
    """Insert risk-reducing structural/partial exits before any new entries.
    Only positions with matching, actual recorded fills are eligible. Existing
    oscillator closes always take priority and never depend on Liquidate.fun.
    """
    closes = [t for t in baseline_trades if t["action"] == "close"]
    already_closing = {t["hl_coin"] for t in closes}
    reductions = []
    reverse = {coin:ticker for ticker,coin in HL_SYMBOL_MAP.items()}
    for coin,pos in managed_positions.items():
        plan=plans.get(coin)
        if not isinstance(plan,dict) or coin in already_closing or coin not in reverse:
            continue
        if not matches_position(plan,pos):
            print(f"  {coin} Astronomer plan identity mismatch; baseline exits preserved")
            continue
        try:
            decision=next_action(plan,pos,get_mid_price(info,coin))
        except Exception:
            print(f"  {coin} Astronomer management quote unavailable; baseline exits preserved")
            continue
        common={"ticker":reverse[coin],"hl_coin":coin,"side":plan["side"]}
        if decision=="close":
            closes.append({**common,"action":"close","reason":"Astronomer structural stop reference reached"})
            already_closing.add(coin)
        elif decision=="partial":
            reductions.append({**common,"action":"partial","reason":"Astronomer first opposing liquidity target"})
    # No pyramids in the Astronomer mode; don't reinterpret a partially closed
    # runner as a fresh entry or reverse a position while its close is pending.
    reduced={t["hl_coin"] for t in reductions}
    opens=[t for t in baseline_trades if t["action"].startswith("open_") and
           t["hl_coin"] not in already_closing and t["hl_coin"] not in reduced]
    return closes+reductions+opens


def execute_partial(info, exchange, trade, plan):
    """Use an explicitly sided, reduce-only IOC with validated size/price.
    Re-read position, orders and exchange price immediately before any reduction.
    Calling this function is intentionally reserved for owner-enabled Astronomer mode.
    """
    coin=trade["hl_coin"]
    try:
        address=exchange.account_address
        pos=get_open_positions(info,address).get(coin)
        if not pos or not matches_position(plan,pos):
            return {**trade,"status":"skipped","reason":"position changed before partial"}
        if any(o["coin"]==coin for o in info.open_orders(address)):
            return {**trade,"status":"skipped","reason":"pending order on coin"}
        mid=Decimal(str(get_mid_price(info,coin)))
        qty=Decimal(str(plan["partial_qty"]))
        held=abs(Decimal(str(pos["size"])))
        digits=get_size_decimals(info,coin)
        if isinstance(digits,bool) or not isinstance(digits,int) or not 0<=digits<=6:
            return {**trade,"status":"skipped","reason":"unsupported perp size precision"}
        quantum=Decimal(1).scaleb(-digits)
        if not mid.is_finite() or mid<=0 or not qty.is_finite() or not held.is_finite():
            raise ValueError("invalid quantity or quote")
        if not 0<qty<held or qty.quantize(quantum)!=qty:
            return {**trade,"status":"skipped","reason":"unsafe partial quantity"}
        conservative_px=mid*Decimal("0.99")
        if qty*conservative_px<MIN_NOTIONAL_USD or (held-qty)*conservative_px<MIN_NOTIONAL_USD:
            return {**trade,"status":"skipped","reason":"partial or remainder below modeled minimum"}
        if next_action({**plan,"partial_status":"ready"},pos,float(mid))!="partial":
            return {**trade,"status":"skipped","reason":"target no longer reached"}
        # Match the official SDK perp-price convention (5 significant digits,
        # no more than 6 - size decimals). Keep the side explicit so a racing
        # reversal cannot turn the planned reduction into an opposite-side order.
        is_buy=plan["side"]=="short"
        limit=float(round(float(f"{float(mid)*(1+TARGET_SLIPPAGE if is_buy else 1-TARGET_SLIPPAGE):.5g}"),6-digits))
        if limit<=0:
            return {**trade,"status":"skipped","reason":"invalid IOC price"}
    except (ValueError,KeyError,TypeError,ArithmeticError,AttributeError):
        return {**trade,"status":"skipped","reason":"partial preflight failed"}
    except Exception:
        return {**trade,"status":"skipped","reason":"partial preflight unavailable"}
    try:
        resp=exchange.order(coin,is_buy,float(qty),limit,{"limit":{"tif":"Ioc"}},reduce_only=True)
    except Exception:
        # A transport failure may have happened AFTER execution. Never retry it.
        return {**trade,"status":"unknown","reason":"partial submission not confirmed"}
    return _parse_response(trade,resp,info,coin)


# ── Main ────────────────────────────────────────────────────────────────────

def main():
    print(f"Aggressive executor started at {dt.datetime.now(dt.timezone.utc).isoformat()}")

    if kill_switch_off():
        print("Aggressive KILL_SWITCH is OFF — halting")
        sys.exit(0)

    try:
        info, exchange, address = get_client()
    except Exception as e:
        print(f"Client init failed: {e}")
        _send_email([], f"AGGRESSIVE CLIENT INIT FAILED: {e}")
        sys.exit(1)

    state = load_state()
    adoption_id = os.environ.get("AGGRESSIVE_ADOPT_EXISTING_ID", "")
    if adoption_id and state.get("position_adoption", {}).get("id") != adoption_id:
        positions = get_open_positions(info, address)
        adopt_open_positions(state, positions, adoption_id)
        save_state(state)
        verified = load_state()
        if verified.get("position_adoption") != state["position_adoption"] or \
           verified.get("owned_coins") != state["owned_coins"]:
            raise RuntimeError("Position adoption could not be verified")
        print(f"Adopted existing positions: {state['owned_coins']}; no orders submitted")
        print("Normal Aggressive management resumes on the next run")
        return
    if os.environ.get("AGGRESSIVE_HANDOVER_ONLY", "").lower() == "true":
        print(f"Adoption already recorded for {state.get('owned_coins', [])}; no orders submitted")
        return
    equity = get_account_equity(info, address)
    threshold = float(os.environ.get("AGGRESSIVE_DD_PCT", "3"))
    previous_halt = state.get("halted_today")
    halted, state_update = check_daily_drawdown(state, equity, threshold)
    state.update(state_update)

    today = dt.date.today().isoformat()
    exits_only = halted or state.get("halted_today") == today
    if exits_only:
        print("Daily halt: exits only; no entries or additions")
        save_state(state)

    signals = compute_aggressive_signals()
    open_positions = get_open_positions(info, address)
    capital = float(os.environ.get("AGGRESSIVE_CAPITAL", "3000"))
    max_positions = int(os.environ.get("AGGRESSIVE_MAX_POSITIONS", "4"))

    # Filter assets to those listed on this Hyperliquid environment
    available = set(info.all_mids().keys())
    signals = {t: s for t, s in signals.items() if HL_SYMBOL_MAP[t] in available}
    skipped = [t for t in ASSETS if t not in signals]
    if skipped:
        print(f"Skipping unavailable assets on this env: {skipped}")

    # Ownership tracking with stale-position reconciliation
    owned_coins = set(state.get("owned_coins", []))
    stale_owned = owned_coins - set(open_positions.keys())
    if stale_owned:
        print(f"Dropping stale owned coins (no position on exchange): {stale_owned}")
        owned_coins -= stale_owned

    managed_positions = {c: p for c, p in open_positions.items() if c in owned_coins}

    # Per-coin pyramid state (persisted across runs)
    pyramid_state = state.get("pyramid_state", {})

    mode = signal_mode()
    plans = state.get("astronomer_plans", {})
    if not isinstance(plans,dict):
        plans={}
    plans={coin:p for coin,p in plans.items() if coin in managed_positions and isinstance(p,dict)}
    trades = decide_trades(signals, managed_positions, max_positions, pyramid_state)
    if mode == "astronomer":
        trades=management_trades(info,signals,managed_positions,plans,trades)
    if exits_only:
        trades = [trade for trade in trades if trade["action"] in {"close","partial"}]
    print(f"Decided on {len(trades)} aggressive trade(s) (own {len(owned_coins)} position(s))")

    results = []
    liquidity_decisions = []
    filled_sweeps = state.get("liquidity_filled_sweeps", {})
    if not isinstance(filled_sweeps, dict):
        filled_sweeps = {}
    for trade in trades:
        # decide_trades returns closes first. Do not fetch vendor data for exits;
        # outages, limits and malformed responses must not block protective exits.
        evidence={}
        if trade["action"] not in {"close","partial"} and mode != "oscillator":
            if mode not in {"liquidity_filter","astronomer"}:
                allowed, why, evidence = False, "unknown AGGRESSIVE_SIGNAL_MODE", {}
            else:
                try:
                    regime = signals.get(trade["ticker"], {}).get("liquidity_regime", "unknown")
                    if mode=="astronomer":
                        allowed, why, evidence = check_entry(trade["hl_coin"],trade["side"],regime,astronomer=True)
                    else:
                        allowed, why, evidence = check_entry(trade["hl_coin"], trade["side"], regime)
                    if allowed:
                        sweep_key = f"{trade['hl_coin']}:{trade['side']}"
                        sweep_time = evidence.get("sweep_time")
                        if not isinstance(sweep_time, str) or filled_sweeps.get(sweep_key) == sweep_time:
                            allowed, why = False, "missing or already-filled sweep"
                    if allowed:
                        mid = float(get_mid_price(info, trade["hl_coin"]))
                        provider_mid = float(evidence["snapshot_price"])
                        if not (mid > 0 and provider_mid > 0 and abs(mid / provider_mid - 1) <= MAX_PRICE_DRIFT):
                            allowed, why = False, "exchange price differs from data snapshot"
                        elif mode=="astronomer":
                            # Validate structural risk and target before entry. Exact
                            # fill and precision are recomputed only on confirmation.
                            digits=get_size_decimals(info,trade["hl_coin"])
                            plan_position(trade["side"],mid,float(ORDER_USD)/mid,evidence,digits)
                except Exception:
                    # This is intentionally limited to new-exposure filtering.
                    # No exception text (which might include auth details).
                    allowed, why, evidence = False, "liquidity gate unavailable", {}
            liquidity_decisions.append({"coin": trade["hl_coin"], "action": trade["action"],
                                        "allowed": allowed, "reason": why, **evidence})
            print(f"  {trade['hl_coin']} {trade['action']} liquidity filter: {'PASS' if allowed else 'BLOCK'} ({why})")
            if not allowed:
                continue
        if trade["action"]=="partial":
            coin=trade["hl_coin"]
            original_plan=plans.get(coin)
            if mode!="astronomer" or not original_plan or original_plan.get("partial_status")!="ready":
                continue
            # Persist intent BEFORE calling exchange. A crash or ambiguous
            # response cannot trigger another partial on the next run.
            plans[coin]={**original_plan,"partial_status":"attempted"}
            state["astronomer_plans"]=plans
            state["owned_coins"]=sorted(owned_coins)
            state["pyramid_state"]=pyramid_state
            save_state(state)
            result=execute_partial(info,exchange,trade,original_plan)
            if result.get("status")=="skipped":
                plans[coin]=original_plan  # preflight proves no submission
            else:
                plans[coin]=confirmed_partial(original_plan,result)
            state["astronomer_plans"]=plans
            save_state(state)
        else:
            result = execute_trade(info, exchange, trade, capital, max_positions)
        results.append(result)
        print(f"  {result['ticker']} {result['action']}: {result.get('status')}")

        if result.get("status") == "filled":
            coin = result["hl_coin"]
            if mode in {"liquidity_filter","astronomer"} and trade["action"] not in {"close","partial"}:
                filled_sweeps[f"{trade['hl_coin']}:{trade['side']}"] = evidence["sweep_time"]
            if result["action"] == "partial":
                # Preserve position ownership and existing runner controls.
                pass
            elif result["action"] == "close":
                if mode=="astronomer" and coin in plans:
                    # IOC closes can partially fill. Only clear ownership once
                    # the exchange confirms there is no remaining position.
                    try:
                        remaining=get_open_positions(info,address).get(coin)
                    except Exception:
                        remaining={"size":None}
                    if remaining:
                        plan=plans[coin]
                        try:
                            rem=float(remaining["size"])
                            if rem!=0 and (rem>0)==(plan["side"]=="long") and abs(rem)<plan["expected_qty"]:
                                plans[coin]={**plan,"expected_qty":abs(rem),"partial_status":"needs_review"}
                        except (ValueError,TypeError,KeyError): pass
                        print(f"  {coin} close fill left or may have left a remaining position")
                    else:
                        plans.pop(coin,None)
                        owned_coins.discard(coin)
                        pyramid_state.pop(coin,None)
                else:
                    owned_coins.discard(coin)
                    pyramid_state.pop(coin, None)
            elif result["action"].startswith("pyramid_"):
                pyramid_state[coin] = pyramid_state.get(coin, 0) + 1
            else:
                owned_coins.add(coin)
                pyramid_state[coin] = 0
                if mode=="astronomer":
                    try:
                        plans[coin]=plan_position(trade["side"],result["fill_price"],result["fill_size"],
                                                  evidence,get_size_decimals(info,coin))
                        print(f"  {coin} Astronomer plan: stop reference {plans[coin]['stop_reference']:.8g}, target {plans[coin]['first_target']:.8g}, partial status {plans[coin]['partial_status']}")
                    except (ValueError,KeyError,TypeError,ArithmeticError):
                        print(f"  {coin} actual fill has no valid Astronomer plan; baseline exits preserved")
            if mode=="astronomer":
                # Keep ownership and plan durable after each confirmed fill.
                state["owned_coins"]=sorted(owned_coins)
                state["pyramid_state"]=pyramid_state
                state["liquidity_filled_sweeps"]=filled_sweeps
                state["astronomer_plans"]=plans
                save_state(state)

    history = state.get("history", [])
    for r in results:
        history.append({
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
            **{k: v for k, v in r.items() if k != "raw"},
        })
    state["history"] = history[-500:]
    state["last_equity"] = equity
    state["last_run"] = dt.datetime.now(dt.timezone.utc).isoformat()
    state["owned_coins"] = sorted(owned_coins)
    state["pyramid_state"] = pyramid_state
    latest = get_open_positions(info, address)
    state["open_positions"] = {c: p for c, p in latest.items() if c in owned_coins}
    state["last_signals"] = signals
    if mode=="astronomer" or "astronomer_plans" in state:
        state["astronomer_plans"]={c:p for c,p in plans.items() if c in latest and c in owned_coins}
    if mode != "oscillator":
        state["last_liquidity_decisions"] = liquidity_decisions
        state["liquidity_filled_sweeps"] = filled_sweeps
        state["last_aggressive_signal_mode"] = mode
    elif "last_aggressive_signal_mode" in state:
        state["last_aggressive_signal_mode"] = mode
        state.pop("last_liquidity_decisions", None)
    save_state(state)

    summary = execution_summary(results, equity)
    if halted and previous_halt != today:
        try:
            _send_email([], "Aggressive exits only: " + state["halt_reason"])
        except Exception:
            print("Daily halt email delivery failed")
    if results:
        _send_email(results, summary)
        _send_telegram(results, summary)
    for result in results:
        if result.get("status") in ("error", "unknown", "skipped"):
            print(f"Execution detail: {result.get('ticker')} {result.get('status')}: {result.get('error', result.get('reason', ''))}")
    print("Done")
    if any(r.get("status") in ("error", "unknown") for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
