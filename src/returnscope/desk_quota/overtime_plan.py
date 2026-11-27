"""复核加班席位试算。

各档在同一批评分与原门店上限下扩大容量试派；只有真正派到复核位的包裹
才计入预计少赔，容量或门店集中度不足而排队的包裹不产生减损。
"""

from __future__ import annotations

from collections import Counter

from .algorithm import calculate
from .contracts import ReviewCandidate, parse


def _as_candidate(row) -> ReviewCandidate:
    if isinstance(row, ReviewCandidate):
        return row
    return parse(row)


def _validate_options(base_capacity, seat_cost, budget, threshold, max_per_shop, levels):
    if type(base_capacity) is not int or base_capacity < 1:
        raise ValueError('INVALID_OVERTIME_BASE_CAPACITY')
    if type(seat_cost) is not int or seat_cost < 0:
        raise ValueError('INVALID_OVERTIME_SEAT_COST')
    if type(budget) is not int or budget < 0:
        raise ValueError('INVALID_OVERTIME_BUDGET')
    if not 0 < threshold < 1:
        raise ValueError('INVALID_OVERTIME_DISPATCH_RULES')
    if type(max_per_shop) is not int or max_per_shop < 1:
        raise ValueError('INVALID_OVERTIME_DISPATCH_RULES')
    grid = sorted(set(levels))
    if not grid or any(type(seats) is not int or seats < 0 for seats in grid):
        raise ValueError('INVALID_OVERTIME_GRID')
    if grid[0] != 0:
        raise ValueError('INVALID_OVERTIME_GRID')
    return grid


def deduplicate(records) -> list[ReviewCandidate]:
    unique: dict[tuple[str, str], ReviewCandidate] = {}
    for raw in records:
        row = _as_candidate(raw)
        key = row.original_shop, row.rma
        if key in unique and unique[key] != row:
            raise ValueError(f'CONFLICTING_OVERTIME_REQUEST:{key}')
        unique[key] = row
    return list(unique.values())


def _assigned_rows(plan: list[dict]) -> list[dict]:
    return [row for row in plan if row['desk_slot'] is not None]


def avoided_refund_cents(plan: list[dict]) -> int:
    """实际派中复核位的包裹预计少赔金额；排队件与放行件不计。"""
    return sum(row['review_reserved_cents'] for row in _assigned_rows(plan))


def evaluate_tier(records, seats, *, base_capacity, seat_cost, budget, threshold=.64, max_per_shop=3):
    """单档试派：容量 = 基础席位 + 加班席位，沿用同批评分与门店上限。"""
    if type(seats) is not int or seats < 0:
        raise ValueError('INVALID_OVERTIME_SEATS')
    plan = calculate(
        records,
        capacity=base_capacity + seats,
        threshold=threshold,
        max_per_shop=max_per_shop,
    )
    assigned = _assigned_rows(plan)
    waiting = [row for row in plan if row['state'] == '人工待处理']
    out_of_scope_total = sum(1 for row in records if not row.in_scope)
    out_of_scope_covered = sum(1 for row in assigned if not row['in_scope'])
    overtime_fee = seats * seat_cost
    avoided = avoided_refund_cents(plan)
    shop_load = Counter(row['original_shop'] for row in assigned)
    return {
        'overtime_seats': seats,
        'capacity': base_capacity + seats,
        'overtime_fee_cents': overtime_fee,
        'within_budget': overtime_fee <= budget,
        'assigned': len(assigned),
        'waiting': len(waiting),
        'out_of_scope_total': out_of_scope_total,
        'out_of_scope_covered': out_of_scope_covered,
        'out_of_scope_complete': out_of_scope_covered == out_of_scope_total,
        'avoided_refund_cents': avoided,
        'net_saving_cents': avoided - overtime_fee,
        'load_by_shop': dict(sorted(shop_load.items())),
        'position_ids': [f"{row['original_shop']}/{row['rma']}" for row in assigned],
        'plan': plan,
    }


def blockers(tier):
    causes = []
    if not tier['within_budget']:
        causes.append('OVERTIME_BUDGET_EXCEEDED')
    if not tier['out_of_scope_complete']:
        causes.append('OUT_OF_SCOPE_NOT_VERIFIED')
    return causes


def choose_tier(tiers):
    """可行档中选净减损最高者；零加班档参与比较，平手取加班席位更少的档。"""
    feasible = [tier for tier in tiers if tier['feasible']]
    if not feasible:
        return None
    return max(feasible, key=lambda tier: (tier['net_saving_cents'], -tier['overtime_seats']))


def plan_overtime(records, *, base_capacity=9, seat_cost=250, budget=1000,
                  overtime_levels=(0, 1, 2, 3), threshold=.64, max_per_shop=3):
    """对每个加班档位试派，返回各档指标与最划算的可行档；无可行档则转人工排班。"""
    levels = _validate_options(base_capacity, seat_cost, budget, threshold, max_per_shop, overtime_levels)
    unique = deduplicate(records)
    tiers = []
    for seats in levels:
        tier = evaluate_tier(
            unique, seats,
            base_capacity=base_capacity, seat_cost=seat_cost, budget=budget,
            threshold=threshold, max_per_shop=max_per_shop,
        )
        tier['feasible'] = tier['within_budget'] and tier['out_of_scope_complete']
        tier['blockers'] = blockers(tier)
        tiers.append(tier)
    chosen = choose_tier(tiers)
    if chosen is None:
        decision, chosen_seats = 'MANUAL_ROSTER', None
    else:
        decision = 'OVERTIME_STAFFED' if chosen['overtime_seats'] > 0 else 'REGULAR_STAFFED'
        chosen_seats = chosen['overtime_seats']
    return {
        'decision': decision,
        'chosen_overtime_seats': chosen_seats,
        'base_capacity': base_capacity,
        'budget_cents': budget,
        'overtime_seat_cost_cents': seat_cost,
        'threshold': threshold,
        'max_per_shop': max_per_shop,
        'tiers': tiers,
    }
