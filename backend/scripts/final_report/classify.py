"""최종보고 분석의 분류 규칙·지표 정의·익명화.

pandas 없이 동작하는 순수 함수만 둔다. 단위 테스트(`tests/test_final_report_classify.py`)가
운영 의존성만으로 돌 수 있게 하기 위함이다. 구간·목록을 바꾸면 보고서 수치가 바뀌므로
여기 상수만 고친다.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from engines.deploy_batch import deploy_batch_of
from engines.review_keyword_analyzer import TARGET_GROUPS

# --- 건축물 속성 구간 ---------------------------------------------------------

# 연면적(㎡) 구간: (상한 미만, 라벨). 마지막 구간은 상한 없음.
AREA_BANDS: tuple[tuple[float, str], ...] = (
    (200, "200㎡ 미만"),
    (500, "200~500㎡"),
    (1000, "500~1,000㎡"),
    (3000, "1,000~3,000㎡"),
)
AREA_TOP_LABEL = "3,000㎡ 이상"
AREA_REFERENCE = "1,000~3,000㎡"

# 지상층수 구간: (이하, 라벨)
FLOOR_BANDS: tuple[tuple[int, str], ...] = ((2, "1~2층"), (5, "3~5층"))
FLOOR_TOP_LABEL = "6층 이상"
FLOOR_REFERENCE = "3~5층"

STRUCT_STEEL = "일반철골"
STRUCT_LIGHT_STEEL = "경량철골"
STRUCT_SRC = "SRC·합성"
STRUCT_RC = "RC"
STRUCT_OTHER = "기타구조"

# 개별 범주로 두는 주용도. 나머지는 '기타용도'로 묶는다.
MAIN_USAGES: tuple[str, ...] = (
    "제2종근린생활시설", "공장", "단독주택", "제1종근린생활시설", "공동주택", "업무시설",
)
USAGE_OTHER = "기타용도"
USAGE_REFERENCE = "단독주택"

# 개별 범주로 두는 시도. 나머지는 '기타지역'으로 묶는다.
MAIN_REGIONS: tuple[str, ...] = (
    "경기도", "충청북도", "경상북도", "경상남도", "서울특별시", "충청남도", "전북특별자치도",
)
REGION_OTHER = "기타지역"
REGION_REFERENCE = "서울특별시"

UNKNOWN = "미기재"

# 관리대장에서 '없음'을 뜻하는 표기. 책임구조기술자·사무소 칸에 쓰인다.
# 2026-10-05 사업단 확인: 이 표기는 책임구조기술자 미참여를 뜻한다.
BLANK_MARKERS = frozenset({"", "-", "없음", "해당없음"})


def structure_group(main_structure: str | None) -> str:
    """주구조 문자열을 분석용 5개 범주로 묶는다."""
    s = (main_structure or "").strip()
    if s == "일반철골구조":
        return STRUCT_STEEL
    if "경량" in s or "PEB" in s:
        return STRUCT_LIGHT_STEEL
    if "철골" in s and "콘크리트" in s:
        return STRUCT_SRC
    if "철근콘크리트" in s:
        return STRUCT_RC
    return STRUCT_OTHER


def area_band(gross_area: float | None) -> str | None:
    """연면적 구간 라벨. 값이 없으면 None."""
    if gross_area is None:
        return None
    for upper, label in AREA_BANDS:
        if gross_area < upper:
            return label
    return AREA_TOP_LABEL


def floor_band(floors_above: int | None) -> str | None:
    """지상층수 구간 라벨. 값이 없으면 None."""
    if floors_above is None:
        return None
    for upper, label in FLOOR_BANDS:
        if floors_above <= upper:
            return label
    return FLOOR_TOP_LABEL


def usage_group(main_usage: str | None) -> str:
    return main_usage if main_usage in MAIN_USAGES else USAGE_OTHER


def region_group(sido: str | None) -> str:
    return sido if sido in MAIN_REGIONS else REGION_OTHER


def batch_label(mgmt_no: str | None) -> str:
    batch = deploy_batch_of(mgmt_no)
    return f"{batch}차수" if batch else UNKNOWN


def clean_blank(value: str | None) -> str:
    """'-'·'없음' 같은 미기재 표기를 빈 문자열로 바꾼다."""
    s = (value or "").strip()
    return "" if s in BLANK_MARKERS else s


def has_struct_engineer(firm: str | None, name: str | None) -> bool:
    """책임구조기술자 참여 여부. 소속·성명 중 하나라도 실제 값이면 참여로 본다."""
    return bool(clean_blank(firm) or clean_blank(name))


# --- 조합 라벨 기반 구체 지적 지표 ---------------------------------------------

# '재검토·근거미제시·추가제출'을 실제 내력 부족과 섞지 않는다(Codex 검토 2026-10-05).
SUBSTANTIVE_ISSUES = frozenset({"오류", "재검토요망", "근거미제시", "미확보"})
CAPACITY_ISSUES = frozenset({"미확보", "오류"})
DOC_GAP_ISSUES = frozenset({"누락", "추가·보완제출"})
MISMATCH_ISSUE = "불일치"
LOAD_CALC_TARGET = "하중산정"
CONNECTION_TARGET = "접합부"
WIND_TARGET = "풍하중"
SEISMIC_TARGETS = frozenset({"내진설계", "지진하중"})
FOUNDATION_TARGETS = frozenset({"기초·파일", "지반조사서"})
DOC_GROUP = "도서"

# 지표 키 → 보고서 표시명
INDICATORS: dict[str, str] = {
    "load_error": "하중 구체오류",
    "member_capacity": "부재 내력 미확보",
    "connection": "접합부",
    "wind": "풍하중",
    "seismic": "내진·지진",
    "doc_gap": "도서 누락",
    "doc_mismatch": "도서 간 불일치",
    "foundation": "기초·지반",
}


def label_indicators(primary_target: str, secondary_target: str, issue_type: str) -> set[str]:
    """조합 라벨 1건이 해당하는 구체 지적 지표 키 집합."""
    group = TARGET_GROUPS.get(primary_target)
    is_load = group == "하중" or primary_target == LOAD_CALC_TARGET
    hits: set[str] = set()
    if is_load and issue_type in SUBSTANTIVE_ISSUES:
        hits.add("load_error")
    if group == "부재" and primary_target != CONNECTION_TARGET and issue_type in CAPACITY_ISSUES:
        hits.add("member_capacity")
    if primary_target == CONNECTION_TARGET and issue_type in (SUBSTANTIVE_ISSUES | {"누락"}):
        hits.add("connection")
    if primary_target == WIND_TARGET and issue_type in SUBSTANTIVE_ISSUES:
        hits.add("wind")
    if primary_target in SEISMIC_TARGETS and issue_type in SUBSTANTIVE_ISSUES:
        hits.add("seismic")
    if group == DOC_GROUP and issue_type in DOC_GAP_ISSUES:
        hits.add("doc_gap")
    if (issue_type == MISMATCH_ISSUE and group == DOC_GROUP
            and TARGET_GROUPS.get(secondary_target) == DOC_GROUP):
        hits.add("doc_mismatch")
    if primary_target in FOUNDATION_TARGETS:
        hits.add("foundation")
    return hits


def combo_name(primary_target: str, secondary_target: str, issue_type: str) -> str:
    pair = f"{primary_target}↔{secondary_target}" if secondary_target else primary_target
    return f"{pair} / {issue_type}"


# --- 익명화 -------------------------------------------------------------------


ANON_HASH_LEN = 8  # 코드 해시 자리수(16진). 사무소 약 3천 곳에서도 충돌 확률이 0.1% 수준이다.
# 충돌하면 자리수를 늘리는데, 그러면 모든 코드가 바뀐다. 실행 머리말에 자리수를 적어 확인한다.


def anonymize(keys: Iterable[object], prefix: str, salt: str) -> dict[object, str]:
    """식별자를 익명 코드(예: R-3F2A)로 바꾼다.

    코드는 salt 를 섞은 해시에서 바로 만든다. 순번이 아니므로 대상이 늘거나 줄어도
    기존 대상의 코드가 바뀌지 않는다(보고서 개정 간 일관성). 해시가 겹치면 자리수를 늘린다.
    """
    unique = sorted({str(k) for k in keys if k is not None and str(k) != ""})
    digests = {k: hashlib.sha256(f"{salt}:{k}".encode()).hexdigest().upper() for k in unique}
    length = ANON_HASH_LEN
    while len({d[:length] for d in digests.values()}) < len(digests):
        length += 1
    by_str = {k: f"{prefix}-{d[:length]}" for k, d in digests.items()}
    return {k: by_str[str(k)] for k in keys if k is not None and str(k) != ""}
