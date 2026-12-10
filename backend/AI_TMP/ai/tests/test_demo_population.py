"""가상 사용자 시뮬레이션(demo-db population.py / dataset.py)과 그 데이터셋을 읽는 AI 쪽 코드를 확인한다.

확인하는 것
  1. 시뮬레이션: 같은 입력이면 같은 결과, 잔액 연쇄가 맞고 음수가 없음, 거래에서 다시 읽은 소득이 실제 소득과 같음.
  2. 라벨: 같은 사람·같은 날이면 비쌀수록 위험이 낮아지지 않음, 아주 싼 물건은 대체로 low, 카드 없는 사람은
     운영과 같은 기본값을 받음.
  3. 임시 PostgreSQL 에 실제로 적재했을 때 DB 에서 Spring 식으로 계산한 값이 데이터셋의 '오늘' 행과 같음.
  4. AI 쪽: 데이터셋 로더, 사용자 단위 분할, 선택 관문이 이 라벨을 실제 라벨로 세지 않음.

!! 확인하지 않는 것 !!
    Spring(Java) 자체는 여기서 돌리지 않는다 (데이터셋과 실제 Spring 의 요청을 대조한 결과는 demo-db README 에 적었다).
    분포 파라미터가 현실과 맞는지는 확인할 수 없다 (가정값이다).
"""

from __future__ import annotations

from datetime import date, timedelta
import csv
import hashlib
import importlib
import io
from pathlib import Path
import statistics
import sys
import tempfile
import unittest

DEMO_DIR = Path(__file__).resolve().parents[3] / "demo-db"
if not DEMO_DIR.exists():
    raise unittest.SkipTest(f"{DEMO_DIR} 가 없어 가상 사용자 테스트를 건너뛴다")
if str(DEMO_DIR) not in sys.path:
    sys.path.insert(0, str(DEMO_DIR))

population = importlib.import_module("demo_data.population")
dataset = importlib.import_module("demo_data.dataset")
demo_cli = importlib.import_module("demo")

from ..finance_engine.allowlist import RAW_INPUT_NAMES, TARGET_NAME  # noqa: E402
from ..finance_engine.population_rows import load_population_rows, split_by_user  # noqa: E402
from ..finance_engine.selection import STATUS_NOT_DECIDABLE, decide_champion  # noqa: E402

AS_OF = date(2026, 12, 10)
SEED = 7
N = 120
RANK = {"low": 0, "medium": 1, "high": 2}


def _sims(n: int = N, as_of: date = AS_OF, seed: int = SEED):
    return [population.simulate(u, as_of, seed) for u in population.sample_users(n, seed)]


class PopulationSimulationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sims = _sims()

    def test_same_input_same_people_and_transactions(self) -> None:
        def digest(sims) -> str:
            return hashlib.sha256(population.seed_sql(sims, AS_OF).encode()).hexdigest()

        self.assertEqual(digest(self.sims[:30]), digest(_sims(30)))
        self.assertNotEqual(digest(self.sims[:30]), digest(_sims(30, seed=SEED + 1)))

    def test_every_persona_appears_and_people_are_obviously_fake(self) -> None:
        personas = {s.user.persona for s in self.sims}
        self.assertEqual(personas, {p.name for p in population.POP_PERSONAS})
        for s in self.sims:
            self.assertTrue(s.user.email.endswith("@demo.invalid"))
            self.assertTrue(s.user.primary_account_no.startswith("POP-"))

    def test_balance_chain_holds_and_never_goes_negative(self) -> None:
        for s in self.sims:
            running = {"P": 0, "S": 0}
            for row in s.baseline.rows:
                running[row.account] += row.signed
                self.assertEqual(running[row.account], row.after, f"{s.user.key} {row.on} {row.summary}")
                self.assertGreaterEqual(row.after, 0, f"{s.user.key} {row.on}")
            self.assertEqual(s.baseline.shortfall, 0)
            self.assertEqual(s.baseline.eod[s.plan.end], (running["P"], running["S"]))

    def test_cards_are_billed_the_next_month_on_the_card_day(self) -> None:
        for s in [x for x in self.sims if x.user.has_card][:20]:
            bills = [r for r in s.baseline.rows if r.summary == population.CARD_BILL]
            self.assertTrue(bills)
            for r in bills:
                self.assertEqual(r.on.day, min(s.user.card_day, 28))

    def test_income_read_back_from_transactions_matches_the_real_income(self) -> None:
        """Spring 의 소득 추정(직전 완전한 3개월 중앙값)이 본인 계좌 이동·끌어온 돈을 소득으로 세지 않는다."""
        ratios = []
        for s in self.sims:
            basis = dataset.estimate_budget_basis(s, AS_OF)
            self.assertIsNotNone(basis)
            ratios.append(basis[0] / s.user.income)
        self.assertAlmostEqual(statistics.median(ratios), 1.0, delta=0.02)
        self.assertLess(max(ratios), 2.1)  # 상여금이 겹친 달이 있어도 중앙값이라 크게 튀지 않는다

    def test_topups_are_internal_and_not_income(self) -> None:
        own = set()
        for s in self.sims:
            for evs in s.plan.events.values():
                for e in evs:
                    if e.kind == "topup":
                        self.assertTrue(dataset._is_internal(e.summary, None, own))


class PopulationDatasetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sims = _sims(80)
        cls.rows = list(dataset.build_rows(cls.sims, per_user=12, seed=SEED))

    def test_columns_label_source_and_decision_window(self) -> None:
        self.assertEqual(set(self.rows[0]), set(dataset.COLUMNS))
        self.assertTrue(all(r["label_source"] == "simulated_outcome" for r in self.rows))
        by_user: dict[str, list[dict]] = {}
        for r in self.rows:
            by_user.setdefault(r["user_key"], []).append(r)
        for s in self.sims:
            dates = [date.fromisoformat(r["decision_date"]) for r in by_user[s.user.key]]
            self.assertEqual(len(dates), 12)
            self.assertIn(AS_OF, dates)  # 운영과 대조할 수 있게 오늘은 항상 들어 있다
            self.assertGreaterEqual(min(dates), s.plan.start + timedelta(days=population.DECISION_MIN_HISTORY_DAYS))

    def test_all_three_outcomes_occur(self) -> None:
        labels = {r["finance_risk_bucket"] for r in self.rows}
        self.assertEqual(labels, {"low", "medium", "high"})

    def test_a_pricier_purchase_is_never_judged_safer(self) -> None:
        for s in self.sims[:40]:
            for today in (AS_OF - timedelta(days=50), AS_OF):
                levels = [RANK[dataset.purchase_outcome(s, today, price).label]
                          for price in (10_000, 100_000, 500_000, 2_000_000, 10_000_000)]
                self.assertEqual(levels, sorted(levels), f"{s.user.key} {today} {levels}")

    def test_a_huge_purchase_is_high_when_it_exceeds_everything_the_user_has(self) -> None:
        for s in self.sims[:40]:
            p, sb = s.baseline.eod[AS_OF]
            outcome = dataset.purchase_outcome(s, AS_OF, p + sb + 5_000_000)
            self.assertEqual(outcome.label, "high")
            self.assertGreater(outcome.shortfall, 0)

    def test_users_without_a_card_get_what_production_would_send(self) -> None:
        no_card = [r for r in self.rows if not next(s for s in self.sims if s.user.key == r["user_key"]).user.has_card]
        self.assertTrue(no_card, "표본에 카드 없는 사람이 있어야 한다")
        for r in no_card:
            self.assertTrue(r["spending_defaulted"])
            self.assertEqual(r["monthly_spending_30d"], dataset.SPENDING_DEFAULT)
            self.assertEqual(r["days_until_card_due"], dataset.DUE_DEFAULT)

    def test_days_until_card_due_follows_springs_rule(self) -> None:
        user = next(s.user for s in self.sims if s.user.has_card)
        day = min(user.card_day, 28)
        on_due = date(2026, 11, day)
        self.assertEqual(dataset.days_until_card_due(user, on_due), 0)
        self.assertEqual(dataset.days_until_card_due(user, on_due + timedelta(days=1)),
                         (date(2026, 12, day) - (on_due + timedelta(days=1))).days)

    def test_csv_round_trips_through_the_ai_loader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rows.csv"
            path.write_text(dataset.to_csv(self.rows), encoding="utf-8")
            loaded = load_population_rows(path)
            self.assertEqual(len(loaded), len(self.rows))
            for name in RAW_INPUT_NAMES:
                self.assertIsInstance(loaded[0][name], float)
            without_default = load_population_rows(path, include_defaulted_spending=False)
            self.assertEqual(len(without_default), sum(1 for r in self.rows if not r["spending_defaulted"]))

            train, test = split_by_user(loaded, test_ratio=0.2, seed=0)
            self.assertFalse({r["user_key"] for r in train} & {r["user_key"] for r in test})
            self.assertEqual(len(train) + len(test), len(loaded))

    def test_loader_refuses_rows_that_are_not_simulated_outcomes(self) -> None:
        text = dataset.to_csv(self.rows[:3]).replace("simulated_outcome", "real_outcome")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rows.csv"
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError):
                load_population_rows(path)

    def test_selection_gate_does_not_count_simulated_labels_as_real(self) -> None:
        rows = [{**{n: float(r[n]) for n in RAW_INPUT_NAMES}, TARGET_NAME: r["finance_risk_bucket"]} for r in self.rows]
        decision = decide_champion(rows, label_source="simulated_outcome")
        self.assertEqual(decision.status, STATUS_NOT_DECIDABLE)


try:
    from ._pg_fixture import TempPostgres, require_postgres
except ImportError:  # pragma: no cover
    TempPostgres = None  # type: ignore[assignment]


@unittest.skipIf(TempPostgres is None, "_pg_fixture 가 없다")
class PopulationDatabaseLoadTests(unittest.TestCase):
    """임시 PostgreSQL 에 실제로 넣고, DB 에서 Spring 리포지토리와 같은 식으로 계산한 값을 데이터셋과 대조한다."""

    @classmethod
    def setUpClass(cls) -> None:
        require_postgres()
        cls.pg = TempPostgres()
        cls.dsn = cls.pg.new_database()
        cls.size = 60
        demo_cli.apply_finance(cls.dsn, AS_OF, SEED, cls.size)
        sims = demo_cli.simulate_population(AS_OF, SEED, cls.size)
        cls.today = {r["user_key"]: r for r in dataset.build_rows(sims, per_user=1, seed=SEED)}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.pg.close()

    def test_rows_and_relations(self) -> None:
        import psycopg

        with psycopg.connect(self.dsn) as conn:
            users = conn.execute("select count(*) from users where email like 'pop-%'").fetchone()[0]
            orphan = conn.execute(
                "select count(*) from card_transactions t left join cards c on c.id=t.card_id where c.id is null"
            ).fetchone()[0]
            future = conn.execute(
                "select count(*) from account_transactions where transaction_date > %s", (AS_OF,)
            ).fetchone()[0]
        self.assertEqual(users, self.size)
        self.assertEqual(orphan, 0)
        self.assertEqual(future, 0)  # 기준일 이후(시뮬레이션의 앞날)는 DB 에 넣지 않는다

    def test_balance_equals_last_transaction_after_balance(self) -> None:
        import psycopg

        with psycopg.connect(self.dsn) as conn:
            bad = conn.execute(
                """select count(*) from accounts a where a.account_no like 'POP-%' and a.balance <> (
                       select t.after_balance from account_transactions t where t.account_id = a.id
                       order by t.transaction_date desc, t.transaction_time desc, t.id desc limit 1)"""
            ).fetchone()[0]
        self.assertEqual(bad, 0)

    def test_springs_numbers_from_the_db_equal_the_dataset(self) -> None:
        import psycopg

        month_start = AS_OF.replace(day=1)
        since = AS_OF - timedelta(days=29)
        with psycopg.connect(self.dsn) as conn:
            result = conn.execute(
                """select substring(u.email from 5 for 4),
                      coalesce((select sum(balance) from accounts a where a.user_id=u.id),0),
                      coalesce((select sum(balance) from accounts a where a.user_id=u.id and a.account_role='SAVE_BOX'),0),
                      coalesce((select sum(transaction_amount) from card_transactions t
                                where t.user_id=u.id and t.transaction_date between %s and %s),0),
                      coalesce((select sum(transaction_amount) from card_transactions t
                                where t.user_id=u.id and t.transaction_amount>0 and t.transaction_date between %s and %s),0)
                   from users u where u.email like 'pop-%%'""",
                (month_start, AS_OF, since, AS_OF),
            ).fetchall()
        self.assertEqual(len(result), self.size)
        for key, balance, savebox, month, last30 in result:
            row = self.today[key]
            self.assertEqual(int(balance), row["current_balance"], key)
            self.assertEqual(int(savebox), row["emergency_fund_balance"], key)
            self.assertEqual(int(month), row["expected_card_payment_amount"], key)
            expected_30d = 0 if row["spending_defaulted"] else row["monthly_spending_30d"]
            self.assertEqual(int(last30), expected_30d, key)


if __name__ == "__main__":
    unittest.main()
