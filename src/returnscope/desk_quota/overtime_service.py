"""加班席位试算服务：行级契约校验与班次预算台账。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from threading import Lock
from typing import Any

from .contracts import InvalidRow, ReviewCandidate, parse
from .overtime_plan import plan_overtime


@dataclass(frozen=True, slots=True)
class OvertimeRejection:
    line: int
    field: str
    code: str


@dataclass(frozen=True, slots=True)
class ShiftReservation:
    shift_id: str
    occupied_cents: int
    chosen_overtime_seats: int | None
    decision: str
    fingerprint: str


class ShiftBudgetLedger:
    """按班次登记预算占用；同一班重跑复用既有占用，不重复扣减预算。"""

    def __init__(self):
        self._reservations: dict[str, ShiftReservation] = {}
        self._lock = Lock()

    def occupied(self, shift_id: str) -> int:
        with self._lock:
            reservation = self._reservations.get(shift_id)
            return reservation.occupied_cents if reservation else 0

    def remaining(self, shift_id: str, budget_cents: int) -> int:
        return budget_cents - self.occupied(shift_id)

    def reservation(self, shift_id: str) -> ShiftReservation | None:
        with self._lock:
            return self._reservations.get(shift_id)

    def reserve(self, shift_id: str, occupied_cents: int, chosen_overtime_seats,
                decision: str, fingerprint: str) -> ShiftReservation:
        if type(occupied_cents) is not int or occupied_cents < 0:
            raise ValueError('INVALID_RESERVATION_AMOUNT')
        with self._lock:
            previous = self._reservations.get(shift_id)
            if previous is not None and previous.fingerprint == fingerprint:
                return previous
            reservation = ShiftReservation(
                shift_id=shift_id,
                occupied_cents=occupied_cents,
                chosen_overtime_seats=chosen_overtime_seats,
                decision=decision,
                fingerprint=fingerprint,
            )
            self._reservations[shift_id] = reservation
            return reservation

    def reset(self) -> None:
        with self._lock:
            self._reservations.clear()


def _fingerprint(rows: tuple[ReviewCandidate, ...], options: dict) -> str:
    payload = repr((rows, sorted(options.items())))
    return f'{len(payload):x}:{hash(payload):x}'


def evaluate_overtime(rows: Iterable[Mapping[str, Any]], *, shift_id: str, budget_cents: int,
                      ledger: ShiftBudgetLedger, **options) -> dict:
    """试算本班加班席位并通过台账保证重跑幂等。

    重跑同一班（相同输入与参数）直接复用既有占用；参数变化时以新试算结果
    替换旧占用，台账始终只保留本班的一次预算占用。
    """
    if not isinstance(shift_id, str) or not shift_id.strip() or len(shift_id.strip()) > 80:
        raise ValueError('INVALID_SHIFT_ID')
    accepted: list[ReviewCandidate] = []
    rejected: list[OvertimeRejection] = []
    for line, raw in enumerate(rows, 1):
        try:
            accepted.append(parse(raw))
        except InvalidRow as issue:
            rejected.append(OvertimeRejection(line, issue.field, issue.code))

    trial_options = options | {'budget': budget_cents}
    fingerprint = _fingerprint(tuple(accepted), trial_options)
    previous = ledger.reservation(shift_id)
    reused = previous is not None and previous.fingerprint == fingerprint

    outcome = plan_overtime(accepted, **trial_options)
    chosen = next((tier for tier in outcome['tiers']
                   if tier['overtime_seats'] == outcome['chosen_overtime_seats']), None)
    occupied = chosen['overtime_fee_cents'] if chosen is not None else 0
    reservation = ledger.reserve(
        shift_id, occupied, outcome['chosen_overtime_seats'], outcome['decision'], fingerprint,
    )
    return {
        'shift_id': shift_id,
        'decision': outcome['decision'],
        'chosen_overtime_seats': outcome['chosen_overtime_seats'],
        'reused_reservation': reused,
        'budget_cents': budget_cents,
        'occupied_cents': reservation.occupied_cents,
        'remaining_budget_cents': budget_cents - reservation.occupied_cents,
        'tiers': outcome['tiers'],
        'accepted_count': len(accepted),
        'rejected_count': len(rejected),
        'errors': [asdict(error) for error in rejected],
    }
