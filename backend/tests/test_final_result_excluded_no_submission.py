"""최종판정 「대상제외(미제출)」(excluded_no_submission) 회귀 테스트.

관리대장의 「대상제외(미제출)」을 기존 「대상제외」(excluded)와 구분해 저장한다.
- 엑셀 표기 → 코드 값 대응 (import, 차수 비교 공용)
- 코드 값 → 엑셀 표기 역대응 (export) 과 왕복 일치
- 통계 집계(final_counts)의 새 키
"""

from engines.final_result_map import (
    EXCLUDED_FINAL_RESULTS,
    FINAL_RESULT_MAP,
    empty_final_counts,
)
from engines.ledger_export import FINAL_RESULT_EXPORT_LABELS
from engines.ledger_import_unified import (
    _normalize_excel_text,
    _parse_final_result as parse_import,
)
from engines.ledger_phase_compare import _parse_final_result as parse_compare

NEW_CODE = "excluded_no_submission"
NEW_LABEL = "대상제외(미제출)"


def test_new_label_maps_to_new_code_in_both_parsers():
    for parse in (parse_import, parse_compare):
        assert parse(NEW_LABEL) == NEW_CODE
        assert parse("대상제외\n(미제출)") == NEW_CODE
        assert parse("대상제외 (미제출)") == NEW_CODE
        # 기존 「대상제외」는 그대로 excluded
        assert parse("대상제외") == "excluded"


def test_export_label_round_trips_to_same_code():
    assert FINAL_RESULT_EXPORT_LABELS[NEW_CODE] == NEW_LABEL
    for code, label in FINAL_RESULT_EXPORT_LABELS.items():
        if code == "fail":  # 레거시: 구분 없는 「부적합」은 단순오류로 읽는다 (정책 결정 1)
            continue
        assert FINAL_RESULT_MAP[_normalize_excel_text(label)] == code


def test_final_counts_has_new_key_and_fresh_dict():
    counts = empty_final_counts()
    assert counts[NEW_CODE] == 0
    assert set(FINAL_RESULT_MAP.values()) <= set(counts)
    counts[NEW_CODE] = 5
    assert empty_final_counts()[NEW_CODE] == 0


def test_excluded_group_holds_both_codes():
    assert EXCLUDED_FINAL_RESULTS == ("excluded", NEW_CODE)


def test_my_stats_counts_new_code_separately(
    client, db_session, make_reviewer, make_building
):
    _, reviewer, headers = make_reviewer()
    b1 = make_building(reviewer_id=reviewer.id)
    b2 = make_building(reviewer_id=reviewer.id)
    b3 = make_building(reviewer_id=reviewer.id)
    b1.final_result = "excluded"
    b2.final_result = NEW_CODE
    b3.final_result = NEW_CODE
    db_session.commit()

    res = client.get("/api/buildings/my-stats", headers=headers)

    assert res.status_code == 200
    final_counts = res.json()["final_counts"]
    assert final_counts["excluded"] == 1
    assert final_counts[NEW_CODE] == 2
