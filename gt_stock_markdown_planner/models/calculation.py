"""Side-effect-free financial and quant-age helpers, reusable by later phases."""
import math
from decimal import Decimal
from datetime import timezone
from odoo.tools import float_round

SUMMARY = {'total_inventory_cost': 'inventory_cost_value', 'total_original_retail_value': 'original_stock_retail_value',
    'total_estimated_clearance_revenue': 'estimated_clearance_revenue', 'total_estimated_gross_profit': 'estimated_gross_profit',
    'total_estimated_markdown_value': 'estimated_markdown_value'}


def financial_summary(totals, rounding=None):
    """Shared ratios. Preserve the approval engine's exact operation order."""
    retail, cost, revenue, profit = (totals[k] for k in (
        'total_original_retail_value','total_inventory_cost','total_estimated_clearance_revenue','total_estimated_gross_profit'))
    original = retail-cost
    reduction = original-profit
    result = dict(totals, original_profit=float_round(original,precision_rounding=rounding) if rounding else original,
        original_margin=original/retail*100 if retail else 0,
        proposed_margin=profit/revenue*100 if revenue else 0,
        profit_reduction=float_round(reduction,precision_rounding=rounding) if rounding else reduction)
    result['margin_reduction']=result['original_margin']-result['proposed_margin']
    return result


def summarize_financial_lines(rows, rounding):
    """Use the captured campaign increment, including for historical slices."""
    rows=list(rows)
    totals={target:float_round(sum(row[source] for row in rows),precision_rounding=rounding) if rounding else 0
            for target,source in SUMMARY.items()}
    return financial_summary(totals,rounding)


def combine_financial_summaries(summaries):
    """Sum already rounded campaign planning amounts without binary sum drift."""
    summaries=list(summaries)
    totals={key:float(sum((Decimal(str(summary[key])) for summary in summaries),Decimal(0))) for key in SUMMARY}
    return financial_summary(totals)

STATUSES = [
    ('inventory', 'Inventory Inconsistency'), ('unknown_age', 'Unknown Stock Age'),
    ('quantity', 'Insufficient Available Stock'), ('missing_policy', 'Missing Policy'),
    ('pricing', 'Unsupported Pricing Configuration'), ('cost', 'Missing or Invalid Cost'),
    ('price', 'Invalid Selling Price'), ('input', 'Invalid Calculation Input'),
    ('baseline', 'Insufficient Baseline Margin'), ('margin', 'Margin Violation'),
    ('no_markdown', 'No Markdown Required'), ('eligible', 'Eligible'),
]
BUCKETS = ('0_30', '31_60', '61_90', '91_180', '181_365', '366_plus', 'unknown')


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def age_days(incoming, timestamp):
    """UTC elapsed whole days, never a local calendar-date subtraction."""
    if not incoming:
        return None
    def utc(value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    try:
        delta = (utc(timestamp) - utc(incoming)).total_seconds()
        return int(delta // 86400) if delta >= 0 else None
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def bucket(age):
    if age is None:
        return 'unknown'
    return next((name for end, name in zip((30, 60, 90, 180, 365), BUCKETS) if age <= end), '366_plus')


def financial(price, cost, discount, margin, quantity, currency):
    """Unit price HALF-UP, positive floor UP; each extended amount rounded once."""
    values, errors = {}, {}
    if not finite(cost) or cost <= 0:
        errors['cost'] = 'Estimated current product cost must be finite and positive.'
    if not finite(price) or price <= 0:
        errors['price'] = 'Normal tax-exclusive price must be finite and positive.'
    if not finite(quantity) or quantity <= 0:
        errors['quantity'] = 'No eligible aging quantity.'
    if any(not finite(x) or not 0 <= x < 100 for x in (discount, margin)):
        errors['input'] = 'Discount and minimum gross margin must be finite, at least zero and below 100%.'
    if errors:
        return values, errors
    raw_price = price * (1 - discount / 100)
    raw_floor = cost / (1 - margin / 100)
    # Finite inputs can still overflow intermediate/extended calculations.
    if not finite(raw_floor) or not finite(currency.rounding) or currency.rounding <= 0 or any(
            not finite(v) for v in (cost * quantity, price * quantity, raw_price / currency.rounding,
                                    raw_floor / currency.rounding)):
        return {}, {'input': 'Calculation exceeds the supported finite monetary range.'}
    proposed = currency.round(raw_price)
    floor = float_round(raw_floor, precision_rounding=currency.rounding, rounding_method='UP')
    original_margin = (price - cost) / price * 100
    proposed_margin = (proposed - cost) / proposed * 100 if proposed > 0 else 0
    values.update(
        proposed_unit_price=proposed, minimum_allowed_price=floor,
        maximum_allowed_discount_pct=max(0, (1 - floor / price) * 100),
        original_gross_margin_pct=original_margin, proposed_gross_margin_pct=proposed_margin,
        inventory_cost_value=currency.round(cost * quantity),
        original_stock_retail_value=currency.round(price * quantity),
        estimated_clearance_revenue=currency.round(proposed * quantity),
        estimated_gross_profit=currency.round((proposed - cost) * quantity),
        estimated_markdown_value=currency.round((price - proposed) * quantity),
        estimated_margin_reduction=original_margin - proposed_margin,
    )
    # Raw comparison is deliberate: currency.compare_amounts could hide a sub-increment violation.
    if price < floor:
        errors['baseline'] = 'Normal price is below the minimum gross margin floor; no discount is available.'
    if proposed <= 0 or (discount > 0 and proposed >= price):
        errors['price'] = 'Rounded markdown price must be positive and lower than normal price.'
    if proposed < floor:
        errors['margin'] = 'Rounded proposed price is below the safely rounded minimum gross margin floor.'
    if discount == 0:
        errors['no_markdown'] = 'Zero discount: no markdown required.'
    return values, errors
