"""최종판정 반영(`final_result_sheet_apply`)을 되돌리는 엔진.

반영 스크립트가 남긴 되돌리기 파일을 읽어 final_result 와 current_phase 를
이전 값으로 복원한다.

복원 값과 견줄 수정 시각은 반영 때의 감사 로그(before_data, after_data)에서 읽는다.
되돌리기 파일은 그 로그와 대조만 한다. 파일 값으로 복원하지 않는다.
- 되돌리기 파일의 실행 식별 값(run_id)으로 남은 감사 로그 전체를 먼저 읽는다.
  아래 중 하나라도 있으면 되돌리지 않는다.
  - 파일에 있는데 그 실행의 감사 로그가 없는 동, DB 에 없는 관리번호
  - 그 실행의 감사 로그가 있는데 파일에 없는 동(파일에서 행이 빠졌다)
  - 한 동에 그 실행의 감사 로그가 2건 이상
  - 파일의 이전 값·반영 값·반영 직후 수정 시각이 감사 로그와 다른 동
  - 이전 진행 단계가 빈 동(단계 전환 이력을 남길 수 없다)
- 반영 뒤 다른 수정이 생긴 동은 덮어쓰지 않고 수만 센다. 아래 중 하나면 다른 수정으로 본다.
  - 지금 판정이 반영한 값과 다르거나, 지금 단계가 completed 가 아니다.
  - 지금 updated_at 이 반영 직후 값과 다르다(모델을 거친 모든 수정은 updated_at 을 바꾼다).
  - 반영 때의 감사 로그보다 id 가 큰 그 동의 감사 로그가 있다(보조 조건).
  단계 전환 이력의 시각 비교는 쓰지 않는다. PostgreSQL 의 now() 는 트랜잭션 시작 시각이어서
  반영 전의 전환을 반영 뒤의 것으로 잘못 볼 수 있다. 단계 변경은 updated_at 비교가 잡는다.
  한계: ORM 을 거치지 않은 직접 SQL 수정은 updated_at 을 바꾸지 않으면 잡지 못한다.
- 복구 사실은 감사 로그(`ledger_final_result_rollback`)와 단계 전환 이력에 남긴다.
  반영 때의 감사 로그와 이력은 지우지 않는다.
- 복구 뒤(커밋 전) DB 에서 다시 읽어 동별 값과 동별 기록을 확인한다. 다르면 예외를 낸다.
- commit/rollback 은 호출자가 한다.
"""

import csv
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from engines.final_result_sheet_apply import (
    APPLIED_UPDATED_AT_KEY,
    COMPLETED_PHASE,
    QUERY_CHUNK_SIZE,
    RUN_ID_KEY,
    FinalResultSheetError,
    building_columns_only,
    fetch_run_audits,
    is_blank_phase,
    lock_run_id,
    require_run_id,
    run_id_in_use,
    set_lock_timeout,
    timestamp_text,
    verify_run_records,
)
from engines.ledger_phase_compare import FINAL_RESULT_AUDIT_ACTION, RUN_REASON_MARK
from models.audit_log import AuditLog
from models.building import Building
from models.phase_transition_log import PhaseTransitionLog
from services.audit import log_action

ROLLBACK_AUDIT_ACTION = "ledger_final_result_rollback"
ROLLBACK_REASON_SOURCE = "final_result_sheet_rollback"
ROLLBACK_RUN_ID_PREFIX = "rb"
ROLLBACK_TRIGGER = "import"
BUILDING_TARGET_TYPE = "building"
SOURCE_RUN_ID_KEY = "source_run_id"
ROLLBACK_CSV_HEADER = [
    "run_id", "mgmt_no", "before_final_result", "before_current_phase", "after_final_result", "applied_updated_at",
]


@dataclass(frozen=True)
class RollbackRow:
    mgmt_no: str
    before_final_result: str | None
    before_current_phase: str | None
    after_final_result: str
    applied_updated_at: str | None


def read_rollback_csv(path: str | Path) -> tuple[str, list[RollbackRow]]:
    """되돌리기 파일을 읽어 (반영 실행 식별 값, 행 목록)을 준다."""
    with Path(path).open(encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header != ROLLBACK_CSV_HEADER:
            raise FinalResultSheetError("되돌리기 파일의 머리글이 맞지 않다")
        run_ids: set[str] = set()
        rows: list[RollbackRow] = []
        seen: set[str] = set()
        for line_number, record in enumerate(reader, start=2):
            if len(record) != len(ROLLBACK_CSV_HEADER):
                raise FinalResultSheetError(f"되돌리기 파일의 칸 수가 맞지 않다 ({line_number}행)")
            run_id, mgmt_no, before_final, before_phase, after_final, applied_updated_at = record
            if not mgmt_no or not after_final:
                raise FinalResultSheetError(f"되돌리기 파일에 빈 관리번호 또는 빈 반영 값이 있다 ({line_number}행)")
            if mgmt_no in seen:
                raise FinalResultSheetError(f"되돌리기 파일에 관리번호가 중복된다 ({line_number}행)")
            seen.add(mgmt_no)
            run_ids.add(run_id)
            rows.append(RollbackRow(
                mgmt_no=mgmt_no,
                before_final_result=before_final or None,
                before_current_phase=before_phase or None,
                after_final_result=after_final,
                applied_updated_at=applied_updated_at or None,
            ))
    if not rows:
        raise FinalResultSheetError("되돌리기 파일에 행이 없다")
    if len(run_ids) != 1:
        raise FinalResultSheetError(f"되돌리기 파일의 실행 식별 값이 하나가 아니다 ({len(run_ids)}개)")
    return require_run_id(run_ids.pop()), rows


def _chunks(values: list, size: int = QUERY_CHUNK_SIZE):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _buildings_with_later_audits(db: Session, source_audits: dict[int, AuditLog]) -> set[int]:
    """반영 때의 감사 로그보다 id 가 큰 감사 로그가 있는 동의 building.id (보조 조건)."""
    later: set[int] = set()
    for chunk in _chunks(sorted(source_audits)):
        audits = db.query(AuditLog.target_id, AuditLog.id).filter(
            AuditLog.target_type == BUILDING_TARGET_TYPE, AuditLog.target_id.in_(chunk),
        )
        for target_id, audit_id in audits:
            if audit_id > source_audits[target_id].id:
                later.add(target_id)
    return later


def _csv_matches_audit(row: RollbackRow, audit: AuditLog) -> bool:
    """파일의 행이 반영 때의 감사 로그와 같은지. 빈 칸은 NULL·빈 문자열 모두와 같다고 본다."""
    before, after = audit.before_data or {}, audit.after_data or {}
    applied_updated_at = after.get(APPLIED_UPDATED_AT_KEY)
    return (
        after.get("mgmt_no") == row.mgmt_no
        and (before.get("final_result") or None) == row.before_final_result
        and (before.get("current_phase") or None) == row.before_current_phase
        and after.get("final_result") == row.after_final_result
        and bool(applied_updated_at)
        and applied_updated_at == row.applied_updated_at
    )


def plan_rollback(
    db: Session,
    rows: list[RollbackRow],
    *,
    source_run_id: str,
    rollback_run_id: str | None,
    actor_user_id: int | None,
    apply: bool,
    skipped_out: list[str] | None = None,
    lock_timeout_seconds: float | None = None,
) -> dict[str, object]:
    """되돌릴 수 있는 동을 세고, apply 이면 이전 값으로 복원한다.

    skipped_out 을 주면 다른 수정이 생겨 건너뛴 동의 관리번호를 거기에 담는다.
    """
    source_run_id = require_run_id(source_run_id)
    if apply:
        rollback_run_id = require_run_id(rollback_run_id)
        if rollback_run_id == source_run_id:
            raise FinalResultSheetError("되돌리기 실행 식별 값이 반영 실행 식별 값과 같다")
        set_lock_timeout(db, lock_timeout_seconds)
        lock_run_id(db, rollback_run_id)
        if run_id_in_use(db, rollback_run_id):
            raise FinalResultSheetError(f"이미 쓰인 실행 식별 값이다: {rollback_run_id}")

    building_map: dict[str, Building] = {}
    for chunk in _chunks(sorted(row.mgmt_no for row in rows)):
        query = db.query(Building).options(building_columns_only()).filter(Building.mgmt_no.in_(chunk))
        if apply:
            query = query.populate_existing().with_for_update()
        for building in query.all():
            building_map[building.mgmt_no] = building

    # 반영 실행의 감사 로그 전체 (파일에 있는 동으로 좁히지 않는다 — 파일에서 빠진 행을 찾기 위함).
    all_source_audits = fetch_run_audits(db, action=FINAL_RESULT_AUDIT_ACTION, run_id=source_run_id)
    per_building = Counter(audit.target_id for audit in all_source_audits)
    duplicate_source_records = sum(1 for count in per_building.values() if count != 1)
    source_audits = {audit.target_id: audit for audit in all_source_audits}
    csv_building_ids = {building.id for building in building_map.values()}
    not_in_csv = len(set(source_audits) - csv_building_ids)
    later = _buildings_with_later_audits(
        db, {bid: audit for bid, audit in source_audits.items() if bid in csv_building_ids},
    )

    missing_db = no_source_record = csv_mismatch = phase_to_restore = phase_blank_before = 0
    # (동, 복원할 판정, 복원할 단계, 반영한 판정). 복원 값은 감사 로그의 before_data 그대로다.
    targets: list[tuple[Building, str | None, str | None, str]] = []
    skipped: list[str] = []
    for row in rows:
        building = building_map.get(row.mgmt_no)
        if building is None:
            missing_db += 1
            continue
        audit = source_audits.get(building.id)
        if audit is None:
            no_source_record += 1
            continue
        if not _csv_matches_audit(row, audit):
            csv_mismatch += 1
            continue
        before, after = audit.before_data or {}, audit.after_data or {}
        before_final, before_phase, after_final = (
            before.get("final_result"), before.get("current_phase"), after["final_result"],
        )
        changed = (
            building.final_result != after_final
            or building.current_phase != COMPLETED_PHASE
            or timestamp_text(building.updated_at) != after[APPLIED_UPDATED_AT_KEY]
            or building.id in later
        )
        if changed:
            skipped.append(row.mgmt_no)
            continue
        if is_blank_phase(before_phase):
            phase_blank_before += 1
        if before_phase != COMPLETED_PHASE:
            phase_to_restore += 1
        targets.append((building, before_final, before_phase, after_final))

    summary: dict[str, object] = {
        "source_run_id": source_run_id,
        "total_rows": len(rows),
        "source_records": len(all_source_audits),
        "missing_db": missing_db,
        "no_source_record": no_source_record,
        "not_in_csv": not_in_csv,
        "duplicate_source_records": duplicate_source_records,
        "csv_mismatch": csv_mismatch,
        "restorable": len(targets),
        "phase_to_restore": phase_to_restore,
        "phase_blank_before": phase_blank_before,
        "skipped_changed": len(skipped),
        "restored": 0,
        "applied": False,
    }
    if skipped_out is not None:
        skipped_out.extend(skipped)
    if not apply:
        return summary
    if missing_db or no_source_record or not_in_csv or duplicate_source_records or csv_mismatch:
        raise FinalResultSheetError(
            f"되돌릴 수 없다: DB 에 없는 관리번호 {missing_db}건, 반영 실행 기록이 없는 동 {no_source_record}건, "
            f"파일에 없는 반영 기록 {not_in_csv}건, 반영 기록이 여러 건인 동 {duplicate_source_records}건, "
            f"파일 값이 반영 기록과 다른 동 {csv_mismatch}건"
        )
    if phase_blank_before:
        # 단계 전환 이력의 to_phase 는 빈 값을 받지 않는다. 이력 없이 되돌리지 않는다.
        raise FinalResultSheetError(f"되돌릴 수 없다: 이전 진행 단계가 빈 동 {phase_blank_before}건")

    for building, before_final, before_phase, after_final in targets:
        building.final_result = before_final
        building.current_phase = before_phase
        if before_phase != COMPLETED_PHASE:
            db.add(PhaseTransitionLog(
                building_id=building.id,
                mgmt_no=building.mgmt_no,
                from_phase=COMPLETED_PHASE,
                to_phase=before_phase,
                trigger=ROLLBACK_TRIGGER,
                actor_user_id=actor_user_id,
                reason=f"{ROLLBACK_REASON_SOURCE}:of:{source_run_id}{RUN_REASON_MARK}{rollback_run_id}",
            ))
        log_action(
            db,
            actor_user_id,
            ROLLBACK_AUDIT_ACTION,
            BUILDING_TARGET_TYPE,
            building.id,
            before_data={
                "mgmt_no": building.mgmt_no,
                "current_phase": COMPLETED_PHASE,
                "final_result": after_final,
            },
            after_data={
                "mgmt_no": building.mgmt_no,
                "current_phase": before_phase,
                "final_result": before_final,
                RUN_ID_KEY: rollback_run_id,
                SOURCE_RUN_ID_KEY: source_run_id,
            },
        )

    # 세션의 객체가 아니라 DB 에 쓴 값을 다시 읽어 견준다.
    db.flush()
    expected = {building.mgmt_no: (before_final, before_phase) for building, before_final, before_phase, _ in targets}
    seen = mismatched_after = 0
    for chunk in _chunks(sorted(expected)):
        restored_rows = db.query(Building.mgmt_no, Building.final_result, Building.current_phase).filter(
            Building.mgmt_no.in_(chunk)
        )
        for mgmt_no, final_result, current_phase in restored_rows:
            seen += 1
            if (final_result, current_phase) != expected[mgmt_no]:
                mismatched_after += 1
    mismatched_after += len(expected) - seen
    if mismatched_after:
        raise FinalResultSheetError(f"복구 뒤 값이 이전 값과 다른 동 {mismatched_after}건")
    audit_rows, transition_rows = verify_run_records(
        db,
        action=ROLLBACK_AUDIT_ACTION,
        run_id=rollback_run_id,
        expected={
            building.id: (after_final, COMPLETED_PHASE, before_final, before_phase)
            for building, before_final, before_phase, after_final in targets
        },
    )
    summary["restored"] = len(targets)
    summary["mismatched_after"] = mismatched_after
    summary["run_id"] = rollback_run_id
    summary["audit_rows"] = audit_rows
    summary["transition_rows"] = transition_rows
    summary["applied"] = True
    return summary
