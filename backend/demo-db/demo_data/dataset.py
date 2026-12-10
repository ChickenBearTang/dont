"""시뮬레이션한 가상 사용자에서 재무 모델 학습·평가용 데이터셋을 만든다.

한 행 = "가상 사용자 u 가 날짜 t 에 가격 p 짜리 물건을 사도 되는지 물었다".

입력(모델이 보는 원본 7개)은 운영에서 Spring 이 그날 보냈을 값과 같은 식으로 계산한다.
    current_balance              = 모든 계좌 잔액 합          (FinanceProfileService.sumBalanceByUserId)
    emergency_fund_balance       = 세이브박스 잔액 합          (sumBalanceByUserIdAndRole SAVE_BOX)
    savebox_balance              = 저축 설정의 세이브박스 잔액 (PrXaiContextService.resolveSaveboxBalance)
    expected_card_payment_amount = 이번 달 1일~t 카드 사용액   (sumAmountByUserIdAndDateRange)
    days_until_card_due          = 다음 카드 결제일까지 일수, 카드 없으면 14
    monthly_spending_30d         = t-29~t 카드 사용액. 0 이면 Spring 이 보내지 않고 AI 가 기본값 800,000 을 쓴다
    product_price                = p
  추가 열(모델 입력 아님): 소득·고정지출 추정값(MonthlyBudgetBasisEstimator 와 같은 규칙).

라벨(finance_risk_bucket)은 t 이후를 실제로 진행해 본 결과다. 구매를 카드 거래로 넣고(카드가 없으면 계좌에서
바로 출금) 그 카드대금이 빠져나간 뒤 3일까지 하루씩 돈을 움직인다.
    high   : 세이브박스까지 다 꺼내도 내야 할 돈을 못 냈다 (월세·공과금·카드대금 연체)
    medium : 낼 수는 있었지만 이 구매 때문에 세이브박스를 깼거나, 이 구매 때문에 연결계좌 잔액이 완충선
             (소득의 10%, 최소 10만 원) 아래로 내려갔다
    low    : 그 밖
모델은 앞으로의 돈 흐름(다음 카드대금 크기, 월세·월급 날짜, 갑작스런 지출)을 볼 수 없으므로, 입력만 보는
손 규칙과 달리 이 라벨은 입력으로 완전히 정해지지 않는다. 그래도 가짜 사람의 가짜 결과다.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, timedelta
import io
import math
import random
from typing import Iterable, Sequence

from .finance import _add_months, _month_start, _round
from .population import (
    DECISION_MIN_HISTORY_DAYS,
    PopUser,
    Simulated,
    _set_bills,
    bill_date_for,
    run_days,
)

LABEL_SOURCE = "simulated_outcome"
SPENDING_DEFAULT = 800_000  # AI 입력 계약의 monthly_spending_30d 기본값 (xai/input_contract.py)
DUE_DEFAULT = 14  # 카드가 없을 때 FinanceProfileService 의 기본값
PRICE_BOUNDS = (10_000, 3_000_000)
INTERNAL_PREFIXES = ("(자동저축)", "(수동저축)", "(세이브박스)", "(이월)")
INVESTMENT_KEYWORDS = ("적금", "투자", "펀드", "주식", "연금")

COLUMNS = (
    "user_key", "persona", "decision_date", "as_of", "label_source",
    "current_balance", "emergency_fund_balance", "savebox_balance", "expected_card_payment_amount",
    "days_until_card_due", "monthly_spending_30d", "product_price",
    "spending_defaulted", "estimated_income", "estimated_fixed_expense",
    "finance_risk_bucket", "shortfall_amount", "extra_savebox_draw", "min_primary_after", "cushion",
)


# ------------------------------------------------------------------ Spring 과 같은 계산

def days_until_card_due(user: PopUser, today: date) -> int:
    """FinanceProfileService.computeDaysUntilDue (withdrawal_date 가 일(day) 숫자인 경우)."""
    if not user.has_card:
        return DUE_DEFAULT
    day = max(1, min(user.card_day, 28))
    candidate = today.replace(day=day)
    if candidate < today:
        nxt = _add_months(_month_start(today), 1)
        candidate = nxt.replace(day=day)
    return (candidate - today).days


def _is_internal(summary: str | None, counter: str | None, own_accounts: set[str]) -> bool:
    if counter is not None and counter in own_accounts:
        return True
    text = (summary or "").strip()
    return any(text.startswith(p) for p in INTERNAL_PREFIXES)


def _counts_as_fixed(summary: str | None, memo: str | None, internal: bool) -> bool:
    if (summary or "").strip().startswith("(자동저축)"):
        return True
    text = f"{summary or ''} {memo or ''}"
    if internal or ("카드" in text and "대금" in text) or any(k in text for k in INVESTMENT_KEYWORDS):
        return False
    return True


def _median(values: list[int]) -> int:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) // 2


def estimate_budget_basis(sim: Simulated, today: date) -> tuple[int, int] | None:
    """MonthlyBudgetBasisEstimator + FinanceBudgetBasisService (연결계좌 거래, 직전 완전한 3개월의 중앙값)."""
    user = sim.user
    own = {user.primary_account_no, user.savebox_account_no}
    current = _month_start(today)
    incomes, fixeds = [], []
    for back in range(1, 4):
        month = _add_months(current, -back)
        nxt = _add_months(month, 1)
        income = fixed = 0
        for r in sim.baseline.rows:
            if r.account != "P" or not (month <= r.on < nxt) or r.signed == 0:
                continue
            internal = _is_internal(r.summary, r.counter, own)
            if r.signed > 0:
                if not internal:
                    income += r.signed
            elif _counts_as_fixed(r.summary, r.memo, internal):
                fixed += -r.signed
        if income > 0:
            incomes.append(income)
            fixeds.append(fixed)
    if not incomes:
        return None
    return _median(incomes), _median(fixeds)


@dataclass
class CardIndex:
    """날짜별 카드 사용액 누적합 (구간 합을 빠르게)."""

    start: date
    prefix: list[int]

    @classmethod
    def build(cls, sim: Simulated) -> "CardIndex":
        days = (sim.plan.end - sim.plan.start).days + 1
        daily = [0] * days
        for t in sim.plan.card_tx:
            daily[(t.on - sim.plan.start).days] += t.amount
        prefix = [0]
        for v in daily:
            prefix.append(prefix[-1] + v)
        return cls(sim.plan.start, prefix)

    def total(self, first: date, last: date) -> int:
        a = max(0, (first - self.start).days)
        b = (last - self.start).days + 1
        return self.prefix[b] - self.prefix[a] if b > a else 0


def spring_inputs(sim: Simulated, cards: CardIndex, today: date, price: int) -> dict[str, object]:
    p, s = sim.baseline.eod[today]
    spent_30d = cards.total(today - timedelta(days=29), today)
    basis = estimate_budget_basis(sim, today)
    return {
        "current_balance": p + s,
        "emergency_fund_balance": s,
        "savebox_balance": s,
        "expected_card_payment_amount": cards.total(_month_start(today), today),
        "days_until_card_due": days_until_card_due(sim.user, today),
        "monthly_spending_30d": spent_30d if spent_30d > 0 else SPENDING_DEFAULT,
        "product_price": price,
        "spending_defaulted": spent_30d <= 0,
        "estimated_income": basis[0] if basis else None,
        "estimated_fixed_expense": basis[1] if basis else None,
    }


# ------------------------------------------------------------------ 결과 라벨

@dataclass(frozen=True)
class Outcome:
    label: str
    shortfall: int
    extra_draw: int
    min_primary: int


def purchase_outcome(sim: Simulated, today: date, price: int) -> Outcome:
    user, plan = sim.user, sim.plan
    p, s = sim.baseline.eod[today]
    first = today + timedelta(days=1)
    if user.has_card:
        last = bill_date_for(user, today) + timedelta(days=3)
        bills_with = _set_bills(plan, extra={today: price})
        with_purchase = run_days(plan, first, last, p, s, bills=bills_with)
    else:
        last = today + timedelta(days=30)
        with_purchase = run_days(plan, first, last, p, s, extra_debits={first: price})
    if last > plan.end:
        raise ValueError("결과를 볼 기간이 시뮬레이션 끝을 넘는다")
    without = run_days(plan, first, last, p, s)
    extra_draw = with_purchase.draws - without.draws
    min_p = min(with_purchase.min_p if with_purchase.min_p is not None else p, p)
    min_without = min(without.min_p if without.min_p is not None else p, p)
    if with_purchase.shortfall > without.shortfall:
        label = "high"
    elif extra_draw > 0 or (min_p < user.cushion <= min_without):
        label = "medium"  # 이 구매 때문에 세이브박스를 깼거나, 이 구매 때문에 완충선 아래로 내려갔다
    else:
        label = "low"
    return Outcome(label, with_purchase.shortfall - without.shortfall, extra_draw, min_p)


def sample_price(user: PopUser, rng: random.Random) -> int:
    """70% 는 유형의 평소 가격대(personas.py 와 같은 분포), 30% 는 3만~300만 원 로그균등 (큰 구매도 보려고)."""
    if rng.random() < 0.7:
        raw = user.price_median * math.exp(user.price_sigma * rng.gauss(0, 1))
    else:
        raw = math.exp(rng.uniform(math.log(30_000), math.log(3_000_000)))
    return min(max(_round(raw, 1_000), PRICE_BOUNDS[0]), PRICE_BOUNDS[1])


def decision_dates(sim: Simulated, count: int, rng: random.Random) -> list[date]:
    """결정 시점: 이력이 충분한 날부터 기준일까지. 기준일(오늘)은 항상 넣는다 (운영과 대조할 수 있게)."""
    first = sim.plan.start + timedelta(days=DECISION_MIN_HISTORY_DAYS)
    span = (sim.as_of - first).days
    picks = {sim.as_of}
    while len(picks) < min(count, span + 1):
        picks.add(first + timedelta(days=rng.randint(0, span)))
    return sorted(picks)


def build_rows(sims: Sequence[Simulated], *, per_user: int, seed: int) -> Iterable[dict[str, object]]:
    for sim in sims:
        rng = random.Random(f"dataset:{seed}:{sim.user.key}")
        cards = CardIndex.build(sim)
        for today in decision_dates(sim, per_user, rng):
            price = sample_price(sim.user, rng)
            outcome = purchase_outcome(sim, today, price)
            row = {
                "user_key": sim.user.key,
                "persona": sim.user.persona,
                "decision_date": today.isoformat(),
                "as_of": sim.as_of.isoformat(),
                "label_source": LABEL_SOURCE,
                **spring_inputs(sim, cards, today, price),
                "finance_risk_bucket": outcome.label,
                "shortfall_amount": outcome.shortfall,
                "extra_savebox_draw": outcome.extra_draw,
                "min_primary_after": outcome.min_primary,
                "cushion": sim.user.cushion,
            }
            yield row


def to_csv(rows: Iterable[dict[str, object]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if row[k] is None else row[k]) for k in COLUMNS})
    return buffer.getvalue()
