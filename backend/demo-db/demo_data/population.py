"""가상 사용자 N명(기본 1,000명)의 계좌·카드 생활을 하루 단위로 시뮬레이션한다.

!! 전부 가짜다 !!
    실제 사람·거래가 아니다. 유형(페르소나)별 소득·월세·카드 사용 분포는 합리적으로 가정한 값이고 통계청
    수치에 맞춘 것이 아니다 (POP_PERSONAS). 유형 이름은 AI 쪽 finance_engine/personas.py 와 같다.

finance.py 의 사용자 12명과 무엇이 다른가
    12명은 경계 사례를 손으로 하나씩 정한 시연용이다. 여기서는 같은 모양의 사람을 유형별 분포에서 N명
    뽑고, 시작 잔액 → 월급 → 월세·공과금 → 카드 사용 → 다음 달 카드대금 → 모자라면 세이브박스에서
    꺼내기 순서로 하루씩 돈을 움직인다. 그래서 같은 데이터가 두 가지로 쓰인다.

    1. Spring DB 시드: 기준일(as_of)까지의 계좌·카드 거래를 운영 테이블 그대로 넣는다 (seed_sql).
    2. 재무 모델 데이터셋: 과거의 어느 날 t 에 "이 가격의 물건을 사면?" 을 물었다고 보고,
       - 입력 7개는 Spring 이 그날 계산했을 값 그대로 (FinanceProfileService·PrXaiContextService 와 같은 식),
       - 라벨은 그 뒤 실제로 돈이 모자랐는지를 시뮬레이션해서 붙인다 (dataset.py).

    라벨이 규칙(rule_bucket)이 아닌 이유: 지금 학습 데이터의 라벨은 입력 7개만 보는 손 규칙이라 모델은
    그 규칙을 흉내 낼 뿐이다. 여기서는 모델이 볼 수 없는 '앞으로의 돈 흐름'(다음 카드대금, 월세, 월급 날짜,
    갑작스런 지출)이 결과를 정한다. 그래도 가짜 사람의 가짜 결과이므로 실제 라벨이 아니다
    (label_source=simulated_outcome, 선택 관문의 '실제 라벨 10만 건'에 세지 않는다).

결정성: 같은 (n, seed, as_of) 는 언제나 같은 사람·같은 거래를 만든다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
import math
import random
from typing import Sequence

from . import finance
from .finance import CATEGORIES, CardTx, _add_months, _month_start, _round, _safe_day
from .sqlfmt import Raw, insert_rows, lit, quote

HISTORY_DAYS = 300  # 기준일 이전 시뮬레이션 기간 (DB 에 들어가는 기간)
FUTURE_DAYS = 70  # 기준일 이후 기간. 라벨 계산에만 쓰고 DB 에는 넣지 않는다 (아직 오지 않은 날)
DECISION_MIN_HISTORY_DAYS = 125  # 결정 시점 앞에 최소 이만큼의 이력 (소득 추정 = 직전 완전한 3개월)
POP_EMAIL_PREFIX = "pop-"
BANK_CODE = finance.BANK_CODE
BANK_NAME = finance.BANK_NAME

# Spring LedgerSummaries 와 같은 적요. 소득·고정지출 추정이 이 접두어로 본인 계좌 이동을 걸러낸다.
OPENING = "(이월) 시작 잔액"
AUTO_SAVINGS_OUT = "(자동저축) 출금"
AUTO_SAVINGS_IN = "(자동저축) 입금"
SAVEBOX_WITHDRAW_OUT = "(세이브박스) 출금"
SAVEBOX_WITHDRAW_IN = "(세이브박스) 꺼내기"
CARD_BILL = "카드대금 출금"
INVEST = "정기 이체(적금·투자)"
TOPUP = "(이월) 본인 타행 계좌에서 가져옴"  # 평소 생활이 모자랄 때 다른 은행의 본인 돈을 끌어온다 (소득 아님)


@dataclass(frozen=True)
class PopPersona:
    """유형별 분포 (가정값). 금액은 월 실수령 소득 기준 비율로 정한다."""

    name: str
    weight: float
    birth_years: tuple[int, int]
    income_median: int
    income_sigma: float  # 로그 표준편차
    no_rent_prob: float  # 부모님 집 등 월세가 없는 비율
    rent_share: tuple[float, float]  # 월세 / 소득
    other_fixed_median: int  # 통신비 + 공과금 + 보험
    savings_rate: tuple[float, float]  # 자동저축 / 소득
    no_savings_prob: float
    card_share_median: float  # 월 카드 사용액 / 소득 (중앙값)
    card_share_sigma: float  # 클수록 소득보다 많이 쓰는 사람이 꼬리에 생긴다
    no_card_prob: float
    no_savebox_prob: float
    primary_months: float  # 시작 연결계좌 잔액 = 소득 x 이 값 (로그정규 중앙값)
    savebox_months: float  # 시작 세이브박스 = 소득 x 이 값
    price_median: int  # 사려는 물건 가격 (personas.py 와 같은 값)
    price_sigma: float


POP_PERSONAS: tuple[PopPersona, ...] = (
    PopPersona("사회초년생", 0.25, (1999, 2003), 2_300_000, 0.18, 0.30, (0.15, 0.25), 120_000,
               (0.03, 0.10), 0.40, 0.42, 0.30, 0.08, 0.30, 0.5, 0.6, 70_000, 0.9),
    PopPersona("20대후반_직장인", 0.35, (1994, 1999), 3_000_000, 0.20, 0.15, (0.15, 0.25), 160_000,
               (0.05, 0.15), 0.25, 0.40, 0.30, 0.05, 0.20, 0.7, 1.0, 100_000, 0.9),
    PopPersona("30대초반", 0.25, (1990, 1994), 3_900_000, 0.22, 0.10, (0.15, 0.25), 260_000,
               (0.05, 0.15), 0.20, 0.38, 0.30, 0.04, 0.15, 0.8, 1.6, 130_000, 0.9),
    PopPersona("30대후반_가구", 0.15, (1986, 1990), 5_000_000, 0.22, 0.05, (0.15, 0.22), 450_000,
               (0.05, 0.12), 0.20, 0.38, 0.30, 0.03, 0.12, 0.9, 2.0, 160_000, 0.9),
)

PAY_DAYS = (10, 15, 21, 25)
PAY_DAY_WEIGHTS = (0.15, 0.15, 0.15, 0.55)
CARD_DAYS = (1, 5, 10, 14, 15, 20, 25)
IRREGULAR_EXPENSES = ("경조사비", "병원비", "가전 수리비", "가족 송금")


@dataclass(frozen=True)
class PopUser:
    index: int
    persona: str
    birth_date: date
    income: int
    pay_day: int
    rent: int
    rent_day: int
    fixed_items: tuple[tuple[str, int, int], ...]  # (이름, 일, 금액)
    savings: int  # 월 자동저축 (세이브박스가 없으면 0)
    has_savebox: bool
    has_card: bool
    card_day: int
    card_level: int  # 월 카드 사용 기준액
    tx_per_month: int
    keep_balance: int  # 월급 다음 날 이만큼만 남기고 나머지는 적금·투자로 옮긴다 (사람마다 여유를 두는 정도가 다르다)
    opening_primary: int
    opening_savebox: int
    price_median: int
    price_sigma: float

    @property
    def key(self) -> str:
        return f"{self.index:04d}"

    @property
    def email(self) -> str:
        return f"{POP_EMAIL_PREFIX}{self.key}@{finance.DEMO_EMAIL_DOMAIN}"

    @property
    def primary_account_no(self) -> str:
        return f"POP-{self.key}-P"

    @property
    def savebox_account_no(self) -> str:
        return f"POP-{self.key}-S"

    @property
    def card_no(self) -> str:
        return f"POP-CARD-{self.key}"

    @property
    def fixed_expense(self) -> int:
        return self.rent + sum(a for _, _, a in self.fixed_items) + self.savings

    @property
    def cushion(self) -> int:
        """이보다 적게 남으면 '빠듯하다'로 보는 연결계좌 잔액 (소득의 10%, 최소 10만 원)."""
        return max(100_000, _round(self.income * 0.10, 10_000))


def _lognormal(rng: random.Random, median: float, sigma: float) -> float:
    return median * math.exp(sigma * rng.gauss(0, 1))


def sample_users(n: int, seed: int) -> list[PopUser]:
    rng = random.Random(f"population:{seed}")
    weights = [p.weight for p in POP_PERSONAS]
    users: list[PopUser] = []
    for index in range(1, n + 1):
        p = rng.choices(POP_PERSONAS, weights)[0]
        income = max(1_500_000, _round(_lognormal(rng, p.income_median, p.income_sigma), 10_000))
        rent = 0 if rng.random() < p.no_rent_prob else _round(income * rng.uniform(*p.rent_share), 10_000)
        other_fixed = max(50_000, _round(_lognormal(rng, p.other_fixed_median, 0.35), 1_000))
        has_savebox = rng.random() >= p.no_savebox_prob
        savings = 0
        if has_savebox and rng.random() >= p.no_savings_prob:
            savings = _round(income * rng.uniform(*p.savings_rate), 10_000)
        has_card = rng.random() >= p.no_card_prob
        card_level = _round(income * _lognormal(rng, p.card_share_median, p.card_share_sigma), 10_000) if has_card else 0
        # 다음 월급까지 나갈 돈(월세·공과금·카드대금)에 비해 얼마나 남겨 두는가. 1 보다 작으면 자주 세이브박스를 깬다.
        obligations = rent + other_fixed + card_level
        keep_balance = max(100_000, _round(obligations * _lognormal(rng, 1.05, 0.30), 10_000))
        users.append(
            PopUser(
                index=index,
                persona=p.name,
                birth_date=date(rng.randint(*p.birth_years), rng.randint(1, 12), rng.randint(1, 28)),
                income=income,
                pay_day=rng.choices(PAY_DAYS, PAY_DAY_WEIGHTS)[0],
                rent=rent,
                rent_day=rng.choice((1, 1, 1, 5, 10, 25)),
                fixed_items=tuple(finance._fixed_breakdown(other_fixed)),
                savings=savings,
                has_savebox=has_savebox,
                has_card=has_card,
                card_day=rng.choice(CARD_DAYS),
                card_level=card_level,
                tx_per_month=max(8, round(_lognormal(rng, 38, 0.3))) if has_card else 0,
                keep_balance=keep_balance,
                opening_primary=_round(keep_balance * rng.uniform(0.8, 1.2), 10_000),
                opening_savebox=_round(income * _lognormal(rng, p.savebox_months, 0.8), 10_000) if has_savebox else 0,
                price_median=p.price_median,
                price_sigma=p.price_sigma,
            )
        )
    return users


# ------------------------------------------------------------------ 계획 (잔액과 무관하게 정해지는 일들)

@dataclass(frozen=True)
class Planned:
    on: date
    order: int  # 같은 날 순서: 0 시작잔액·끌어오기, 1 입금, 2 자동저축, 3 출금(월세·공과금·기타), 5 적금·투자
    kind: str  # "opening" | "topup" | "income" | "autosave" | "debit" | "sweep"
    account: str  # "P" | "S"
    amount: int
    summary: str
    memo: str | None = None


@dataclass
class Plan:
    user: PopUser
    start: date
    end: date
    events: dict[date, list[Planned]] = field(default_factory=dict)
    card_tx: list[CardTx] = field(default_factory=list)
    bills: dict[date, int] = field(default_factory=dict)  # 카드 결제일 → 금액 (전월 사용분)

    def add(self, event: Planned) -> None:
        if self.start <= event.on <= self.end and event.amount > 0:
            self.events.setdefault(event.on, []).append(event)


def _month_card_tx(user: PopUser, month: date, start: date, end: date, rng: random.Random) -> list[CardTx]:
    names = list(CATEGORIES)
    weights = [CATEGORIES[name][0] for name in names]
    next_month = _add_months(month, 1)
    days = [month + timedelta(days=i) for i in range((next_month - month).days)]
    days = [d for d in days if start <= d <= end]
    if not days:
        return []
    share = len(days) / (next_month - month).days
    target = _lognormal(rng, user.card_level, 0.15) * share
    count = max(1, round(_lognormal(rng, user.tx_per_month, 0.15) * share))
    picks = []
    for _ in range(count):
        category = rng.choices(names, weights)[0]
        _, median, sigma, merchants = CATEGORIES[category]
        picks.append((rng.choice(days), category, rng.choice(merchants), _lognormal(rng, median, sigma)))
    raw_total = sum(p[3] for p in picks)
    out = []
    for on, category, merchant, raw in picks:
        seconds = rng.randrange(7 * 3600, 23 * 3600 + 1800)
        out.append(CardTx(on, time(seconds // 3600, seconds % 3600 // 60, seconds % 60), merchant, category,
                          max(1_000, _round(raw * target / raw_total, 100)), f"{rng.randrange(10**8):08d}"))
    # 가끔 큰 지출 (가전·여행 등). 사람들의 소비는 매달 고르지 않다.
    if rng.random() < 0.07:
        seconds = rng.randrange(10 * 3600, 22 * 3600)
        out.append(CardTx(rng.choice(days), time(seconds // 3600, seconds % 3600 // 60, 0), "온라인 쇼핑몰",
                          "쇼핑/온라인", _round(_lognormal(rng, 400_000, 0.5), 1_000), f"{rng.randrange(10**8):08d}"))
    return out


def build_plan(user: PopUser, as_of: date, seed: int) -> Plan:
    rng = random.Random(f"population:{seed}:{user.key}")
    start = as_of - timedelta(days=HISTORY_DAYS - 1)
    end = as_of + timedelta(days=FUTURE_DAYS)
    plan = Plan(user=user, start=start, end=end)
    plan.add(Planned(start, 0, "opening", "P", user.opening_primary, OPENING, "시작 잔액"))
    if user.has_savebox:
        plan.add(Planned(start, 0, "opening", "S", user.opening_savebox, OPENING, "시작 잔액"))

    month = _month_start(start)
    while month <= end:
        y, m = month.year, month.month
        pay = _safe_day(y, m, user.pay_day)
        plan.add(Planned(pay, 1, "income", "P", _round(user.income * (1 + rng.gauss(0, 0.02)), 1_000), "급여 입금", "급여"))
        if rng.random() < 0.06:
            plan.add(Planned(pay, 1, "income", "P", _round(user.income * rng.uniform(0.5, 1.0), 10_000), "상여금 입금", "상여"))
        if user.savings:
            plan.add(Planned(pay, 2, "autosave", "P", user.savings, AUTO_SAVINGS_OUT))
        plan.add(Planned(_safe_day(y, m, user.rent_day), 3, "debit", "P", user.rent, "월세"))
        for name, day, amount in user.fixed_items:
            plan.add(Planned(_safe_day(y, m, day), 3, "debit", "P", _round(amount * (1 + rng.gauss(0, 0.05)), 100), name))
        if rng.random() < 0.10:
            plan.add(Planned(_safe_day(y, m, rng.randint(1, 28)), 3, "debit", "P",
                             _round(_lognormal(rng, 250_000, 0.6), 10_000), rng.choice(IRREGULAR_EXPENSES)))
        plan.add(Planned(pay + timedelta(days=1), 5, "sweep", "P", 1, INVEST))  # 금액은 그날 잔액으로 정한다
        if user.has_card:
            plan.card_tx.extend(_month_card_tx(user, month, start, end, rng))
        month = _add_months(month, 1)

    plan.card_tx.sort(key=lambda t: (t.on, t.at))
    if user.has_card:
        _set_bills(plan)
    return plan


def _set_bills(plan: Plan, extra: dict[date, int] | None = None) -> dict[date, int]:
    """카드 결제일마다 전월 사용분을 청구한다 (finance.py 의 데모와 같은 방식)."""
    totals: dict[date, int] = {}
    for t in plan.card_tx:
        totals[_month_start(t.on)] = totals.get(_month_start(t.on), 0) + t.amount
    for on, amount in (extra or {}).items():
        totals[_month_start(on)] = totals.get(_month_start(on), 0) + amount
    bills: dict[date, int] = {}
    for spent_month, amount in totals.items():
        if spent_month < _month_start(plan.start):
            continue
        nxt = _add_months(spent_month, 1)
        bills[_safe_day(nxt.year, nxt.month, plan.user.card_day)] = amount
    if extra is None:
        plan.bills = bills
    return bills


def bill_date_for(user: PopUser, purchase_on: date) -> date:
    nxt = _add_months(_month_start(purchase_on), 1)
    return _safe_day(nxt.year, nxt.month, user.card_day)


# ------------------------------------------------------------------ 돈 움직이기

@dataclass
class Row:
    account: str
    on: date
    at: time
    signed: int
    summary: str
    counter: str | None
    memo: str | None
    after: int
    auto_processed: bool


@dataclass
class Run:
    p: int
    s: int
    shortfall: int = 0  # 세이브박스까지 다 써도 못 낸 금액
    shortfall_days: dict[date, int] = field(default_factory=dict)
    draws: int = 0  # 세이브박스에서 꺼낸 금액
    min_p: int | None = None
    rows: list[Row] | None = None
    eod: dict[date, tuple[int, int]] | None = None


def run_days(plan: Plan, first: date, last: date, p: int, s: int, *, bills: dict[date, int] | None = None,
             record: bool = False, extra_debits: dict[date, int] | None = None) -> Run:
    """first..last 를 하루씩 진행한다. 출금이 모자라면 세이브박스에서 꺼내고, 그래도 모자라면 shortfall."""
    user = plan.user
    bills = plan.bills if bills is None else bills
    run = Run(p=p, s=s, rows=[] if record else None, eod={} if record else None)
    def log(account: str, at: time, signed: int, summary: str, counter: str | None, memo: str | None, auto: bool) -> None:
        if run.rows is not None:
            run.rows.append(Row(account, day, at, signed, summary, counter, memo, run.p if account == "P" else run.s, auto))

    def debit(at: time, amount: int, summary: str, counter: str | None = None) -> None:
        if run.p < amount and user.has_savebox and run.s > 0:
            draw = min(amount - run.p, run.s)
            run.s -= draw
            log("S", at, -draw, SAVEBOX_WITHDRAW_OUT, user.primary_account_no, None, True)
            run.p += draw
            run.draws += draw
            log("P", at, draw, SAVEBOX_WITHDRAW_IN, user.savebox_account_no, None, True)
        if run.p < amount:
            run.shortfall += amount - run.p
            run.shortfall_days[day] = run.shortfall_days.get(day, 0) + amount - run.p
            amount = run.p  # 낼 수 있는 만큼만 나간다 (모자란 금액은 shortfall)
        if amount > 0:
            run.p -= amount
            log("P", at, -amount, summary, counter, None, True)

    day = first
    while day <= last:
        for e in sorted(plan.events.get(day, ()), key=lambda e: e.order):
            at = time(8 + e.order, 0)
            if e.kind in ("opening", "topup"):
                if e.account == "P":
                    run.p += e.amount
                else:
                    run.s += e.amount
                log(e.account, at, e.amount, e.summary, None, e.memo, True)
            elif e.kind == "income":
                run.p += e.amount
                # 자동저축 키워드("급여")가 있는 입금은 자동저축을 거쳤으므로 처리됨으로 남긴다.
                log("P", at, e.amount, e.summary, None, e.memo, True)
            elif e.kind == "autosave":
                if run.p >= e.amount:  # 잔액이 모자라면 이번 달은 건너뛴다
                    run.p -= e.amount
                    log("P", at, -e.amount, AUTO_SAVINGS_OUT, user.savebox_account_no, None, True)
                    run.s += e.amount
                    log("S", at, e.amount, AUTO_SAVINGS_IN, user.primary_account_no, None, True)
            elif e.kind == "sweep":
                excess = (run.p - user.keep_balance) // 10_000 * 10_000
                if excess > 0:
                    run.p -= excess
                    log("P", at, -excess, e.summary, None, None, True)
            else:
                debit(at, e.amount, e.summary)
        if day in bills and bills[day] > 0:
            debit(time(13, 30), bills[day], CARD_BILL, user.card_no)
        if extra_debits and day in extra_debits:
            debit(time(20, 0), extra_debits[day], "물건 구매 (계좌이체)")
        run.min_p = run.p if run.min_p is None else min(run.min_p, run.p)
        if run.eod is not None:
            run.eod[day] = (run.p, run.s)
        day += timedelta(days=1)
    return run


@dataclass
class Simulated:
    user: PopUser
    plan: Plan
    as_of: date
    baseline: Run  # start..end 전체 (rows, eod 포함)


def simulate(user: PopUser, as_of: date, seed: int) -> Simulated:
    """평소 생활(구매 없음)에서 못 낸 돈이 생기면, 그날 다른 은행의 본인 돈을 끌어온 것으로 기록한다.

    원장은 음수 잔액을 허용하지 않는다. 소득보다 많이 쓰거나 큰 지출이 겹친 사람은 실제로는 다른 통장·대출로
    버티므로 "(이월) 본인 타행 계좌에서 가져옴" 입금으로 메운다 ("(이월)" 이라 소득으로 세지 않는다).
    이 입금은 평소 생활의 일부로 계획에 남으므로, 구매 결과를 볼 때도 그대로 일어난다 — 구매 때문에 '더'
    모자란 돈만 high 라벨이 된다.
    """
    plan = build_plan(user, as_of, seed)
    for _ in range(60):
        run = run_days(plan, plan.start, plan.end, 0, 0, record=True)
        if run.shortfall == 0:
            return Simulated(user, plan, as_of, run)
        first_day = min(run.shortfall_days)  # 앞에서 메우면 뒤의 부족이 달라지므로 가장 이른 날부터 하나씩
        plan.add(Planned(first_day, 0, "topup", "P", -(-run.shortfall_days[first_day] // 10_000) * 10_000, TOPUP, "본인 자금"))
    raise AssertionError(f"{user.key}: 평소 생활의 부족분을 메우지 못했다")


# ------------------------------------------------------------------ Spring 시드 SQL

def cleanup_sql() -> str:
    return finance.cleanup_sql()  # 이메일 도메인(demo.invalid)으로 데모 행 전체를 지운다


def seed_sql(sims: Sequence[Simulated], as_of: date) -> str:
    """기준일까지의 거래만 넣는다 (그 뒤는 아직 오지 않은 날이다). BEGIN/COMMIT 은 호출하는 쪽이 감싼다."""
    created = datetime.combine(as_of - timedelta(days=HISTORY_DAYS), time(9, 0))
    cohort_id = Raw(f"(SELECT id FROM cohorts WHERE cohort_code = {quote(finance.DEMO_COHORT_CODE)})")
    out: list[str] = []

    def uid(sim: Simulated) -> Raw:
        return Raw(f"(SELECT id FROM users WHERE email = {quote(sim.user.email)})")

    for chunk_start in range(0, len(sims), 200):
        chunk = sims[chunk_start : chunk_start + 200]
        out.append(insert_rows(
            "users",
            ["email", "password", "name", "birth_date", "nickname", "profile_image_url", "terms_agreed",
             "terms_agreed_at", "monthly_saving_goal_amount", "onboarding_status", "user_role", "status",
             "deleted_at", "cohort_id", "created_at", "updated_at"],
            [[s.user.email, finance.DEMO_PASSWORD_BCRYPT, f"가상사용자{s.user.key}", s.user.birth_date,
              f"pop{s.user.key}", None, True, created, s.user.savings or None, "COMPLETED", "USER", "ACTIVE",
              None, cohort_id, created, created] for s in chunk],
        ))

    account_rows = []
    for s in sims:
        final = s.baseline.eod[as_of]
        kinds = [("P", s.user.primary_account_no, "LINKED_DEPOSIT", True, "1", "수시입출금", "생활비 계좌", final[0])]
        if s.user.has_savebox:
            kinds.append(("S", s.user.savebox_account_no, "SAVE_BOX", False, "2", "세이브박스", "세이브박스", final[1]))
        for kind, no, role, primary, code, type_name, name, balance in kinds:
            last = max(r.on for r in s.baseline.rows if r.account == kind and r.on <= as_of)
            account_rows.append([uid(s), no, BANK_CODE, BANK_NAME, role, primary, code, type_name, name,
                                 s.plan.start - timedelta(days=30), as_of + timedelta(days=1825), 5_000_000,
                                 1_000_000, balance, last, "KRW", "ACTIVE", f"가상사용자{s.user.key}", created, created])
    for chunk_start in range(0, len(account_rows), 400):
        out.append(insert_rows(
            "accounts",
            ["user_id", "account_no", "bank_code", "bank_name", "account_role", "is_primary", "account_type_code",
             "account_type_name", "account_name", "account_created_date", "account_expiry_date",
             "daily_transfer_limit", "one_time_transfer_limit", "balance", "last_transaction_date",
             "currency_code", "status", "user_name", "created_at", "updated_at"],
            account_rows[chunk_start : chunk_start + 400],
        ))

    # 계좌 거래: 계좌번호로 accounts 와 이어 붙인다.
    tx_values = []
    for s in sims:
        seq = {"P": 0, "S": 0}
        for r in s.baseline.rows:
            if r.on > as_of:
                break
            seq[r.account] += 1
            no = s.user.primary_account_no if r.account == "P" else s.user.savebox_account_no
            tx_values.append([no, f"{no}-{seq[r.account]:05d}", r.on, r.at.strftime("%H%M%S"),
                              "1" if r.signed > 0 else "2", "입금" if r.signed > 0 else "출금(이체)", r.counter,
                              abs(r.signed), r.after, r.summary, r.memo, r.auto_processed,
                              datetime.combine(r.on, r.at)])
    for chunk_start in range(0, len(tx_values), 500):
        body = ",\n".join("    (" + ", ".join(lit(v) for v in row) + ")"
                          for row in tx_values[chunk_start : chunk_start + 500])
        out.append(
            "INSERT INTO account_transactions (account_id, transaction_unique_no, transaction_date, transaction_time, "
            "transaction_type, transaction_type_name, transaction_account_no, transaction_amount, after_balance, "
            "transaction_summary, transaction_memo, auto_savings_processed, created_at)\n"
            "SELECT a.id, v.u, v.d, v.t, v.ty, v.tn, v.cn, v.amt, v.after, v.sm, v.memo, v.ap, v.ts\n"
            f"FROM (VALUES\n{body}\n) AS v(no, u, d, t, ty, tn, cn, amt, after, sm, memo, ap, ts)\n"
            "JOIN accounts a ON a.account_no = v.no;"
        )

    settings = [[uid(s), Raw(f"(SELECT id FROM accounts WHERE account_no = {quote(s.user.primary_account_no)})"),
                 Raw(f"(SELECT id FROM accounts WHERE account_no = {quote(s.user.savebox_account_no)})"),
                 "급여", s.user.savings, True, created, created]
                for s in sims if s.user.has_savebox and s.user.savings > 0]
    for chunk_start in range(0, len(settings), 400):
        out.append(insert_rows(
            "savings_settings",
            ["user_id", "primary_account_id", "savebox_account_id", "keyword", "savings_amount", "is_active",
             "created_at", "updated_at"],
            settings[chunk_start : chunk_start + 400],
        ))

    cards = [[uid(s), s.user.card_no, "000", f"POP-UNIQUE-{s.user.key}", "DEMO", "데모카드", "데모 신용카드",
              "가상 사용자용 카드", 300_000, 30_000, "203012", s.user.primary_account_no, str(s.user.card_day),
              created, created] for s in sims if s.user.has_card]
    for chunk_start in range(0, len(cards), 400):
        out.append(insert_rows(
            "cards",
            ["user_id", "card_no", "cvc", "card_unique_no", "card_issuer_code", "card_issuer_name", "card_name",
             "card_description", "baseline_performance", "max_benefit_limit", "card_expiry_date",
             "withdrawal_account_no", "withdrawal_date", "created_at", "updated_at"],
            cards[chunk_start : chunk_start + 400],
        ))

    card_values = []
    for s in sims:
        for t in s.plan.card_tx:
            if t.on > as_of:
                break
            moment = datetime.combine(t.on, t.at)
            card_values.append([s.user.card_no, t.on, t.at.strftime("%H%M%S"), t.merchant, t.category, t.amount,
                                "승인", t.approval_no, moment])
    for chunk_start in range(0, len(card_values), 500):
        body = ",\n".join("    (" + ", ".join(lit(v) for v in row) + ")"
                          for row in card_values[chunk_start : chunk_start + 500])
        out.append(
            "INSERT INTO card_transactions (card_id, transaction_date, transaction_time, merchant_name, category_name, "
            "transaction_amount, transaction_type, approval_no, description, user_id, created_at, updated_at)\n"
            "SELECT c.id, v.d, v.t, v.m, v.cat, v.amt, v.ty, v.ap, NULL, c.user_id, v.ts, v.ts\n"
            f"FROM (VALUES\n{body}\n) AS v(card_no, d, t, m, cat, amt, ty, ap, ts)\n"
            "JOIN cards c ON c.card_no = v.card_no;"
        )
    return "\n".join(out) + "\n"
