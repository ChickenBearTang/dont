"""가상 사용자 시뮬레이션 데이터셋(demo-db `demo.py dataset` 이 만든 CSV)을 읽는다.

이 CSV 의 라벨은 손 규칙(synthetic.rule_bucket)이 아니라 "그 뒤 실제로 돈이 모자랐나"를 시뮬레이션한 결과다
(label_source=simulated_outcome). 그래도 가짜 사람의 가짜 결과라서 selection.py 의 '실제 라벨 10만 건'
관문에는 세지 않는다 (REAL_LABEL_SOURCE 가 아니다).

같은 사람의 행이 학습과 평가에 나뉘어 들어가면 그 사람을 외운 점수가 나온다. 그래서 나누기는 사용자 단위다.
"""

from __future__ import annotations

import csv
from pathlib import Path
import random
from typing import Any, Sequence

from .allowlist import CLASS_LABELS, RAW_INPUT_NAMES, TARGET_NAME

LABEL_SOURCE = "simulated_outcome"
_OPTIONAL_INT = ("estimated_income", "estimated_fixed_expense")


def load_population_rows(path: str | Path, *, include_defaulted_spending: bool = True) -> list[dict[str, Any]]:
    """원본 7개는 float, 라벨은 low/medium/high 로 읽는다.

    include_defaulted_spending=False 면 카드 거래가 없어 월 지출이 기본값(800,000)으로 채워진 행을 뺀다
    (운영에서는 이런 입력이면 '지금 구매'를 막는다).
    """
    rows: list[dict[str, Any]] = []
    with Path(path).open(encoding="utf-8") as handle:
        for raw in csv.DictReader(handle):
            if raw.get("label_source") != LABEL_SOURCE:
                raise ValueError(f"label_source 가 {LABEL_SOURCE} 가 아니다: {raw.get('label_source')!r}")
            label = raw[TARGET_NAME]
            if label not in CLASS_LABELS:
                raise ValueError(f"알 수 없는 라벨: {label!r}")
            defaulted = raw["spending_defaulted"] == "True"
            if defaulted and not include_defaulted_spending:
                continue
            row: dict[str, Any] = {name: float(raw[name]) for name in RAW_INPUT_NAMES}
            row.update(
                {
                    TARGET_NAME: label,
                    "user_key": raw["user_key"],
                    "persona": raw["persona"],
                    "decision_date": raw["decision_date"],
                    "spending_defaulted": defaulted,
                    "label_source": LABEL_SOURCE,
                }
            )
            for name in _OPTIONAL_INT:
                row[name] = int(raw[name]) if raw[name] else None
            rows.append(row)
    return rows


def split_by_user(
    rows: Sequence[dict[str, Any]], *, test_ratio: float, seed: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """사용자 단위로 학습/평가를 나눈다 (한 사람의 행은 한쪽에만 들어간다)."""
    users = sorted({row["user_key"] for row in rows})
    random.Random(seed).shuffle(users)
    test_users = set(users[: max(1, int(len(users) * min(max(test_ratio, 0.0), 0.5)))])
    train = [row for row in rows if row["user_key"] not in test_users]
    test = [row for row in rows if row["user_key"] in test_users]
    return train, test
