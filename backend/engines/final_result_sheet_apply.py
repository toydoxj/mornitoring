"""통합 보완대장 「최종 판정결과」 열의 최종판정을 DB 에 반영하는 엔진.

`ledger_phase_compare.apply_final_results_from_ledger` 는 통합 관리대장 CW열을 읽는다.
이 엔진은 통합 보완대장에서 머리글이 「최종 판정결과」인 열을 찾아 읽는다.
반영 자체는 같은 함수(`_apply_final_result_update`)를 써서 final_result,
current_phase(completed), 단계 전환 이력, 감사 로그를 함께 쓴다.

- 대응 값이 없는 표기, DB 에 없는 관리번호, 관리번호가 빈 판정 행이 하나라도 있으면 반영하지 않는다.
- 판정이 이미 같은 건은 건드리지 않는다(단계가 completed 가 아니어도 그대로 두고 수만 센다).
- 반영할 때는 시트의 모든 건을 잠그고(FOR UPDATE) 한 번 읽은 값으로 견주기·반영·이전 값 기록을 모두 한다.
  판정이 같은 건도 커밋까지 잠긴다. 1회 반영용이므로 사용이 적은 시간에 실행한다.
- 반영 뒤 시트에 있는 건의 판정별 건수가 엑셀과 같은지 확인한다. 다르면 예외를 낸다.
- commit/rollback 은 호출자가 한다.
"""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from sqlalchemy import func
from sqlalchemy.orm import Session

from engines.ledger_phase_compare import (
    DATA_START_ROW,
    SUPPLEMENT_SHEET_NAME,
    _apply_final_result_update,
    _normalize_text,
    _parse_final_result,
    _text_cell_value,
)
from models.building import Building

FINAL_RESULT_HEADER = "최종 판정결과"
MGMT_NO_COLUMN_INDEX = 0  # A열
REASON_SOURCE = "final_result_sheet_apply"
QUERY_CHUNK_SIZE = 1000
COMPLETED_PHASE = "completed"


class FinalResultSheetError(ValueError):
    """시트를 읽을 수 없거나 반영 조건을 만족하지 못할 때."""


@dataclass(frozen=True)
class SheetFinalResult:
    row_number: int
    raw: str | None
    code: str | None


@dataclass(frozen=True)
class FinalResultSheet:
    sheet_name: str
    column: str
    rows: dict[str, SheetFinalResult]
    rows_without_mgmt_no: int  # 판정은 있는데 관리번호가 빈 행의 수


@dataclass(frozen=True)
class FinalResultChange:
    """반영 대상 한 건의 이전 값과 새 값 (되돌리기 기록용)."""

    mgmt_no: str
    before_final_result: str | None
    before_current_phase: str | None
    after_final_result: str


def _find_final_result_column(worksheet) -> int:
    """머리글 행(자료 시작 행 앞)에서 「최종 판정결과」 열의 0-base 위치를 찾는다."""
    target = _normalize_text(FINAL_RESULT_HEADER)
    found: set[int] = set()
    for row in worksheet.iter_rows(min_row=1, max_row=DATA_START_ROW - 1, values_only=True):
        for index, cell in enumerate(row):
            if _normalize_text(cell) == target:
                found.add(index)
    if len(found) != 1:
        raise FinalResultSheetError(
            f"시트 '{worksheet.title}'에서 머리글 '{FINAL_RESULT_HEADER}' 열을 하나로 정할 수 없다 (찾은 열 {len(found)}개)"
        )
    return found.pop()


def read_sheet_final_results(
    file_path: str | Path,
    *,
    sheet_name: str = SUPPLEMENT_SHEET_NAME,
) -> FinalResultSheet:
    """통합 보완대장에서 관리번호와 최종 판정결과를 읽는다. 시트 이름은 정확히 같아야 한다."""
    workbook = load_workbook(str(file_path), data_only=True, read_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            raise FinalResultSheetError(f"시트 '{sheet_name}'을 찾을 수 없다")
        worksheet = workbook[sheet_name]
        column_index = _find_final_result_column(worksheet)
        rows: dict[str, SheetFinalResult] = {}
        rows_without_mgmt_no = 0
        for row_number, row in enumerate(
            worksheet.iter_rows(min_row=DATA_START_ROW, values_only=True),
            start=DATA_START_ROW,
        ):
            mgmt_value = row[MGMT_NO_COLUMN_INDEX] if len(row) > MGMT_NO_COLUMN_INDEX else None
            mgmt_no = str(mgmt_value).strip() if mgmt_value is not None else ""
            raw = _text_cell_value(row[column_index] if column_index < len(row) else None)
            if not mgmt_no:
                if raw is not None:
                    rows_without_mgmt_no += 1
                continue
            if mgmt_no in rows:
                raise FinalResultSheetError(f"관리번호가 중복된다 ({row_number}행)")
            rows[mgmt_no] = SheetFinalResult(row_number=row_number, raw=raw, code=_parse_final_result(raw))
        return FinalResultSheet(
            sheet_name=worksheet.title,
            column=get_column_letter(column_index + 1),
            rows=rows,
            rows_without_mgmt_no=rows_without_mgmt_no,
        )
    finally:
        workbook.close()


def plan_final_results(
    db: Session,
    sheet: FinalResultSheet,
    *,
    actor_user_id: int | None,
    apply: bool,
    changes_out: list[FinalResultChange] | None = None,
) -> dict[str, object]:
    """엑셀 판정과 DB 를 견주어 건수를 세고, apply 이면 바뀔 건을 반영한다.

    changes_out 을 주면 바뀌는 건의 이전 값과 새 값을 거기에 담는다.
    apply 일 때는 견준 값과 반영 대상이 어긋나지 않도록 대상 행을 잠그고 읽는다.
    """
    building_map: dict[str, Building] = {}
    mgmt_nos = sorted(sheet.rows)
    for start in range(0, len(mgmt_nos), QUERY_CHUNK_SIZE):
        chunk = mgmt_nos[start:start + QUERY_CHUNK_SIZE]
        query = db.query(Building).filter(Building.mgmt_no.in_(chunk))
        if apply:
            query = query.populate_existing().with_for_update()
        for building in query.all():
            building_map[building.mgmt_no] = building
    db_total = db.query(Building.id).count()

    unmapped: Counter[str] = Counter()
    overwrite_combos: Counter[str] = Counter()
    fill_by_code: Counter[str] = Counter()
    excel_by_code: Counter[str] = Counter()
    matched = matched_not_completed = fill_blank = overwrite = missing_db = phase_to_completed = 0
    targets: list[tuple[Building, SheetFinalResult]] = []
    changes: list[FinalResultChange] = []

    for mgmt_no, row in sheet.rows.items():
        if row.code is None:
            unmapped[row.raw or "(빈칸)"] += 1
        else:
            excel_by_code[row.code] += 1
        building = building_map.get(mgmt_no)
        if building is None:
            missing_db += 1
            continue
        if row.code is None:
            continue
        if building.final_result == row.code:
            matched += 1
            if building.current_phase != COMPLETED_PHASE:
                matched_not_completed += 1
            continue
        if building.final_result:
            overwrite += 1
            overwrite_combos[f"{building.final_result} -> {row.code}"] += 1
        else:
            fill_blank += 1
            fill_by_code[row.code] += 1
        if building.current_phase != COMPLETED_PHASE:
            phase_to_completed += 1
        targets.append((building, row))
        changes.append(FinalResultChange(
            mgmt_no=mgmt_no,
            before_final_result=building.final_result,
            before_current_phase=building.current_phase,
            after_final_result=row.code,
        ))

    summary: dict[str, object] = {
        "sheet": sheet.sheet_name,
        "final_result_column": sheet.column,
        "total_rows": len(sheet.rows),
        "rows_without_mgmt_no": sheet.rows_without_mgmt_no,
        "db_total": db_total,
        "db_only": db_total - len(building_map),
        "missing_db": missing_db,
        "unmapped": dict(unmapped),
        "excel_by_code": dict(excel_by_code),
        "matched": matched,
        "matched_not_completed": matched_not_completed,
        "fill_blank": fill_blank,
        "fill_by_code": dict(fill_by_code),
        "overwrite": overwrite,
        "overwrite_combos": dict(overwrite_combos),
        "to_update": len(targets),
        "phase_to_completed": phase_to_completed,
        "applied": False,
    }
    if changes_out is not None:
        changes_out.extend(changes)
    if not apply:
        return summary
    if unmapped or missing_db or sheet.rows_without_mgmt_no:
        raise FinalResultSheetError(
            f"반영할 수 없다: 대응 값이 없는 표기 {sum(unmapped.values())}건, "
            f"DB 에 없는 관리번호 {missing_db}건, 관리번호가 빈 판정 행 {sheet.rows_without_mgmt_no}건"
        )
    for building, row in targets:
        _apply_final_result_update(
            db,
            building,
            row_number=row.row_number,
            final_result=row.code,
            final_result_raw=row.raw,
            actor_user_id=actor_user_id,
            sheet_name=sheet.sheet_name,
            excel_column=sheet.column,
            reason_source=REASON_SOURCE,
        )
    # 세션의 객체가 아니라 DB 에 쓴 값을 다시 세어 견준다 (autoflush 가 꺼진 세션도 있다).
    db.flush()
    after_by_code: Counter[str | None] = Counter()
    for start in range(0, len(mgmt_nos), QUERY_CHUNK_SIZE):
        chunk = mgmt_nos[start:start + QUERY_CHUNK_SIZE]
        counted = (
            db.query(Building.final_result, func.count(Building.id))
            .filter(Building.mgmt_no.in_(chunk))
            .group_by(Building.final_result)
            .all()
        )
        for code, count in counted:
            after_by_code[code] += int(count)
    if after_by_code != excel_by_code:
        raise FinalResultSheetError("반영 뒤 판정별 건수가 엑셀과 다르다")
    summary["after_by_code"] = dict(after_by_code)
    summary["applied"] = True
    return summary
