import pytest

from returnscope.desk_quota import evaluate_overtime, plan_overtime, ShiftBudgetLedger
from returnscope.desk_quota.overtime_plan import avoided_refund_cents, choose_tier, deduplicate
from returnscope.desk_quota.contracts import parse


def request(key, shop='南', risk=.75, amount=10000, **extra):
    return {'rma': key, 'original_shop': shop, 'category': '羽绒', 'reason': 'CALIBRATED',
            'score': risk, 'amount': amount, 'arrival': 102, 'priority': False,
            'seal': True, 'in_scope': True} | extra


def run(rows, **options):
    defaults = dict(base_capacity=1, seat_cost=300, budget=1000,
                    overtime_levels=[0, 1, 2], threshold=.5, max_per_shop=3)
    defaults.update(options)
    return plan_overtime([parse(row) for row in rows], **defaults)


def test_zero_overtime_tier_joins_comparison_and_wins_when_fee_eats_savings():
    # 基础席位 1 即可验完唯一高分件，加班没有新增派件，净减损必然低于零加班档。
    result = run([request('R1', risk=.9, amount=10000)], base_capacity=1)
    zero, one, two = result['tiers']
    assert zero['overtime_seats'] == 0 and zero['feasible']
    assert one['avoided_refund_cents'] == zero['avoided_refund_cents']
    assert one['net_saving_cents'] == zero['net_saving_cents'] - 300
    assert result['decision'] == 'REGULAR_STAFFED'
    assert result['chosen_overtime_seats'] == 0


def test_overtime_tier_wins_when_high_value_parcel_covers_seat_fee():
    rows = [request('R1', risk=.9, amount=10000), request('R2', risk=.8, amount=10000)]
    result = run(rows, base_capacity=1, seat_cost=300)
    zero, one, two = result['tiers']
    assert zero['assigned'] == 1 and one['assigned'] == 2
    assert one['avoided_refund_cents'] - zero['avoided_refund_cents'] == 8000
    assert one['net_saving_cents'] > zero['net_saving_cents']
    assert result['decision'] == 'OVERTIME_STAFFED'
    assert result['chosen_overtime_seats'] == 1


def test_queued_parcels_do_not_count_as_avoided_refund():
    # 门店上限 1：第二件同店包裹即使整体容量充足也因门店集中度排队。
    rows = [request('R1', shop='南', amount=4000, risk=.8),
            request('R2', shop='南', amount=9000, risk=.9),
            request('R3', shop='西', amount=9000, risk=.9)]
    result = run(rows, base_capacity=2, max_per_shop=1, overtime_levels=[0, 1])
    zero, one = result['tiers']
    assert zero['waiting'] == 1
    assert avoided_refund_cents(zero['plan']) == sum(
        row['review_reserved_cents'] for row in zero['plan'] if row['desk_slot'] is not None)
    # 加班档新增的容量也绕不开门店上限，排队件依旧不产生减损。
    assert one['avoided_refund_cents'] == zero['avoided_refund_cents']
    assert [row['reason'] for row in one['plan'] if row['state'] == '人工待处理'] == ['SHOP_CONCENTRATION']


def test_tight_budget_prioritizes_out_of_scope_parcels_first():
    rows = [request('R1', in_scope=False, amount=5000, risk=0),          # 强制人工验包，排最前
            request('R2', risk=.95, amount=99900),                       # 高分大额
            request('R3', risk=.9, amount=8000)]
    result = run(rows, base_capacity=1, overtime_levels=[0, 1, 2], seat_cost=300, budget=1000)
    zero = result['tiers'][0]
    assert zero['position_ids'] == ['南/R1']
    assert zero['out_of_scope_covered'] == 1
    assert zero['out_of_scope_complete'] is True
    # 范围外件在基础档已全部验完，后续加班席才流向高分大额件。
    assert result['tiers'][1]['position_ids'][:1] == ['南/R1']


def test_infeasible_tier_is_blocked_when_budget_cannot_cover_fee():
    rows = [request('R1', in_scope=False, amount=5000, risk=0),
            request('R2', in_scope=False, amount=6000, risk=0),
            request('R3', risk=.9, amount=9000)]
    result = run(rows, base_capacity=1, seat_cost=600, budget=500, overtime_levels=[0, 1, 2])
    zero, one, two = result['tiers']
    assert zero['within_budget'] and one['within_budget'] is False
    assert two['blockers'] == ['OVERTIME_BUDGET_EXCEEDED']
    assert zero['feasible'] is False
    assert one['feasible'] is False and two['feasible'] is False
    assert result['decision'] == 'MANUAL_ROSTER'
    assert result['chosen_overtime_seats'] is None


def test_manual_roster_when_out_of_scope_parcels_cannot_all_be_verified():
    # 即使预算无限，门店上限把同店第二件范围外件挡在队列里，仍转人工排班。
    rows = [request('R1', in_scope=False, amount=5000, risk=0),
            request('R2', in_scope=False, amount=6000, risk=0),
            request('R3', shop='西', risk=.9, amount=9000)]
    result = run(rows, base_capacity=3, max_per_shop=1, budget=100000,
                 overtime_levels=[0, 1, 2])
    assert all(tier['out_of_scope_complete'] is False for tier in result['tiers'])
    assert all(not tier['feasible'] for tier in result['tiers'])
    assert result['decision'] == 'MANUAL_ROSTER'


def test_tier_with_highest_net_saving_after_fee_is_chosen():
    rows = [request('R1', risk=.9, amount=10000),
            request('R2', risk=.9, amount=10000),
            request('R3', risk=.1, amount=10000)]   # 低于阈值，放行不占席
    result = run(rows, base_capacity=1, seat_cost=9500, budget=100000,
                 overtime_levels=[0, 1, 2])
    zero, one, two = result['tiers']
    # 加一档多避免 9000 退款但加班费 9500，净减损反而更低。
    assert one['avoided_refund_cents'] - zero['avoided_refund_cents'] == 9000
    assert one['net_saving_cents'] < zero['net_saving_cents']
    assert two['net_saving_cents'] == one['net_saving_cents'] - 9500
    assert result['chosen_overtime_seats'] == 0


def test_tie_on_net_saving_prefers_fewer_overtime_seats():
    rows = [request('R1', risk=.9, amount=10000)]
    result = run(rows, base_capacity=2, seat_cost=0, overtime_levels=[0, 1])
    assert result['tiers'][0]['net_saving_cents'] == result['tiers'][1]['net_saving_cents']
    assert choose_tier(result['tiers'])['overtime_seats'] == 0
    assert result['decision'] == 'REGULAR_STAFFED'


def test_rerun_same_shift_does_not_double_occupy_budget():
    rows = [request('R1', risk=.9, amount=10000), request('R2', risk=.8, amount=10000)]
    ledger = ShiftBudgetLedger()
    first = evaluate_overtime(rows, shift_id='shift-A', budget_cents=1000, ledger=ledger,
                              base_capacity=1, seat_cost=300, overtime_levels=[0, 1])
    assert first['decision'] == 'OVERTIME_STAFFED'
    assert first['occupied_cents'] == 300 and first['reused_reservation'] is False
    second = evaluate_overtime(rows, shift_id='shift-A', budget_cents=1000, ledger=ledger,
                               base_capacity=1, seat_cost=300, overtime_levels=[0, 1])
    assert second['reused_reservation'] is True
    assert second['occupied_cents'] == 300
    assert ledger.occupied('shift-A') == 300
    # 别的班次独立占用预算。
    other = evaluate_overtime(rows, shift_id='shift-B', budget_cents=1000, ledger=ledger,
                              base_capacity=1, seat_cost=300, overtime_levels=[0, 1])
    assert other['reused_reservation'] is False
    assert ledger.occupied('shift-B') == 300


def test_changed_parameters_replace_reservation_instead_of_accumulating():
    rows = [request('R1', risk=.9, amount=10000), request('R2', risk=.8, amount=10000)]
    ledger = ShiftBudgetLedger()
    evaluate_overtime(rows, shift_id='shift-A', budget_cents=1000, ledger=ledger,
                      base_capacity=1, seat_cost=300, overtime_levels=[0, 1])
    assert ledger.occupied('shift-A') == 300
    adjusted = evaluate_overtime(rows, shift_id='shift-A', budget_cents=1000, ledger=ledger,
                                 base_capacity=2, seat_cost=300, overtime_levels=[0, 1])
    assert adjusted['reused_reservation'] is False
    assert adjusted['chosen_overtime_seats'] == 0
    assert ledger.occupied('shift-A') == 0


def test_manual_roster_reserves_zero_budget():
    rows = [request('R1', in_scope=False, amount=5000, risk=0),
            request('R2', in_scope=False, amount=6000, risk=0)]
    ledger = ShiftBudgetLedger()
    outcome = evaluate_overtime(rows, shift_id='shift-A', budget_cents=100, ledger=ledger,
                                base_capacity=1, seat_cost=300, overtime_levels=[0])
    assert outcome['decision'] == 'MANUAL_ROSTER'
    assert outcome['occupied_cents'] == 0
    assert ledger.remaining('shift-A', 100) == 100


def test_invalid_settings_raise_before_dispatch():
    for options in (
        {'base_capacity': 0},
        {'seat_cost': -1},
        {'budget': -1},
        {'threshold': 1},
        {'max_per_shop': 0},
        {'overtime_levels': []},
        {'overtime_levels': [-1]},
    ):
        with pytest.raises(ValueError, match='INVALID_OVERTIME'):
            run([request('R1')], **options)


def test_contradictory_duplicate_requests_are_rejected():
    duplicate = request('R1')
    with pytest.raises(ValueError, match='CONFLICTING_OVERTIME_REQUEST'):
        deduplicate([parse(duplicate), parse(duplicate | {'amount': 88})])
    # 完全等价的重复授权归并为一件。
    assert len(deduplicate([parse(duplicate), parse(duplicate)])) == 1


def test_row_level_errors_are_quarantined_without_blocking_trial():
    ledger = ShiftBudgetLedger()
    bad = request('R-bad') | {'amount': 0}
    outcome = evaluate_overtime([request('R1'), bad], shift_id='shift-A', budget_cents=1000,
                                ledger=ledger, base_capacity=1, seat_cost=300,
                                overtime_levels=[0])
    assert outcome['accepted_count'] == 1 and outcome['rejected_count'] == 1
    assert outcome['errors'][0]['code'] == 'OUT_OF_RANGE'
    assert outcome['tiers'][0]['assigned'] == 1


def test_empty_counter_stays_regular_with_zero_seats_and_no_reservation():
    ledger = ShiftBudgetLedger()
    outcome = evaluate_overtime([], shift_id='empty', budget_cents=500, ledger=ledger,
                                base_capacity=3, seat_cost=300, overtime_levels=[0, 1])
    assert outcome['decision'] == 'REGULAR_STAFFED'
    assert outcome['chosen_overtime_seats'] == 0
    assert outcome['occupied_cents'] == 0
    assert all(tier['assigned'] == 0 and tier['avoided_refund_cents'] == 0
               for tier in outcome['tiers'])


def test_grid_without_zero_overtime_level_is_rejected():
    with pytest.raises(ValueError, match='INVALID_OVERTIME_GRID'):
        plan_overtime([parse(request('R1'))], base_capacity=1, seat_cost=300, budget=1000,
                      overtime_levels=[1, 2])


def test_zero_seat_cost_never_blocks_on_budget_but_still_obeys_shop_cap():
    rows = [request('R1', in_scope=False, amount=5000, risk=0),
            request('R2', risk=.9, amount=9000)]
    result = run(rows, base_capacity=1, seat_cost=0, budget=0, overtime_levels=[0, 1])
    assert all(tier['within_budget'] for tier in result['tiers'])
    assert result['decision'] == 'OVERTIME_STAFFED'
    assert result['chosen_overtime_seats'] == 1


def test_each_shift_keeps_its_own_budget_ledger():
    rows = [request('R1', risk=.9, amount=10000), request('R2', risk=.8, amount=10000)]
    ledger = ShiftBudgetLedger()
    evaluate_overtime(rows, shift_id='morning', budget_cents=600, ledger=ledger,
                      base_capacity=1, seat_cost=300, overtime_levels=[0, 1, 2])
    evaluate_overtime(rows, shift_id='evening', budget_cents=600, ledger=ledger,
                      base_capacity=1, seat_cost=300, overtime_levels=[0, 1, 2])
    assert ledger.occupied('morning') == 300
    assert ledger.occupied('evening') == 300
    assert ledger.remaining('morning', 600) == 300
    assert ledger.reservation('night') is None


def test_invalid_shift_id_is_rejected():
    ledger = ShiftBudgetLedger()
    for shift_id in ('', '   ', 123):
        with pytest.raises(ValueError, match='INVALID_SHIFT_ID'):
            evaluate_overtime([], shift_id=shift_id, budget_cents=100, ledger=ledger)
