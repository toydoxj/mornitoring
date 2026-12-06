"""최종보고 통계·분석 표 생성.

사용법 (backend/ 에서):
    uv run --with-requirements requirements-analysis.txt \\
        python -m scripts.final_report.run --as-of 2026-12-15
    ... --skip-loo        # 위원 1명 제외 재추정(약 10분)을 건너뛴다
    ... --out <폴더>      # 기본: backend/final_report_out/<기준일>/ (git 추적 제외)

환경변수:
    FINAL_REPORT_ANON_SALT  익명 코드 생성용 salt. 같은 값이면 실행마다 같은 코드가 나온다.
                            보고서 개정 간에 코드를 유지하려면 값을 바꾸지 않는다. (필수)

모든 조회는 READ ONLY 트랜잭션이다. 검토위원·사무소는 익명 코드로만 출력한다.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from engines.review_keyword_analyzer import RULESET_VERSION, TAXONOMY_VERSION

from . import classify as C
from . import descriptive as D
from . import modeling as M
from .extract import label_coverage, load, preliminary_frame

SALT_ENV = "FINAL_REPORT_ANON_SALT"
DEFAULT_OUT = Path(__file__).resolve().parents[2] / "final_report_out"
SEGMENTS_FOR_LIFT = 4  # 과대 출현 지적을 볼 상위 유형 수


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="최종보고 통계·분석 표 생성")
    p.add_argument("--as-of", type=date.fromisoformat, default=date.today(), help="기준일 (검토서 제출일 이하)")
    p.add_argument("--out", type=Path, default=None, help="출력 폴더")
    p.add_argument("--skip-loo", action="store_true", help="위원 1명 제외 재추정 생략")
    p.add_argument("--exclude-undated", action="store_true",
                   help="판정은 있으나 제출일이 없는 회차(엑셀 이관분)를 제외")
    return p.parse_args()


def _md_cell(v) -> str:
    if isinstance(v, float):
        return "" if pd.isna(v) else f"{v:,.3f}".rstrip("0").rstrip(".")
    if isinstance(v, int):
        return f"{v:,}"
    return str(v).replace("|", "\\|")


def to_markdown(df: pd.DataFrame) -> str:
    x = df.reset_index() if not isinstance(df.index, pd.RangeIndex) else df
    head = "| " + " | ".join(map(str, x.columns)) + " |"
    sep = "|" + "|".join("---" for _ in x.columns) + "|"
    rows = ["| " + " | ".join(_md_cell(v) for v in r) + " |" for r in x.itertuples(index=False)]
    return "\n".join([head, sep, *rows])


class Writer:
    def __init__(self, out: Path):
        self.out = out
        self.sections: list[str] = []
        out.mkdir(parents=True, exist_ok=True)

    def table(self, key: str, title: str, df: pd.DataFrame, note: str = "") -> None:
        df.to_csv(self.out / f"{key}.csv", encoding="utf-8-sig")
        body = f"## {key}. {title}\n\n{to_markdown(df)}\n"
        if note:
            body += f"\n> {note}\n"
        self.sections.append(body)
        print(f"  - {key} {title} ({len(df)}행)")

    def finish(self, meta: list[str]) -> Path:
        path = self.out / "report_tables.md"
        path.write_text("# 최종보고 통계 표\n\n" + "\n".join(meta) + "\n\n" + "\n".join(self.sections), encoding="utf-8")
        return path


def main() -> int:
    args = parse_args()
    salt = os.environ.get(SALT_ENV, "")
    if not salt:
        print(f"[오류] 환경변수 {SALT_ENV} 가 없습니다. 익명 코드 생성에 필요합니다.", file=sys.stderr)
        return 2

    started = time.time()
    out = args.out or DEFAULT_OUT / args.as_of.isoformat()
    print(f"기준일 {args.as_of} → {out}")
    ds = load(args.as_of, include_undated=not args.exclude_undated)
    df = preliminary_frame(ds)
    d = M.model_frame(df)
    reviewer_codes = C.anonymize(ds.stages.rkey.dropna(), "R", salt)
    w = Writer(out)

    # 1. 판정·보완 경과
    w.table("T01", "단계별 판정", D.judgment_by_phase(ds))
    w.table("T02", "예비 판정 → 보완 1차 판정 전이", D.preliminary_to_supplement(ds))
    w.table("T03", "예비 재계산 건 보완 진행 상태", D.follow_up_status(ds))
    w.table("T04", "최종판정 분포 (기준일까지 완료)", D.final_result_distribution(ds),
            "완료일은 단계 전이 로그 기준. 판정값은 조회 시점 값이다.")
    w.table("T05", "처리 소요일", D.lead_times(ds))

    # 2. 지적 유형
    w.table("T06", "조합 라벨 빈도 상위", D.top_combinations(ds))
    w.table("T07", "고심각(L3·L4) 비율 높은 조합", D.high_severity_combinations(ds))
    w.table("T08", "L4 의견 상위 조합", D.l4_combinations(ds))
    w.table("T09", "고착 지적 (예비 → 보완 1차 재지적)", D.persistent_findings(ds))
    w.table("T10", "고착 지적 — 예비 재계산 건", D.persistent_findings(ds, only_recalc=True))

    # 3. 건축물 특성 단변량
    for key, col, label in [("T11", "struct", "주구조"), ("T12", "area", "연면적"), ("T13", "usage", "주용도"),
                            ("T14", "has_se", "책임구조기술자 참여(1)"), ("T15", "drawer", "도면작성자"),
                            ("T16", "pilotis", "필로티(1)"), ("T17", "seismic", "내진등급"), ("T18", "region", "지역")]:
        w.table(key, f"{label}별 재계산률·지적 지표 출현율(%)", D.univariate(df, col, label))

    # 4. 검토 판정 편차
    spread, spread_sum = D.reviewer_spread(df, ds, reviewer_codes)
    w.table("T19", "검토위원 판정 성향 요약", spread_sum)
    w.table("T20", "검토위원별 판정 성향 (익명)", spread)
    w.table("T21", "설명력 비교 (pseudo R²)", M.explained_variance(d))
    w.table("T22", "배정 구성 기준 예상 vs 실제 재계산률", M.reviewer_case_mix(d, D.MIN_REVIEWER_CASES))
    w.table("T23", "지역·검토위원 겹침", M.region_reviewer_overlap(d),
            "겹침이 크면 지역 효과를 위원 효과와 분리할 수 없다.")

    # 5. 연관 분석
    w.table("T24", "조건부 logit — 재계산 판정 (같은 위원 내 비교)", M.conditional_logit_table(d, not args.skip_loo))
    w.table("T25", "보정 지적확률 (평균 한계확률)", M.adjusted_probabilities(d))
    w.table("T26", "구체 지적 지표별 OR (위원 고정효과, ** p<.01 * p<.05)", M.indicator_odds_ratios(d))
    seg = M.segment_effects(d)
    w.table("T27", "유형(구조·용도·연면적)별 연관 — BH 보정", seg)
    top = seg[(seg["판단"] == "지적 많음")].head(SEGMENTS_FOR_LIFT)["유형"].tolist()
    w.table("T28", "지적 많은 유형의 과대 출현 지적 (lift)", M.segment_lift(d, ds.labels, top),
            "크레인하중처럼 적용 대상이 한정된 항목은 lift 에 적용 대상 차이가 섞인다.")
    w.table("T29", "예비 재계산 → 보완 1차 재계산 유지 요인", M.persistence_model(d, ds.stages))

    # 6. 설계사무소 (익명)
    expected = M.expected_recalc(d)
    for key, col, label, prefix in [("T30", "struct_firm", "구조설계사무소", "S"), ("T31", "arch_firm", "건축사사무소", "A")]:
        codes = C.anonymize(d[col], prefix, salt)
        detail, summary = M.firm_effects(d, expected, col, label, codes)
        w.table(key, f"{label} 편차 요약", summary, "본페로니 보정. 사무소명은 익명 코드로만 표시한다.")
        w.table(f"{key}a", f"{label}별 O/E (익명)", detail)

    meta = [
        f"- 기준일: {args.as_of} (검토서 제출일 이하)",
        f"- 생성: {datetime.now():%Y-%m-%d %H:%M}",
        f"- 예비 판정 동수: {len(df):,} / 모형 사용: {len(d):,} (연면적·층수 결측 제외)",
        f"- 분류 사전: RULESET {RULESET_VERSION} / TAXONOMY {TAXONOMY_VERSION}",
        "- 라벨 처리 상태: " + ", ".join(f"{k} {v:,}" for k, v in label_coverage(ds, df).items())
        + " (라벨 없는 회차의 지표 0 은 '지적 없음'이 아닐 수 있음)",
        f"- 검토위원: 회차에 기록된 실제 검토자 기준. 익명 코드 해시 {C.ANON_HASH_LEN}자리",
        f"- 위원 1명 제외 재추정: {'생략' if args.skip_loo else '수행'}",
        ("- 포함" if ds.include_undated else "- 제외") + ": 판정은 있으나 제출일이 없는 회차(엑셀 이관분) "
        + ", ".join(f"{D.PHASE_LABELS.get(p, p)} {n:,}건" for p, n in zip(ds.undated.phase, ds.undated.n))
        + " — 회차 생성일 기준으로 기준일 이전만",
    ]
    if M.NOT_CONVERGED:
        meta.append(f"- **수렴 실패 모형 {len(M.NOT_CONVERGED)}개**: " + "; ".join(sorted(set(M.NOT_CONVERGED))))
        print(f"[경고] 수렴 실패 모형 {len(M.NOT_CONVERGED)}개 — 보고서 머리말 참조", file=sys.stderr)
    path = w.finish(meta)
    print(f"완료 ({time.time() - started:.0f}초): {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
