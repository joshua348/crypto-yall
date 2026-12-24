"""Astronomer-inspired planning and position-specific management.

Pure functions only: execution and reconciliation are kept in the existing
executor. Stop references are sampled by the scheduled executor, not resting
exchange stop orders; modeled risk is not a maximum possible loss.
"""
from decimal import Decimal, ROUND_UP, ROUND_DOWN
import math

MIN_NOTIONAL_USD = Decimal("10")  # conservative floor; venue may require more
STOP_BUFFER_PCT = 0.001        # independent structural invalidation assumption
FEE_RATE = 0.001               # 10 bps per fill estimate; not an account fee quote
TARGET_SLIPPAGE = 0.01         # intended IOC tolerance, not a fill guarantee
STOP_SLIPPAGE = 0.05           # existing market-close SDK tolerance assumption


def finite(value, *, positive=False):
    try:
        if isinstance(value, bool): raise ValueError
        x=float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("invalid number") from None
    if not math.isfinite(x) or (positive and x<=0): raise ValueError("invalid number")
    return x


def structural_reference(side, evidence):
    if side not in {"long","short"}: raise ValueError("invalid side")
    bound=finite(evidence["sweep_invalidation_price"],positive=True)
    return bound*(1-STOP_BUFFER_PCT if side=="long" else 1+STOP_BUFFER_PCT)


def plan_position(side, entry, quantity, evidence, digits):
    """Calculate one fixed plan from actual entry/fill or an indicative entry.

    At rR, the author's gross partial formula is 1/(1+r). The cost-aware
    version estimates net target gain G and estimated stop loss L per unit,
    including assumed entry/exit fees and exit slippage: p=L/(L+G).
    Only a confirmed fill earns any realized return. No funding/gap guarantee.
    """
    entry=finite(entry,positive=True); quantity=finite(quantity,positive=True)
    if side not in {"long","short"} or isinstance(digits,bool) or not isinstance(digits,int) or not 0<=digits<=8:
        raise ValueError("invalid side or precision")
    sign=1 if side=="long" else -1
    stop=structural_reference(side,evidence)
    target=finite(evidence["opposing_cluster_price"],positive=True)
    risk=sign*(entry-stop); reward=sign*(target-entry)
    if risk<=0 or reward<=0: raise ValueError("invalid structural stop or target")
    gross_r=reward/risk
    estimated_target_fill=target*(1-sign*TARGET_SLIPPAGE)
    estimated_stop_fill=stop*(1-sign*STOP_SLIPPAGE)
    gross_gain=sign*(estimated_target_fill-entry)
    gross_loss=sign*(entry-estimated_stop_fill)
    gain=gross_gain-FEE_RATE*(entry+estimated_target_fill)
    loss=gross_loss+FEE_RATE*(entry+estimated_stop_fill)
    gross_fraction=1/(1+gross_r)
    # An unprofitable target after estimated costs permits no partial order.
    cost_fraction=loss/(loss+gain) if gain>0 and loss>0 else None
    partial_qty=None
    if cost_fraction is not None:
        quantum=Decimal(1).scaleb(-digits)
        total=Decimal(str(quantity)).quantize(quantum,rounding=ROUND_DOWN)
        partial=(total*Decimal(str(cost_fraction))).quantize(quantum,rounding=ROUND_UP)
        if 0<partial<total and partial*Decimal(str(estimated_target_fill))>=MIN_NOTIONAL_USD and (
            total-partial)*Decimal(str(estimated_stop_fill))>=MIN_NOTIONAL_USD:
            partial_qty=float(partial)
    return {"side":side,"entry":entry,"original_qty":quantity,"expected_qty":quantity,
            "stop_reference":stop,"first_target":target,"gross_reward_risk":gross_r,
            "gross_partial_fraction":gross_fraction,"cost_adjusted_fraction":cost_fraction,
            "partial_qty":partial_qty,"partial_status":"ready" if partial_qty is not None else "not_executable",
            "sweep_time":evidence["sweep_time"],"fee_rate_assumption":FEE_RATE,
            "estimated_stop_slippage":STOP_SLIPPAGE,"estimated_target_slippage":TARGET_SLIPPAGE,
            "modeled_total_loss_usd":quantity*loss,
            "note":"Scheduled stop reference; no native stop order or guaranteed fill."}


def matches_position(plan, pos):
    """Conservative identity check; do not manage manually resized/reversed positions."""
    try:
        size=finite(pos["size"])
        entry=finite(pos["entry_px"],positive=True)
        return size!=0 and (size>0)==(plan["side"]=="long") and math.isclose(
            abs(size),finite(plan["expected_qty"],positive=True),rel_tol=1e-6,abs_tol=1e-10
        ) and math.isclose(entry,finite(plan["entry"],positive=True),rel_tol=0.001,abs_tol=1e-8)
    except (KeyError,TypeError,ValueError): return False


def next_action(plan, pos, price):
    if not matches_position(plan,pos): return "mismatch"
    price=finite(price,positive=True)
    sign=1 if plan["side"]=="long" else -1
    if sign*(price-finite(plan["stop_reference"],positive=True))<=0:
        return "close"
    if plan.get("partial_status")=="ready" and plan.get("partial_qty") is not None and sign*(
            price-finite(plan["first_target"],positive=True))>=0:
        return "partial"
    return "hold"


def confirmed_partial(plan, result):
    """A confirmed reduction is the only source of partial credit.
    
    An attempted/uncertain partial is never silently retried. Any remainder
    stays on the modeled stop and ordinary oscillator exit logic.
    """
    if result.get("status")!="filled":
        return {**plan,"partial_status":"needs_review"}
    try:
        qty=finite(result["fill_size"],positive=True); px=finite(result["fill_price"],positive=True)
        requested=finite(plan["partial_qty"],positive=True)
        remaining=finite(plan["expected_qty"],positive=True)-qty
        if qty>requested+1e-9 or remaining<=0: raise ValueError("unexpected fill size")
        sign=1 if plan["side"]=="long" else -1
        net=qty*(sign*(px-plan["entry"])-FEE_RATE*(px+plan["entry"]))
        return {**plan,"expected_qty":remaining,"partial_fill_qty":qty,"partial_fill_price":px,
                "estimated_realized_net_usd":net,"partial_status":"filled" if math.isclose(qty,requested,rel_tol=1e-6,abs_tol=1e-9) else "partial_fill"}
    except (KeyError,TypeError,ValueError): return {**plan,"partial_status":"needs_review"}
