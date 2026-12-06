"""통합 보완대장 「최종 판정결과」 열의 최종판정을 DB 에 반영하는 엔진.

`ledger_phase_compare.apply_final_results_from_ledger` 는 통합 관리대장 CW열을 읽는다.
이 엔진은 통합 보완대장에서 머리글이 「최종 판정결과」인 열을 찾아 읽는다.
반영 자체는 같은 함수(`_apply_final_result_update`)를 써서 final_result,
current_phase(completed), 단계 전환 이력, 감사 로그를 함께 쓴다.

- 대응 값이 없는 표기, DB 에 없는 관리번호, 관리번호가 빈 판정 행이 하나라도 있으면 반영하지 않는다.
- 판정이 이미 같은 건은 건드리지 않는다(단계가 completed 가 아니어도 그대로 두고 수만 센다).
- 반영할 때는 시트의 모든 건을 잠그고(FOR UPDATE) 한 번 읽은 값으로 견주기·반영·이전 값 기록을 모두 한다.
  판정이 같은 건도 커밋까지 잠긴다. 1회 반영용이므로 사용이 적은 시간에 실행한다.
- 반영 뒤(커밋 전) DB 에서 다시 읽어 아래를 확인한다. 하나라도 다르면 예외를 낸다.
  - 시트에 있는 건의 판정별 건수가 엑셀과 같다.
  - 관리번호마다 판정이 엑셀과 같다.
  - 반영 대상의 진행 단계가 모두 completed 다.
  - 이번 실행 식별 값(run_id)의 감사 로그가 바뀐 동마다 정확히 1건이고 이전·새 값이 맞다.
  - 이번 실행 식별 값의 단계 전환 이력이 단계가 바뀐 동마다 정확히 1건이고 앞·뒤 단계가 맞다.
- 진행 단계가 빈 동이 반영 대상에 있으면 반영하지 않는다(이력을 남기며 되돌릴 수 없다).
- 건축물에서는 관리번호, 최종판정, 진행 단계, 수정 시각 칸만 읽는다. 이름·지번 칸은 읽지 않는다.
- commit/rollback 은 호출자가 한다.
"""

import re
import secrets
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from sqlalchemy import create_engine, func, text
from sqlalchemy.orm import Session, load_only, sessionmaker

import database
from config import settings

from engines.ledger_phase_compare import (
    DATA_START_ROW,
    FINAL_RESULT_AUDIT_ACTION,
    RUN_REASON_MARK,
    SUPPLEMENT_SHEET_NAME,
    _apply_final_result_update,
    _normalize_text,
    _parse_final_result,
    _text_cell_value,
)
from models.audit_log import AuditLog
from models.building import Building
from models.phase_transition_log import PhaseTransitionLog

FINAL_RESULT_HEADER = "최종 판정결과"
MGMT_NO_COLUMN_INDEX = 0  # A열
REASON_SOURCE = "final_result_sheet_apply"
QUERY_CHUNK_SIZE = 1000
COMPLETED_PHASE = "completed"
RUN_ID_PREFIX = "fr"
# LIKE 검색과 파일 기록에 안전한 글자만 허용한다 (밑줄·퍼센트 제외).
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9-]{8,64}$")
RUN_ID_KEY = "run_id"
APPLIED_UPDATED_AT_KEY = "applied_updated_at"
POSTGRESQL_DIALECT = "postgresql"
MIN_LOCK_TIMEOUT_MS = 1
SQLITE_URL_PREFIX = "sqlite"
# psycopg2 에서 UPDATE 묶음을 여러 문장씩 한 번에 보낸다 (기본값은 문장마다 왕복한다).
BATCH_EXECUTEMANY_MODE = "values_plus_batch"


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
    """반영 대상 한 건의 이전 값과 새 값 (되돌리기 기록용).

    applied_updated_at 은 반영 직후 그 행의 updated_at 이다.
    되돌리기가 이 값과 지금 값을 견주어 반영 뒤의 다른 수정을 찾는다.
    """

    mgmt_no: str
    before_final_result: str | None
    before_current_phase: str | None
    after_final_result: str
    applied_updated_at: str | None = None


def script_session_factory():
    """반영·되돌리기 스크립트용 세션 팩토리.

    PostgreSQL 에서는 UPDATE 묶음을 여러 문장씩 한 번에 보내는 전용 엔진을 쓴다.
    1,290동 반영의 DB 왕복이 2,600여 회에서 수십 회로 줄어 잠금 유지 시간이 줄어든다.
    이 방식은 UPDATE 가 맞춘 행 수를 드라이버가 알려 주지 않는다. 그래서 반영 뒤
    DB 에서 다시 읽는 검산(관리번호별 값, 동별 기록)이 반드시 뒤따라야 한다.
    """
    url = settings.sqlalchemy_database_url
    if url.startswith(SQLITE_URL_PREFIX):
        return database.SessionLocal
    engine = create_engine(url, pool_pre_ping=True, executemany_mode=BATCH_EXECUTEMANY_MODE)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def building_columns_only():
    """건축물에서 읽을 칸을 좁힌다 (id 는 자동 포함). 이름·지번 같은 칸은 읽지 않는다."""
    return load_only(
        Building.mgmt_no, Building.final_result, Building.current_phase, Building.updated_at, raiseload=True,
    )


def make_run_id(prefix: str = RUN_ID_PREFIX) -> str:
    """실행 식별 값을 만든다. 예: fr-20261206-031500-9f3a1c2b"""
    return f"{prefix}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"


def require_run_id(run_id: str | None) -> str:
    if not run_id or not RUN_ID_PATTERN.fullmatch(run_id):
        raise FinalResultSheetError("실행 식별 값이 없거나 형식이 맞지 않다 (영문·숫자·하이픈 8~64자)")
    return run_id


def timestamp_text(value: datetime | None) -> str | None:
    """시각을 견줄 수 있는 글자로 바꾼다. 시간대가 있으면 UTC 로 맞춘다."""
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def is_blank_phase(phase: str | None) -> bool:
    """진행 단계가 비었는지 (NULL, 빈 문자열, 공백만 있는 값)."""
    return not (phase or "").strip()


def _run_audit_filter(action: str | None, run_id: str):
    conditions = [AuditLog.after_data[RUN_ID_KEY].as_string() == run_id]
    if action is not None:
        conditions.append(AuditLog.action == action)
    return conditions


def run_id_in_use(db: Session, run_id: str) -> bool:
    """이 실행 식별 값이 어떤 동작의 감사 로그나 단계 전환 이력에든 이미 쓰였는지."""
    return bool(count_run_audit_rows(db, action=None, run_id=run_id) or count_run_transition_rows(db, run_id=run_id))


def _run_transition_filter(run_id: str):
    return PhaseTransitionLog.reason.endswith(f"{RUN_REASON_MARK}{run_id}", autoescape=True)


def count_run_audit_rows(db: Session, *, action: str | None, run_id: str) -> int:
    """감사 로그에서 after_data.run_id 가 run_id 인 행의 수. action 이 None 이면 동작을 가리지 않는다."""
    return db.query(func.count(AuditLog.id)).filter(*_run_audit_filter(action, run_id)).scalar() or 0


def count_run_transition_rows(db: Session, *, run_id: str) -> int:
    """단계 전환 이력에서 reason 이 이 실행 식별 값으로 끝나는 행의 수."""
    return db.query(func.count(PhaseTransitionLog.id)).filter(_run_transition_filter(run_id)).scalar() or 0


def fetch_run_audits(db: Session, *, action: str, run_id: str) -> list[AuditLog]:
    """이 실행 식별 값으로 남은 감사 로그 전부."""
    return db.query(AuditLog).filter(*_run_audit_filter(action, run_id)).all()


def fetch_run_transitions(db: Session, *, run_id: str) -> list[PhaseTransitionLog]:
    """이 실행 식별 값으로 남은 단계 전환 이력 전부."""
    return db.query(PhaseTransitionLog).filter(_run_transition_filter(run_id)).all()


def verify_run_records(
    db: Session,
    *,
    action: str,
    run_id: str,
    expected: dict[int, tuple[str | None, str | None, str | None, str | None]],
) -> tuple[int, int]:
    """이 실행의 기록이 동마다 맞게 남았는지 DB 에서 다시 읽어 확인한다.

    expected: building.id -> (이전 판정, 이전 단계, 새 판정, 새 단계)
    - 감사 로그: expected 의 동마다 정확히 1건. before_data·after_data 의 판정과 단계가 같다.
    - 단계 전환 이력: 단계가 바뀐 동마다 정확히 1건. from_phase·to_phase 가 같다.
    돌려주는 값: (감사 로그 수, 단계 전환 이력 수). 다르면 예외를 낸다.
    """
    audits = fetch_run_audits(db, action=action, run_id=run_id)
    audit_ids = Counter(audit.target_id for audit in audits)
    bad_audits = sum(1 for count in audit_ids.values() if count != 1) + len(set(expected) ^ set(audit_ids))
    for audit in audits:
        want = expected.get(audit.target_id)
        if want is None or audit_ids[audit.target_id] != 1:
            continue
        before, after = audit.before_data or {}, audit.after_data or {}
        got = (before.get("final_result"), before.get("current_phase"), after.get("final_result"), after.get("current_phase"))
        if got != want:
            bad_audits += 1
    if bad_audits:
        raise FinalResultSheetError(f"이번 실행의 감사 로그가 동별로 맞지 않다: {bad_audits}건")

    phase_expected = {bid: (want[1], want[3]) for bid, want in expected.items() if want[1] != want[3]}
    transitions = fetch_run_transitions(db, run_id=run_id)
    transition_ids = Counter(log.building_id for log in transitions)
    bad_transitions = (
        sum(1 for count in transition_ids.values() if count != 1) + len(set(phase_expected) ^ set(transition_ids))
    )
    for log in transitions:
        want_phase = phase_expected.get(log.building_id)
        if want_phase is None or transition_ids[log.building_id] != 1:
            continue
        if (log.from_phase, log.to_phase) != want_phase:
            bad_transitions += 1
    if bad_transitions:
        raise FinalResultSheetError(f"이번 실행의 단계 전환 이력이 동별로 맞지 않다: {bad_transitions}건")
    return len(audits), len(transitions)


def set_lock_timeout(db: Session, seconds: float | None) -> bool:
    """이 트랜잭션의 잠금 대기 제한을 건다. PostgreSQL 에서만 적용한다. 적용했으면 True."""
    if seconds is None:
        return False
    milliseconds = int(seconds * 1000)
    if milliseconds < MIN_LOCK_TIMEOUT_MS:
        # 0 은 PostgreSQL 에서 「제한 없음」이다. 받지 않는다.
        raise FinalResultSheetError(f"잠금 대기 제한은 {MIN_LOCK_TIMEOUT_MS}ms 이상이어야 한다")
    if db.get_bind().dialect.name != POSTGRESQL_DIALECT:
        return False
    db.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": f"{milliseconds}ms"})
    return True


def lock_run_id(db: Session, run_id: str) -> bool:
    """같은 실행 식별 값의 동시 실행을 막는다(트랜잭션 끝까지). PostgreSQL 에서만 적용한다."""
    if db.get_bind().dialect.name != POSTGRESQL_DIALECT:
        return False
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:run_id))"), {"run_id": run_id})
    return True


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
    run_id: str | None = None,
    changes_out: list[FinalResultChange] | None = None,
    lock_timeout_seconds: float | None = None,
) -> dict[str, object]:
    """엑셀 판정과 DB 를 견주어 건수를 세고, apply 이면 바뀔 건을 반영한다.

    changes_out 을 주면 바뀌는 건의 이전 값과 새 값을 거기에 담는다.
    apply 일 때는 견준 값과 반영 대상이 어긋나지 않도록 대상 행을 잠그고 읽는다.
    apply 에는 run_id 가 필요하다. 이미 쓰인 run_id 는 받지 않는다.
    """
    if apply:
        run_id = require_run_id(run_id)
        set_lock_timeout(db, lock_timeout_seconds)
        lock_run_id(db, run_id)
        if run_id_in_use(db, run_id):
            raise FinalResultSheetError(f"이미 쓰인 실행 식별 값이다: {run_id}")
    building_map: dict[str, Building] = {}
    mgmt_nos = sorted(sheet.rows)
    for start in range(0, len(mgmt_nos), QUERY_CHUNK_SIZE):
        chunk = mgmt_nos[start:start + QUERY_CHUNK_SIZE]
        query = db.query(Building).options(building_columns_only()).filter(Building.mgmt_no.in_(chunk))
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
    phase_blank_targets = 0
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
        if is_blank_phase(building.current_phase):
            phase_blank_targets += 1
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
        "phase_blank_targets": phase_blank_targets,
        "applied": False,
    }
    if not apply:
        if changes_out is not None:
            changes_out.extend(changes)
        return summary
    if unmapped or missing_db or sheet.rows_without_mgmt_no:
        raise FinalResultSheetError(
            f"반영할 수 없다: 대응 값이 없는 표기 {sum(unmapped.values())}건, "
            f"DB 에 없는 관리번호 {missing_db}건, 관리번호가 빈 판정 행 {sheet.rows_without_mgmt_no}건"
        )
    if phase_blank_targets:
        # 단계 전환 이력의 to_phase 는 빈 값을 받지 않는다. 이 동은 이력을 남기며 되돌릴 수 없으므로 반영하지 않는다.
        raise FinalResultSheetError(f"반영할 수 없다: 진행 단계가 빈 반영 대상 {phase_blank_targets}건 (되돌릴 수 없다)")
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
            run_id=run_id,
        )
    # 세션의 객체가 아니라 DB 에 쓴 값을 다시 읽어 견준다 (autoflush 가 꺼진 세션도 있다).
    db.flush()
    target_mgmt_nos = {change.mgmt_no for change in changes}
    after_by_code: Counter[str | None] = Counter()
    updated_at_by_mgmt_no: dict[str, str | None] = {}
    seen = mismatched_after = phase_mismatched_after = 0
    for start in range(0, len(mgmt_nos), QUERY_CHUNK_SIZE):
        chunk = mgmt_nos[start:start + QUERY_CHUNK_SIZE]
        reread = db.query(
            Building.mgmt_no, Building.final_result, Building.current_phase, Building.updated_at,
        ).filter(Building.mgmt_no.in_(chunk))
        for mgmt_no, code, phase, updated_at in reread:
            seen += 1
            after_by_code[code] += 1
            if code != sheet.rows[mgmt_no].code:
                mismatched_after += 1
            if mgmt_no in target_mgmt_nos:
                updated_at_by_mgmt_no[mgmt_no] = timestamp_text(updated_at)
                if phase != COMPLETED_PHASE:
                    phase_mismatched_after += 1
    mismatched_after += len(mgmt_nos) - seen  # 다시 읽었을 때 없는 관리번호도 다른 동으로 센다
    if mismatched_after:
        raise FinalResultSheetError(f"반영 뒤 관리번호별 판정이 엑셀과 다른 동 {mismatched_after}건")
    if phase_mismatched_after:
        raise FinalResultSheetError(f"반영 뒤 진행 단계가 completed 가 아닌 반영 대상 {phase_mismatched_after}건")
    if after_by_code != excel_by_code:
        raise FinalResultSheetError("반영 뒤 판정별 건수가 엑셀과 다르다")
    audit_rows, transition_rows = verify_run_records(
        db,
        action=FINAL_RESULT_AUDIT_ACTION,
        run_id=run_id,
        expected={
            building.id: (change.before_final_result, change.before_current_phase, change.after_final_result, COMPLETED_PHASE)
            for (building, _), change in zip(targets, changes)
        },
    )
    # 반영 직후의 updated_at 을 감사 로그에도 남긴다. 되돌리기는 이 값을 기준으로 뒤의 수정을 찾는다.
    updated_at_by_id = {building.id: updated_at_by_mgmt_no.get(building.mgmt_no) for building, _ in targets}
    if any(value is None for value in updated_at_by_id.values()):
        raise FinalResultSheetError("반영 직후 수정 시각을 읽지 못한 반영 대상이 있다")
    for audit in fetch_run_audits(db, action=FINAL_RESULT_AUDIT_ACTION, run_id=run_id):
        audit.after_data = {**audit.after_data, APPLIED_UPDATED_AT_KEY: updated_at_by_id[audit.target_id]}
    db.flush()
    # 묶음 UPDATE 는 맞춘 행 수를 알려 주지 않는다. 감사 로그에 쓴 시각을 DB 에서 다시 읽어 견준다.
    stored = dict(
        db.query(AuditLog.target_id, AuditLog.after_data[APPLIED_UPDATED_AT_KEY].as_string())
        .filter(*_run_audit_filter(FINAL_RESULT_AUDIT_ACTION, run_id))
        .all()
    )
    if stored != updated_at_by_id:
        bad = sum(1 for building_id, value in updated_at_by_id.items() if stored.get(building_id) != value)
        raise FinalResultSheetError(f"감사 로그의 반영 직후 수정 시각이 맞지 않는 동 {bad}건")
    if changes_out is not None:
        changes_out.extend(
            replace(change, applied_updated_at=updated_at_by_mgmt_no.get(change.mgmt_no)) for change in changes
        )
    summary["after_by_code"] = dict(after_by_code)
    summary["mismatched_after"] = mismatched_after
    summary["run_id"] = run_id
    summary["audit_rows"] = audit_rows
    summary["transition_rows"] = transition_rows
    summary["applied"] = True
    return summary
