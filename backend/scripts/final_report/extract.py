"""운영 DB에서 분석용 데이터를 읽는다 (REPEATABLE READ, READ ONLY).

기준일(as_of) 이전에 제출된 검토서만 쓴다. 동결일에 다시 실행해도
같은 기준으로 집계되도록 모든 쿼리에 같은 기준일을 건다.
모든 조회를 한 트랜잭션·한 스냅샷에서 실행해 조회 사이의 운영 변경이 섞이지 않게 한다.

엑셀 관리대장으로 이관된 회차는 판정은 있으나 제출일이 없다(1·2차수 예비검토 전량 등).
이 회차는 기본적으로 포함하되, 회차 생성일이 기준일 이전인 것만 쓴다(--exclude-undated 로 제외).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import pandas as pd
from sqlalchemy import text

from database import engine

from . import classify as C

STATEMENT_TIMEOUT_MS = 300_000

# 회차 포함 조건. 기준일 이전 제출분 + (선택) 기준일 이전에 생성된 제출일 없는 판정 회차.
STAGE_FILTER = """(s.report_submitted_at <= :as_of
       or (:include_undated and s.report_submitted_at is null and s.result is not null
           and s.created_at::date <= :as_of))"""

SQL_STAGES = f"""
select s.id sid, s.building_id bid, s.phase::text phase, s.phase_order,
  s.result::text res, s.doc_received_at, s.report_submitted_at, s.report_due_date,
  coalesce(s.severity_l3_count,0)+coalesce(s.severity_l4_count,0) hi_cnt,
  coalesce(s.severity_l4_count,0) l4_cnt,
  (s.report_submitted_at is null) undated, nullif(trim(s.reviewer_name), '') stage_reviewer
from review_stages s
where {STAGE_FILTER}
"""

# 보완도서 접수 — 검토서 제출 여부와 무관하게 설계자 회신 기간을 재기 위함
SQL_RECEIPTS = """
select s.building_id bid, s.phase::text phase, s.doc_received_at
from review_stages s
where s.doc_received_at is not null and s.doc_received_at <= :as_of
"""

# 판정은 있으나 제출일이 없는 회차(엑셀 이관분) 건수 — 포함 여부와 무관하게 보고한다.
SQL_UNDATED = """
select phase::text phase, count(*) n from review_stages
where result is not null and report_submitted_at is null and created_at::date <= :as_of group by 1
"""

SQL_BUILDINGS = """
select b.id bid, b.mgmt_no, b.reviewer_id cur_rid, u.name cur_reviewer,
  b.main_structure, b.gross_area, b.floors_above, b.main_usage, b.seismic_level, b.sido,
  b.building_type, b.drawing_creator_qualification, b.struct_eng_firm, b.struct_eng_name,
  b.architect_firm, b.detail_category2, b.detail_category9, b.is_special_structure,
  b.final_result, b.current_phase,
  (select max(p.created_at)::date from phase_transition_logs p
    where p.building_id = b.id and p.to_phase = 'completed') completed_at
from buildings b
left join reviewers r on r.id = b.reviewer_id
left join users u on u.id = r.user_id
"""

SQL_REVIEWERS = """
select r.id rid, u.name from reviewers r join users u on u.id = r.user_id
"""

SQL_LABELS = f"""
select s.id sid, d.id did, d.severity, d.category,
  l.primary_target, l.secondary_target, l.issue_type, l.aspect, l.source
from opinion_combination_labels l
join review_opinion_details d on d.id = l.detail_id
join review_stages s on s.id = d.stage_id
where {STAGE_FILTER}
"""

SQL_OPINIONS = f"""
select s.id sid, d.id did, d.severity, d.category,
  exists(select 1 from opinion_combination_labels l where l.detail_id = d.id) labeled,
  exists(select 1 from opinion_label_runs r where r.detail_id = d.id
         and r.status::text in ('pending', 'running', 'failed')) label_pending
from review_opinion_details d join review_stages s on s.id = d.stage_id
where {STAGE_FILTER}
"""


@dataclass
class Dataset:
    as_of: date
    include_undated: bool
    stages: pd.DataFrame      # 기준에 드는 회차 (모든 단계) + 실제 검토자 키(rkey)
    receipts: pd.DataFrame    # 도서 접수 (검토서 제출 여부 무관)
    buildings: pd.DataFrame   # 건축물 + 분석용 파생 열
    labels: pd.DataFrame      # 조합 라벨
    opinions: pd.DataFrame    # 상세의견 심각도·분류·라벨 처리 상태
    undated: pd.DataFrame     # 판정은 있으나 제출일 없는 회차 수 (단계별)


def _derive_buildings(b: pd.DataFrame) -> pd.DataFrame:
    b = b.copy()
    # pandas 는 빈 문자열 열의 결측을 NaN(float)으로 읽는다. 분류 함수는 str|None 을 받는다.
    for col in ("main_structure", "main_usage", "sido", "mgmt_no",
                "struct_eng_firm", "struct_eng_name", "architect_firm"):
        b[col] = b[col].astype(object).where(b[col].notna(), None)
    b["struct"] = b.main_structure.map(C.structure_group)
    b["area"] = b.gross_area.map(lambda v: C.area_band(None if pd.isna(v) else float(v)))
    b["floors"] = b.floors_above.map(lambda v: C.floor_band(None if pd.isna(v) else int(v)))
    b["usage"] = b.main_usage.map(C.usage_group)
    b["region"] = b.sido.map(C.region_group)
    b["seismic"] = b.seismic_level.fillna(C.UNKNOWN)
    b["drawer"] = b.drawing_creator_qualification.fillna(C.UNKNOWN)
    b["batch"] = b.mgmt_no.map(C.batch_label)
    b["has_se"] = [int(C.has_struct_engineer(f, n)) for f, n in zip(b.struct_eng_firm, b.struct_eng_name)]
    b["struct_firm"] = b.struct_eng_firm.map(C.clean_blank)
    b["arch_firm"] = b.architect_firm.map(C.clean_blank)
    b["pilotis"] = (b.detail_category9 == "필로티").astype(int)
    b["transfer"] = (b.detail_category2 == "O").astype(int)
    b["special"] = b.is_special_structure.fillna(False).astype(int)
    b["extension"] = (b.building_type == "증축").astype(int)
    return b


def _reviewer_keys(stages: pd.DataFrame, buildings: pd.DataFrame, reviewers: pd.DataFrame) -> pd.Series:
    """회차별 실제 검토자 키.

    회차에 기록된 검토자 이름을 우선한다(담당 변경 시 과거 판정이 새 담당자에게 넘어가지 않도록).
    이름이 현재 담당자와 같으면 현재 담당자 id, 동명이인이 없는 이름이면 그 위원 id,
    동명이인이면 이름 자체를 키로 쓴다. 이름이 없으면 현재 담당자 id 로 대체한다.
    """
    name_counts = reviewers.name.value_counts()
    unique_name_to_rid = {n: r for r, n in zip(reviewers.rid, reviewers.name) if name_counts.get(n) == 1}
    cur = buildings.set_index("bid")[["cur_rid", "cur_reviewer"]]
    keys: list[str | None] = []
    for bid, name in zip(stages.bid, stages.stage_reviewer):
        cur_rid, cur_name = cur.at[bid, "cur_rid"], cur.at[bid, "cur_reviewer"]
        if name is None:
            keys.append(f"id:{int(cur_rid)}" if pd.notna(cur_rid) else None)
        elif name == cur_name and pd.notna(cur_rid):
            keys.append(f"id:{int(cur_rid)}")
        elif name in unique_name_to_rid:
            keys.append(f"id:{unique_name_to_rid[name]}")
        else:
            keys.append(f"name:{name}")
    return pd.Series(keys, index=stages.index, dtype=object)


def load(as_of: date, include_undated: bool = True) -> Dataset:
    params = {"as_of": as_of, "include_undated": include_undated}
    with engine.connect() as conn:
        # 한 스냅샷에서 모든 조회를 실행한다. SET TRANSACTION 은 트랜잭션의 첫 문장이어야 한다.
        conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        conn.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))
        stages = pd.read_sql(text(SQL_STAGES), conn, params=params)
        receipts = pd.read_sql(text(SQL_RECEIPTS), conn, params={"as_of": as_of})
        buildings = pd.read_sql(text(SQL_BUILDINGS), conn)
        reviewers = pd.read_sql(text(SQL_REVIEWERS), conn)
        labels = pd.read_sql(text(SQL_LABELS), conn, params=params)
        opinions = pd.read_sql(text(SQL_OPINIONS), conn, params=params)
        undated = pd.read_sql(text(SQL_UNDATED), conn, params={"as_of": as_of})
    labels["secondary_target"] = labels.secondary_target.fillna("")
    stages["stage_reviewer"] = stages.stage_reviewer.astype(object).where(stages.stage_reviewer.notna(), None)
    stages["rkey"] = _reviewer_keys(stages, buildings, reviewers)
    return Dataset(as_of, include_undated, stages, receipts, _derive_buildings(buildings),
                   labels, opinions, undated)


def preliminary_frame(ds: Dataset) -> pd.DataFrame:
    """예비검토 판정이 있는 회차 1건 = 1동 분석 프레임 (지표 열 포함)."""
    pre = ds.stages[(ds.stages.phase == "PRELIMINARY") & ds.stages.res.notna()]
    df = pre.merge(ds.buildings, on="bid", how="inner")
    df["recalc"] = (df.res == "RECALCULATE").astype(int)
    df["hi"] = (df.hi_cnt > 0).astype(int)

    lab = ds.labels[ds.labels.sid.isin(df.sid)]
    hits: dict[str, set[int]] = {k: set() for k in C.INDICATORS}
    for sid, pt, st, it in zip(lab.sid, lab.primary_target, lab.secondary_target, lab.issue_type):
        for key in C.label_indicators(pt, st, it):
            hits[key].add(sid)
    for key, ids in hits.items():
        df[f"ind_{key}"] = df.sid.isin(ids).astype(int)
    return df


def label_coverage(ds: Dataset, df: pd.DataFrame) -> dict[str, int]:
    """라벨 처리 상태. 라벨이 없는 회차의 지표 0 은 '지적 없음'이 아닐 수 있으므로 보고한다."""
    op = ds.opinions[ds.opinions.sid.isin(df.sid)]
    by_stage = op.groupby("sid").agg(any_label=("labeled", "any"), pending=("label_pending", "any"))
    return {
        "의견 있는 예비 회차": len(by_stage),
        "라벨 없는 예비 회차": int((~by_stage.any_label).sum()),
        "라벨 대기·실패 의견이 있는 예비 회차": int(by_stage.pending.sum()),
        "라벨 대기·실패 의견": int(op.label_pending.sum()),
    }
