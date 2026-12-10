"""가상 사용자 시뮬레이션 데이터셋으로 "구매 후 실제로 돈이 모자랐나"를 얼마나 맞히는지 잰다.

비교하는 것 (모두 같은 평가 사용자에서, 사용자 단위 분할을 여러 번 반복)
    rule            : 지금 학습 라벨을 붙이는 손 규칙 (synthetic.rule_bucket)
    production      : 지금 저장소에 있는 운영 모델 아티팩트 (규칙 라벨로 학습한 모델)
    lightgbm/catboost : 이 데이터셋의 학습 사용자로 새로 학습한 모델

!! 점수는 실제 정확도가 아니다 !!
    라벨이 가짜 사람의 시뮬레이션 결과이므로 '가정한 생활 패턴에서 결과를 얼마나 맞히나'다. 그래도 규칙을
    흉내 낸 점수(규칙 라벨에서 macro-F1 0.96)와 달리, 모델이 볼 수 없는 앞날이 결과를 정하므로 입력 7개가
    결과를 얼마나 설명하는지는 보여 준다.

    python -m ai.scripts.eval_population_outcomes --rows-csv rows.csv [--seeds 3] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from ai.finance_engine.allowlist import CLASS_LABELS, TARGET_NAME  # noqa: E402
from ai.finance_engine.features import build_feature_frame  # noqa: E402
from ai.finance_engine.models import FAMILIES, class_probability, fit_classifier, predict_labels  # noqa: E402
from ai.finance_engine.population_rows import load_population_rows, split_by_user  # noqa: E402
from ai.finance_engine.synthetic import rule_bucket  # noqa: E402
from ai.scripts.eval_finance_model import _score  # noqa: E402

_METRICS = ("macro_f1", "high_recall", "high_precision", "high_pr_auc")


def _production_model() -> Any | None:
    from ai.finance_engine.inference import load_validated_artifact

    artifact, _, failure = load_validated_artifact(None)
    return None if failure or artifact is None else artifact.model


def evaluate(rows: list[dict[str, Any]], *, seeds: int, test_ratio: float) -> dict[str, Any]:
    import numpy as np

    production = _production_model()
    per: dict[str, list[dict[str, float]]] = {}
    for seed in range(seeds):
        train, test = split_by_user(rows, test_ratio=test_ratio, seed=seed)
        y_test = [r[TARGET_NAME] for r in test]
        x_test = build_feature_frame(test)
        per.setdefault("rule", []).append(_score(y_test, [rule_bucket(r) for r in test], None))
        if production is not None:
            per.setdefault("production", []).append(
                _score(y_test, predict_labels(production, x_test), class_probability(production, x_test, "high"))
            )
        x_train = build_feature_frame(train)
        y_train = [r[TARGET_NAME] for r in train]
        for family in FAMILIES:
            model = fit_classifier(family, x_train, y_train, seed=seed)
            per.setdefault(family, []).append(
                _score(y_test, predict_labels(model, x_test), class_probability(model, x_test, "high"))
            )
    summary = {
        name: {k: {"mean": float(np.mean([m[k] for m in runs])), "std": float(np.std([m[k] for m in runs]))}
               for k in _METRICS}
        for name, runs in per.items()
    }
    counts = {label: sum(1 for r in rows if r[TARGET_NAME] == label) for label in CLASS_LABELS}
    agreement = sum(1 for r in rows if rule_bucket(r) == r[TARGET_NAME]) / len(rows)
    return {
        "rows": len(rows),
        "users": len({r["user_key"] for r in rows}),
        "label_counts": counts,
        "rule_vs_outcome_agreement": agreement,
        "seeds": seeds,
        "test_ratio": test_ratio,
        "results": summary,
        "note": "simulated_outcome 라벨 (가짜 사람의 시뮬레이션 결과). 실제 정확도가 아니다.",
    }


def render(result: dict[str, Any]) -> str:
    lines = [
        f"행 {result['rows']:,} / 사용자 {result['users']:,} / 라벨 {result['label_counts']}",
        f"손 규칙 라벨과 결과 라벨이 같은 비율: {result['rule_vs_outcome_agreement']:.1%}",
        "",
        f"{'':12} {'macro-F1':>14} {'high 재현율':>14} {'high 정밀도':>14} {'high PR-AUC':>14}",
    ]
    for name, metrics in result["results"].items():
        cells = " ".join(f"{metrics[k]['mean']:>8.3f} ±{metrics[k]['std']:.3f}" for k in _METRICS)
        lines.append(f"{name:12} {cells}")
    lines.append("")
    lines.append(result["note"])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows-csv", required=True)
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--test-ratio", type=float, default=0.2)
    parser.add_argument("--exclude-defaulted-spending", action="store_true")
    parser.add_argument("--json", help="결과를 JSON 으로도 저장")
    args = parser.parse_args()
    rows = load_population_rows(args.rows_csv, include_defaulted_spending=not args.exclude_defaulted_spending)
    result = evaluate(rows, seeds=args.seeds, test_ratio=args.test_ratio)
    print(render(result))
    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
