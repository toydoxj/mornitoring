"""기술통계 표. 각 함수는 보고서 표 1개(DataFrame)를 돌려준다."""

from __future__ import annotations

import pandas as pd

from . import classify as C
from .extract import Dataset

TOP_COMBOS = 20            # 빈도 상위 조합 수
MIN_COMBO_FOR_SEVERITY = 80  # 고심각 조합 표의 최소 의견 수
MIN_PERSIST_BASE = 100     # 고착 지적 표의 최소 예비 지적 동수
MIN_REVIEWER_CASES = 40    # 검토위원 편차 표의 최소 예비 판정 건수
TOP_HIGH_SEVERITY = 15     # 고심각 조합 표 행 수
TOP_L4 = 12                # L4 조합 표 행 수
TOP_PERSIST = 15           # 고착 지적 표 행 수
HIGH_SEVERITY = ("L3", "L4")
UNCLASSIFIED = "NA"

RESULT_LABELS = {"PASS": "적합", "SIMPLE_ERROR": "부적합(단순오류)", "RECALCULATE": "부적합(재계산)"}
PHASE_LABELS = {
    "PRELIMINARY": "예비검토", "SUPPLEMENT_1": "보완 1차", "SUPPLEMENT_2": "보완 2차",
    "SUPPLEMENT_3": "보완 3차", "SUPPLEMENT_4": "보완 4차", "SUPPLEMENT_5": "보완 5차",
}
FINAL_LABELS = {
    "pass": "적합", "pass_supplement": "보완적합", "fail_simple_error": "부적합(단순오류)",
    "fail_recalculate": "부적합(재계산)", "fail_no_response": "부적합(미회신)",
    "excluded": "대상제외", "excluded_no_submission": "대상제외(미제출)", "fail": "부적합(레거시)",
}


def _pct(part: pd.Series, whole: pd.Series | float) -> pd.Series:
    return (100 * part / whole).round(1)


def judgment_by_phase(ds: Dataset) -> pd.DataFrame:
    s = ds.stages.copy()
    s["판정"] = s.res.map(RESULT_LABELS).fillna("미기재")
    s["단계"] = s.phase.map(PHASE_LABELS)
    t = pd.crosstab(s["판정"], s["단계"], margins=True, margins_name="계")
    cols = [c for c in PHASE_LABELS.values() if c in t.columns] + ["계"]
    return t[cols]


def preliminary_to_supplement(ds: Dataset) -> pd.DataFrame:
    s = ds.stages
    pre = s[(s.phase == "PRELIMINARY") & s.res.notna()][["bid", "res"]]
    s1 = s[(s.phase == "SUPPLEMENT_1") & s.res.notna()][["bid", "res"]]
    m = pre.merge(s1, on="bid", suffixes=("_pre", "_s1"))
    t = pd.crosstab(m.res_pre.map(RESULT_LABELS), m.res_s1.map(RESULT_LABELS), margins=True, margins_name="계")
    t.index.name, t.columns.name = "예비 판정", "보완 1차 판정"
    return t


def follow_up_status(ds: Dataset) -> pd.DataFrame:
    """예비 재계산 건의 보완 진행 상태 (미회신·진행 중 구분)."""
    s = ds.stages
    rc = s[(s.phase == "PRELIMINARY") & (s.res == "RECALCULATE")].bid.unique()
    s1 = s[(s.phase == "SUPPLEMENT_1") & s.res.notna()].set_index("bid").res
    have = [b for b in rc if b in s1.index]
    rows = [
        ("예비 재계산 동수", len(rc)),
        ("보완 1차 판정 있음", len(have)),
        ("보완 1차 판정 없음(미회신·진행 중)", len(rc) - len(have)),
        ("보완 1차에서도 재계산", int((s1.loc[have] == "RECALCULATE").sum())),
    ]
    return pd.DataFrame(rows, columns=["구분", "동수"])


def final_result_distribution(ds: Dataset) -> pd.DataFrame:
    """기준일까지 최종판정이 난 동의 분포.

    완료 시점은 phase_transition_logs 의 completed 진입일이다. final_result 값 자체는 조회 시점
    값이므로, 기준일 이후 판정이 바뀐 동은 바뀐 값으로 집계된다(이력 테이블 없음).
    """
    b = ds.buildings
    b = b[b.final_result.notna() & b.completed_at.notna()
          & (pd.to_datetime(b.completed_at) <= pd.Timestamp(ds.as_of))]
    t = b.final_result.map(FINAL_LABELS).fillna(b.final_result).value_counts().rename("동수").to_frame()
    t["비율(%)"] = _pct(t["동수"], t["동수"].sum())
    return t


def _combo_frame(ds: Dataset) -> pd.DataFrame:
    lab = ds.labels.copy()
    lab["조합"] = [C.combo_name(p, s, i) for p, s, i in zip(lab.primary_target, lab.secondary_target, lab.issue_type)]
    return lab.drop_duplicates(["did", "조합"])


def top_combinations(ds: Dataset) -> pd.DataFrame:
    lab = _combo_frame(ds)
    graded = lab[lab.severity != UNCLASSIFIED]
    t = lab.groupby("조합").did.nunique().rename("의견수").to_frame()
    t["L3·L4 비율(%)"] = (100 * graded.assign(h=graded.severity.isin(HIGH_SEVERITY)).groupby("조합").h.mean()).round(1)
    return t.sort_values("의견수", ascending=False).head(TOP_COMBOS)


def high_severity_combinations(ds: Dataset) -> pd.DataFrame:
    lab = _combo_frame(ds)
    lab = lab[lab.severity != UNCLASSIFIED]
    g = lab.assign(h=lab.severity.isin(HIGH_SEVERITY)).groupby("조합").agg(의견수=("did", "nunique"), h=("h", "mean"))
    g = g[g["의견수"] >= MIN_COMBO_FOR_SEVERITY]
    g["L3·L4 비율(%)"] = (100 * g.pop("h")).round(1)
    return g.sort_values("L3·L4 비율(%)", ascending=False).head(TOP_HIGH_SEVERITY)


def l4_combinations(ds: Dataset) -> pd.DataFrame:
    lab = _combo_frame(ds)
    lab = lab[lab.severity == "L4"]
    return lab.groupby("조합").did.nunique().rename("L4 의견수").sort_values(ascending=False).head(TOP_L4).to_frame()


def persistent_findings(ds: Dataset, only_recalc: bool = False) -> pd.DataFrame:
    """예비에서 지적된 (대상, 유형)이 같은 동 보완 1차에서 다시 지적된 비율."""
    st = ds.stages[["sid", "bid", "phase", "res"]]
    lab = ds.labels.merge(st, on="sid")
    pre = lab[lab.phase == "PRELIMINARY"]
    if only_recalc:
        pre = pre[pre.res == "RECALCULATE"]
    s1_done = set(st[(st.phase == "SUPPLEMENT_1")].bid)
    pre = pre[pre.bid.isin(s1_done)][["bid", "primary_target", "issue_type"]].drop_duplicates()
    s1 = lab[lab.phase == "SUPPLEMENT_1"][["bid", "primary_target", "issue_type"]].drop_duplicates().assign(again=1)
    j = pre.merge(s1, on=["bid", "primary_target", "issue_type"], how="left").fillna({"again": 0})
    g = j.groupby(["primary_target", "issue_type"]).again.agg(["size", "mean"])
    g = g[g["size"] >= (MIN_PERSIST_BASE if not only_recalc else MIN_PERSIST_BASE // 2)]
    g.columns = ["예비 지적 동수", "보완1 재지적률(%)"]
    g["보완1 재지적률(%)"] = (100 * g["보완1 재지적률(%)"]).round(1)
    g.index.names = ["대상", "유형"]
    return g.sort_values("보완1 재지적률(%)", ascending=False).head(TOP_PERSIST)


def lead_times(ds: Dataset) -> pd.DataFrame:
    s = ds.stages.dropna(subset=["doc_received_at"]).copy()
    s["days"] = (pd.to_datetime(s.report_submitted_at) - pd.to_datetime(s.doc_received_at)).dt.days
    s = s[s.days >= 0]
    t = s.groupby("phase").days.describe(percentiles=[0.5, 0.9])[["count", "50%", "90%"]]
    t.index = t.index.map(PHASE_LABELS)
    t.columns = ["건수", "중앙값(일)", "90%(일)"]

    st = ds.stages
    pre = st[st.phase == "PRELIMINARY"][["bid", "report_submitted_at"]].dropna()
    # 보완도서 접수는 검토서 제출 여부와 무관하게 센다(검토 진행 중 건 포함).
    s1 = ds.receipts[ds.receipts.phase == "SUPPLEMENT_1"][["bid", "doc_received_at"]]
    m = pre.merge(s1, on="bid")
    gap = (pd.to_datetime(m.doc_received_at) - pd.to_datetime(m.report_submitted_at)).dt.days
    gap = gap[gap >= 0]
    t.loc["설계자 회신(예비 제출→보완1 접수)"] = [len(gap), gap.median(), gap.quantile(0.9)]
    return t


def univariate(df: pd.DataFrame, column: str, label: str) -> pd.DataFrame:
    ind_cols = [f"ind_{k}" for k in C.INDICATORS]
    g = df.groupby(column).agg(동수=("sid", "size"), 재계산률=("recalc", "mean"), **{
        C.INDICATORS[c[4:]]: (c, "mean") for c in ind_cols})
    for c in g.columns[1:]:
        g[c] = (100 * g[c]).round(1)
    g.index.name = label
    return g.sort_values("동수", ascending=False)


def reviewer_spread(df: pd.DataFrame, ds: Dataset, codes: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """검토위원별 판정 성향(익명) 표와 요약 표. 검토위원은 회차의 실제 검토자(rkey)다."""
    ops = ds.opinions.merge(ds.stages[["sid", "phase"]], on="sid")
    ops = ops[(ops.phase == "PRELIMINARY") & (ops.severity != UNCLASSIFIED)]
    ops = ops.merge(df[["sid", "rkey"]], on="sid")
    l3 = ops.assign(h=ops.severity.isin(HIGH_SEVERITY)).groupby("rkey").h.mean()
    g = df.groupby("rkey").agg(예비판정=("sid", "size"), 재계산률=("recalc", "mean"),
                              적합률=("res", lambda r: (r == "PASS").mean()))
    g["L3이상 의견비율"] = l3
    g = g[g["예비판정"] >= MIN_REVIEWER_CASES]
    for c in ["재계산률", "적합률", "L3이상 의견비율"]:
        g[c] = (100 * g[c]).round(1)
    g.index = g.index.map(codes)
    g.index.name = "검토위원"
    g = g.sort_values("재계산률")
    summary = pd.DataFrame({
        "최소": g.min(numeric_only=True), "1사분위": g.quantile(0.25, numeric_only=True),
        "중앙값": g.median(numeric_only=True), "3사분위": g.quantile(0.75, numeric_only=True),
        "최대": g.max(numeric_only=True),
    }).round(1)
    summary.loc["검토위원 수"] = [len(g)] * 5
    return g, summary
