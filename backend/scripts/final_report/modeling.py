"""회귀분석 표. 검토위원 판정 성향을 통제한 연관 분석이다.

해석 원칙(Codex 검토 2026-10-05):
- 인과가 아니라 '지적과의 연관'으로 쓴다.
- 주분석은 조건부 logit(같은 검토위원이 맡은 동끼리 비교)이다.
- 민감도로 검토위원 고정효과 logit + 위원 군집 표준오차, 위원 1명 제외 재추정을 함께 낸다.
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd
import statsmodels.formula.api as smf
from scipy import stats
from statsmodels.discrete.conditional_models import ConditionalLogit
from statsmodels.stats.multitest import multipletests
from statsmodels.tools.sm_exceptions import ConvergenceWarning

# patsy 수식의 C(...)와 이름이 겹치지 않도록 별칭을 cls 로 둔다.
from . import classify as cls

MIN_REVIEWER_LEVEL = 20    # 이보다 적게 맡은 위원은 하나의 '기타 위원' 수준으로 묶는다
MIN_SEGMENT = 40           # 유형 분석 최소 동수
MIN_FIRM = 10              # 사무소 분석 최소 동수
FDR_ALPHA = 0.05
NO_REVIEWER = -1
LIFT_TOP = 8               # 유형별 과대 출현 지적 표에 싣는 조합 수
MID_AREAS = ("200~500㎡", "500~1,000㎡")  # 조건부 logit 의 '연면적 200~1,000㎡' 묶음 — classify.AREA_BANDS 라벨과 같아야 한다

warnings.filterwarnings("ignore", category=RuntimeWarning)

BUILDING_FORMULA = (
    f"C(struct, Treatment('{cls.STRUCT_RC}')) + C(area, Treatment('{cls.AREA_REFERENCE}'))"
    f" + C(floors, Treatment('{cls.FLOOR_REFERENCE}')) + C(usage, Treatment('{cls.USAGE_REFERENCE}'))"
    " + C(seismic, Treatment('Ⅰ')) + C(drawer, Treatment('건축구조기술사'))"
    f" + has_se + pilotis + transfer + special + extension + C(region, Treatment('{cls.REGION_REFERENCE}'))"
)

# 보고서에 싣는 계수: 모형 항 이름 → 표시명
KEY_TERMS = {
    f"C(struct, Treatment('{cls.STRUCT_RC}'))[T.{cls.STRUCT_STEEL}]": "일반철골 (vs RC)",
    f"C(struct, Treatment('{cls.STRUCT_RC}'))[T.{cls.STRUCT_LIGHT_STEEL}]": "경량철골 (vs RC)",
    f"C(area, Treatment('{cls.AREA_REFERENCE}'))[T.200㎡ 미만]": "200㎡ 미만",
    f"C(area, Treatment('{cls.AREA_REFERENCE}'))[T.200~500㎡]": "200~500㎡",
    f"C(area, Treatment('{cls.AREA_REFERENCE}'))[T.500~1,000㎡]": "500~1,000㎡",
    f"C(area, Treatment('{cls.AREA_REFERENCE}'))[T.{cls.AREA_TOP_LABEL}]": cls.AREA_TOP_LABEL,
    f"C(floors, Treatment('{cls.FLOOR_REFERENCE}'))[T.1~2층]": "1~2층",
    f"C(usage, Treatment('{cls.USAGE_REFERENCE}'))[T.공장]": "공장",
    f"C(usage, Treatment('{cls.USAGE_REFERENCE}'))[T.공동주택]": "공동주택",
    f"C(usage, Treatment('{cls.USAGE_REFERENCE}'))[T.제1종근린생활시설]": "제1종근생",
    f"C(usage, Treatment('{cls.USAGE_REFERENCE}'))[T.제2종근린생활시설]": "제2종근생",
    "C(seismic, Treatment('Ⅰ'))[T.Ⅱ]": "내진등급 Ⅱ",
    "C(drawer, Treatment('건축구조기술사'))[T.건축사]": "도면작성자 건축사",
    "has_se": "책임구조기술자 참여",
    "pilotis": "필로티",
    "transfer": "전이구조",
    "special": "특수구조",
}


def model_frame(df: pd.DataFrame) -> pd.DataFrame:
    """모형용 프레임. rid 는 회차의 실제 검토자 키(rkey)를 정수로 바꾼 값이다."""
    d = df.dropna(subset=["area", "floors"]).copy()
    unknown = set(MID_AREAS) - {label for _, label in cls.AREA_BANDS}
    if unknown:
        raise ValueError(f"MID_AREAS 가 classify.AREA_BANDS 라벨과 다릅니다: {unknown}")
    codes, _ = pd.factorize(d.rkey, use_na_sentinel=True)
    d["rid"] = np.where(codes < 0, NO_REVIEWER, codes)
    counts = d.rid.value_counts()
    d["rev"] = d.rid.where(d.rid.map(counts) >= MIN_REVIEWER_LEVEL, NO_REVIEWER).astype(str)
    return d


NOT_CONVERGED: list[str] = []  # 수렴하지 못한 모형 — run.py 가 보고서 머리말에 적는다


def _fit_logit(formula: str, d: pd.DataFrame, cluster: pd.Series | None = None):
    """BFGS 로 시작점을 잡은 뒤 Newton 으로 마무리한다. 수렴 실패는 기록한다."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ConvergenceWarning)
        m = smf.logit(formula, d).fit(disp=0, maxiter=400, method="bfgs")
    kwargs = {"cov_type": "cluster", "cov_kwds": {"groups": cluster}} if cluster is not None else {}
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ConvergenceWarning)
            final = smf.logit(formula, d).fit(disp=0, maxiter=200, start_params=m.params, **kwargs)
    except np.linalg.LinAlgError as exc:
        raise RuntimeError(f"추정 불가(특이행렬): {formula.split('~')[0].strip()} ~ ...") from exc
    if not np.all(np.isfinite(final.params)) or not np.all(np.isfinite(final.bse)):
        raise RuntimeError(f"추정 불가(계수·표준오차 비유한): {formula.split('~')[0].strip()} ~ ...")
    if not final.mle_retvals.get("converged", False):
        NOT_CONVERGED.append(formula.split("~")[0].strip() + " ~ ...")
    return final


def varying(d: pd.DataFrame, outcome: str) -> pd.DataFrame:
    """결과가 위원 안에서 달라지는 위원의 동만 남긴다.

    판정이 전부 같은 위원(예: 이관된 1차수를 모두 적합 처리)은 고정효과가 무한대로 발산해
    모형이 수렴하지 않는다. 이 위원들은 위원 내 비교에 정보를 주지 않으므로 조건부 logit 과
    같은 방식으로 뺀다.
    """
    return d[d.groupby("rev")[outcome].transform("nunique") > 1]


def fe_model(d: pd.DataFrame, outcome: str, cluster: bool = False):
    """검토위원 고정효과 logit. 결과 변동이 없는 위원은 뺀 표본으로 추정한다."""
    dv = varying(d, outcome)
    return _fit_logit(f"{outcome} ~ {BUILDING_FORMULA} + C(rev)", dv, dv.rid if cluster else None)


def explained_variance(d: pd.DataFrame) -> pd.DataFrame:
    dv = varying(d, "recalc")  # 세 모형을 같은 표본에서 비교한다
    m_rev = _fit_logit("recalc ~ C(rev)", dv)
    m_bld = _fit_logit(f"recalc ~ {BUILDING_FORMULA}", dv)
    m_all = fe_model(dv, "recalc")
    # 잠재 ICC 는 기준 위원 선택·계수 공분산에 따라 달라져 싣지 않는다(Codex 검토 2026-10-05).
    rows = [
        ("표본(결과 변동 있는 위원의 동)", len(dv)),
        ("검토위원만", round(m_rev.prsquared, 3)),
        ("건축물 특성만", round(m_bld.prsquared, 3)),
        ("둘 다", round(m_all.prsquared, 3)),
    ]
    return pd.DataFrame(rows, columns=["항목", "값"])


def reviewer_case_mix(d: pd.DataFrame, min_cases: int) -> pd.DataFrame:
    """위원별 배정 건축물 구성만으로 예상한 재계산률과 실제 재계산률."""
    m_bld = _fit_logit(f"recalc ~ {BUILDING_FORMULA}", d)
    x = d.assign(expected=m_bld.predict(d))
    g = x.groupby("rid").agg(n=("sid", "size"), 예상=("expected", "mean"), 실제=("recalc", "mean"))
    g = g[(g.n >= min_cases) & (g.index != NO_REVIEWER)]
    rows = [
        ("배정 구성 기준 예상 재계산률(%)", round(100 * g["예상"].min(), 1), round(100 * g["예상"].max(), 1)),
        ("실제 재계산률(%)", round(100 * g["실제"].min(), 1), round(100 * g["실제"].max(), 1)),
    ]
    return pd.DataFrame(rows, columns=["구분", "최소", "최대"])


def region_reviewer_overlap(d: pd.DataFrame) -> pd.DataFrame:
    ct = pd.crosstab(d.rid, d.sido)
    chi2 = stats.chi2_contingency(ct)[0]
    v = np.sqrt(chi2 / (ct.values.sum() * (min(ct.shape) - 1)))
    share = ct.max(axis=1) / ct.sum(axis=1)
    return pd.DataFrame([
        ("Cramér V (검토위원 × 시도)", round(v, 2)),
        ("위원별 최다 시도 비중 중앙값", round(share.median(), 2)),
    ], columns=["항목", "값"])


def _clogit_design(d: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({
        "일반철골 (vs RC)": (d.struct == cls.STRUCT_STEEL).astype(float),
        "경량철골 (vs RC)": (d.struct == cls.STRUCT_LIGHT_STEEL).astype(float),
        "SRC·합성 (vs RC)": (d.struct == cls.STRUCT_SRC).astype(float),
        "기타구조 (vs RC)": (d.struct == cls.STRUCT_OTHER).astype(float),
        "책임구조기술자 미참여": (1 - d.has_se).astype(float),
        "필로티": d.pilotis.astype(float),
        "도면작성자 건축사": (d.drawer == "건축사").astype(float),
        "연면적 200~1,000㎡": d.area.isin(MID_AREAS).astype(float),
        "공동주택": (d.usage == "공동주택").astype(float),
        "내진등급 Ⅱ": (d.seismic == "Ⅱ").astype(float),
    }, index=d.index)


def _clogit(d: pd.DataFrame):
    return ConditionalLogit(d.recalc, _clogit_design(d), groups=d.rid).fit(disp=0)


def _comparable(d: pd.DataFrame, col: pd.Series) -> tuple[int, int]:
    """추정에 실제로 기여하는 위원 수·동수: 설명변수와 판정이 모두 위원 안에서 달라야 한다."""
    x_var = col.groupby(d.rid).nunique() >= 2
    y_var = d.recalc.groupby(d.rid).nunique() >= 2
    ok = x_var[x_var & y_var].index
    return len(ok), int(d.rid.isin(ok).sum())


def conditional_logit_table(d: pd.DataFrame, leave_one_out: bool) -> pd.DataFrame:
    res = _clogit(d)
    ci = res.conf_int()
    t = pd.DataFrame({
        "OR": np.exp(res.params), "95% 하한": np.exp(ci[0]), "95% 상한": np.exp(ci[1]), "p": res.pvalues,
    })
    X = _clogit_design(d)
    comp = [_comparable(d, X[c]) for c in X.columns]
    t["비교 가능 위원"] = [c[0] for c in comp]
    t["비교 가능 동수"] = [c[1] for c in comp]
    if leave_one_out:
        loo = pd.DataFrame([np.exp(_clogit(d[d.rid != r]).params) for r in d.rid.unique()])
        t["위원 1명 제외 최소"] = loo.min()
        t["위원 1명 제외 최대"] = loo.max()
    return t.round(3)


def adjusted_probabilities(d: pd.DataFrame) -> pd.DataFrame:
    """고정효과 모형의 평균 한계확률 — 'OR' 대신 보고서 본문에 쓰기 좋은 확률 차이."""
    m = fe_model(d, "recalc", cluster=True)
    dv = varying(d, "recalc")

    def margin(col: str, a, b) -> tuple[float, float]:
        return m.predict(dv.assign(**{col: a})).mean(), m.predict(dv.assign(**{col: b})).mean()

    rows = []
    for label, col, a, b in [
        ("책임구조기술자 미참여 vs 참여", "has_se", 0, 1),
        ("일반철골 vs RC", "struct", cls.STRUCT_STEEL, cls.STRUCT_RC),
        ("필로티 vs 비필로티", "pilotis", 1, 0),
    ]:
        p1, p0 = margin(col, a, b)
        rows.append((label, round(100 * p1, 1), round(100 * p0, 1), round(100 * (p1 - p0), 1)))
    t = pd.DataFrame(rows, columns=["비교", "앞 조건(%)", "뒤 조건(%)", "차이(%p)"])
    pv = {"has_se": "책임구조기술자 미참여 vs 참여", "pilotis": "필로티 vs 비필로티",
          f"C(struct, Treatment('{cls.STRUCT_RC}'))[T.{cls.STRUCT_STEEL}]": "일반철골 vs RC"}
    t["위원 군집 p"] = t["비교"].map({v: round(m.pvalues[k], 4) for k, v in pv.items()})
    return t


def _stars(p: float) -> str:
    return "**" if p < 0.01 else "*" if p < 0.05 else ""


def indicator_odds_ratios(d: pd.DataFrame) -> pd.DataFrame:
    outcomes = {"recalc": "재계산 판정", **{f"ind_{k}": v for k, v in cls.INDICATORS.items()}}
    cols = {}
    for y, name in outcomes.items():
        m = fe_model(d, y)
        cols[name] = {KEY_TERMS[k]: f"{np.exp(m.params[k]):.2f}{_stars(m.pvalues[k])}"
                      for k in KEY_TERMS if k in m.params}
    t = pd.DataFrame(cols)
    rates = {name: f"{100 * d[y].mean():.1f}%" for y, name in outcomes.items()}
    return pd.concat([pd.DataFrame([rates], index=["출현율"]), t])


def segment_effects(d: pd.DataFrame) -> pd.DataFrame:
    d = d.assign(seg=d.struct + " · " + d.usage + " · " + d.area)
    sizes = d.seg.value_counts()
    rows = []
    for seg in sizes[sizes >= MIN_SEGMENT].index:
        x = varying(d, "recalc").assign(_s=lambda t: (t.seg == seg).astype(int))
        rate = round(100 * x.loc[x._s == 1, "recalc"].mean(), 1)
        try:
            m = _fit_logit("recalc ~ _s + C(rev)", x)
        except RuntimeError:
            # 추정 불가는 '차이 없음'과 다르므로 따로 표시하고 BH 에서 뺀다.
            rows.append((seg, int(sizes[seg]), rate, np.nan, np.nan, np.nan, np.nan))
            continue
        lo, hi = np.exp(m.conf_int().loc["_s"])
        rows.append((seg, int(sizes[seg]), rate, np.exp(m.params["_s"]), lo, hi, m.pvalues["_s"]))
    t = pd.DataFrame(rows, columns=["유형", "동수", "재계산률(%)", "OR", "95% 하한", "95% 상한", "p"])
    ok = t.p.notna()
    t["q(BH)"] = np.nan
    t.loc[ok, "q(BH)"] = multipletests(t.loc[ok, "p"], method="fdr_bh")[1]
    t["판단"] = np.select(
        [~ok, (t["q(BH)"] < FDR_ALPHA) & (t.OR > 1), t["q(BH)"] < FDR_ALPHA],
        ["추정 불가", "지적 많음", "지적 적음"], default="차이 확인 안 됨")
    return t.sort_values("OR", ascending=False).round(3).reset_index(drop=True)


def segment_lift(d: pd.DataFrame, labels: pd.DataFrame, segments: list[str], min_n: int = 15) -> pd.DataFrame:
    """유형별 과대 출현 지적. 기준은 **같은 용도**의 전체 동이다.

    크레인하중처럼 특정 용도에만 해당하는 항목이 전체 대비로 부풀려지지 않게 하기 위함이다.
    """
    d = d.assign(seg=d.struct + " · " + d.usage + " · " + d.area)
    lab = labels[labels.sid.isin(d.sid)].copy()
    lab["조합"] = [cls.combo_name(p, s, i) for p, s, i in zip(lab.primary_target, lab.secondary_target, lab.issue_type)]
    out = []
    for seg in segments:
        usage = d.loc[d.seg == seg, "usage"].iloc[0]
        base_ids = d.loc[d.usage == usage, "sid"]
        base = lab[lab.sid.isin(base_ids)].groupby("조합").sid.nunique() / len(base_ids)
        ids = d.loc[d.seg == seg, "sid"]
        cnt = lab[lab.sid.isin(ids)].groupby("조합").sid.nunique()
        t = pd.DataFrame({"동수": cnt, "출현율": cnt / len(ids)})
        t["같은 용도 출현율"] = base.reindex(t.index)
        t["lift"] = t["출현율"] / t["같은 용도 출현율"]
        t = t[t["동수"] >= min_n].sort_values("lift", ascending=False).head(LIFT_TOP)
        out.append(t.assign(유형=seg).reset_index())
    cols = ["유형", "조합", "동수", "출현율", "같은 용도 출현율", "lift"]
    return pd.concat(out, ignore_index=True)[cols].round(3) if out else pd.DataFrame(columns=cols)


def persistence_model(d: pd.DataFrame, stages: pd.DataFrame) -> pd.DataFrame:
    s1 = stages[(stages.phase == "SUPPLEMENT_1") & stages.res.notna()][["bid", "res"]].rename(columns={"res": "res1"})
    e = d[d.recalc == 1].merge(s1, on="bid")
    e["persist"] = (e.res1 == "RECALCULATE").astype(int)
    e["rev_rate"] = e.rid.map(d.groupby("rid").recalc.mean())
    form = ("persist ~ C(struct, Treatment('RC')) + has_se + rev_rate + np.log1p(hi_cnt)"
            " + ind_load_error + ind_member_capacity + ind_connection + ind_seismic + ind_doc_mismatch + ind_doc_gap")
    m = smf.logit(form, e).fit(disp=0, maxiter=300)
    ci = m.conf_int()
    t = pd.DataFrame({"OR": np.exp(m.params), "95% 하한": np.exp(ci[0]), "95% 상한": np.exp(ci[1]), "p": m.pvalues})
    t = t.drop(index="Intercept").round(3)
    t.loc["(대상 동수 / 유지율)"] = [len(e), round(e.persist.mean(), 3), np.nan, np.nan]
    return t


def expected_recalc(d: pd.DataFrame) -> pd.Series:
    """검토위원+건축물 특성 고정효과 모형의 예측 재계산 확률.

    결과 변동이 없는 위원의 동은 모형에서 빠지므로, 그 위원의 실제 판정(0 또는 1)을 기대값으로 둔다.
    """
    dv = varying(d, "recalc")
    pred = fe_model(d, "recalc").predict(dv)
    return pd.Series(d.recalc.astype(float), index=d.index).where(~d.index.isin(dv.index), pred)


def firm_effects(d: pd.DataFrame, expected: pd.Series, column: str, label: str,
                 codes: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """사무소별 O/E (검토위원+건축물 특성 기대값 대비). 사무소명은 익명 코드로만 낸다."""
    x = d.assign(expected=expected)
    x = x[x[column] != ""]
    g = x.groupby(column).agg(동수=("sid", "size"), 실제=("recalc", "sum"), 기대=("expected", "sum"))
    g = g[g["동수"] >= MIN_FIRM]
    g["O/E"] = g["실제"] / g["기대"]
    g["p(높음)"] = [stats.poisson.sf(o - 1, ex) for o, ex in zip(g["실제"], g["기대"])]
    g["p(낮음)"] = [stats.poisson.cdf(o, ex) for o, ex in zip(g["실제"], g["기대"])]
    bonf = FDR_ALPHA / max(2 * len(g), 1)  # 높음·낮음 양쪽을 함께 보므로 2m 으로 나눈다
    summary = pd.DataFrame([
        (f"{label} ({MIN_FIRM}동 이상)", len(g), int(g["동수"].sum()), round(g["O/E"].median(), 2),
         round(g["O/E"].quantile(0.25), 2), round(g["O/E"].quantile(0.75), 2),
         int((g["p(높음)"] < bonf).sum()), int((g["p(낮음)"] < bonf).sum())),
    ], columns=["구분", "사무소 수", "동수", "O/E 중앙", "O/E 1사분위", "O/E 3사분위", "유의하게 높음", "유의하게 낮음"])
    g = g.drop(columns=["실제", "기대"])  # 작은 사무소는 실측 건수로 재식별될 수 있어 비율만 싣는다
    g.index = g.index.map(codes)
    g.index.name = "사무소"
    return g.sort_values("O/E", ascending=False).round(3), summary
