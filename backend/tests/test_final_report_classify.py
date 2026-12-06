"""최종보고 분석 분류 규칙 테스트 (pandas 없이 실행)."""

from scripts.final_report import classify as C


def test_structure_group():
    assert C.structure_group("일반철골구조") == C.STRUCT_STEEL
    assert C.structure_group("경량철골구조") == C.STRUCT_LIGHT_STEEL
    assert C.structure_group("공업화박판강구조(PEB)") == C.STRUCT_LIGHT_STEEL
    assert C.structure_group("철골철근콘크리트구조") == C.STRUCT_SRC
    assert C.structure_group("철근콘크리트구조") == C.STRUCT_RC
    assert C.structure_group("일반목구조") == C.STRUCT_OTHER
    assert C.structure_group(None) == C.STRUCT_OTHER


def test_area_and_floor_bands():
    assert C.area_band(None) is None
    assert C.area_band(199.9) == "200㎡ 미만"
    assert C.area_band(200) == "200~500㎡"
    assert C.area_band(999) == "500~1,000㎡"
    assert C.area_band(2999) == "1,000~3,000㎡"
    assert C.area_band(3000) == C.AREA_TOP_LABEL
    assert C.floor_band(None) is None
    assert C.floor_band(2) == "1~2층"
    assert C.floor_band(5) == "3~5층"
    assert C.floor_band(6) == C.FLOOR_TOP_LABEL


def test_struct_engineer_blank_markers():
    # 관리대장의 '-' 는 미참여 표기다 (843동이 '-' 로 기재됨).
    assert C.has_struct_engineer("-", "-") is False
    assert C.has_struct_engineer(None, " ") is False
    assert C.has_struct_engineer("없음", None) is False
    assert C.has_struct_engineer("-", "홍길동") is True
    assert C.has_struct_engineer("㈜구조", None) is True


def test_batch_label():
    assert C.batch_label("2026-0262") == "1차수"
    assert C.batch_label("2026-5047") == "5차수"
    assert C.batch_label("bad") == C.UNKNOWN


def test_label_indicators():
    assert C.label_indicators("풍하중", "", "오류") == {"load_error", "wind"}
    # 추가제출 요구는 하중 구체오류가 아니다
    assert C.label_indicators("풍하중", "", "추가·보완제출") == set()
    assert C.label_indicators("보", "", "미확보") == {"member_capacity"}
    # 접합부는 부재 내력 미확보가 아니라 접합부 지표로 센다
    assert C.label_indicators("접합부", "", "미확보") == {"connection"}
    assert C.label_indicators("구조계산서", "구조도면", "불일치") == {"doc_mismatch"}
    assert C.label_indicators("구조계산서", "", "불일치") == set()
    assert C.label_indicators("구조도면", "", "누락") == {"doc_gap"}
    assert C.label_indicators("지진하중", "", "재검토요망") == {"load_error", "seismic"}
    assert C.label_indicators("기초·파일", "", "누락") == {"foundation"}


def test_anonymize_is_stable_across_runs_and_additions():
    codes = C.anonymize([3, 1, 2, None, 2], "R", "salt-a")
    assert sorted(codes) == [1, 2, 3]
    assert all(v.startswith("R-") for v in codes.values())
    assert len(set(codes.values())) == 3
    # 대상이 늘어도 기존 코드는 그대로다(12월 재실행 시 같은 코드 = 같은 대상)
    more = C.anonymize([1, 2, 3, 4], "R", "salt-a")
    assert all(more[k] == codes[k] for k in (1, 2, 3))
    # salt 가 다르면 코드가 다르다
    assert C.anonymize([1], "R", "salt-b")[1] != codes[1]


def test_doc_mismatch_requires_two_documents():
    assert C.label_indicators("구조계산서", "부재일람표", "불일치") == {"doc_mismatch"}
    assert C.label_indicators("풍하중", "보", "불일치") == set()
