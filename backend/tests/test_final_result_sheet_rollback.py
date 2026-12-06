"""최종판정 반영의 실행 식별 값, 커밋 전 검산, 되돌리기 테스트.

- 반영은 실행 식별 값(run_id)을 감사 로그와 단계 전환 이력에 남긴다.
- 반영은 커밋 전에 관리번호별 판정과 이번 실행의 기록 행 수를 DB 에서 다시 확인한다.
- 되돌리기는 판정과 진행 단계를 이전 값으로 복원하고 복구 사실을 이력·감사 로그에 남긴다.
- 반영 뒤 다른 수정이 생긴 동은 덮어쓰지 않고 수만 센다.
"""

import pytest
from openpyxl import Workbook

import engines.final_result_sheet_apply as apply_engine
from engines.final_result_sheet_apply import (
    FINAL_RESULT_AUDIT_ACTION,
    FinalResultSheetError,
    make_run_id,
    plan_final_results,
    read_sheet_final_results,
)
from engines.final_result_sheet_rollback import (
    ROLLBACK_AUDIT_ACTION,
    plan_rollback,
    read_rollback_csv,
)
from models.audit_log import AuditLog
from models.phase_transition_log import PhaseTransitionLog
from models.user import UserRole
from services.audit import log_action

SHEET = "통합 보완대장"
NEW_CODE = "excluded_no_submission"
RUN = "fr-20261206-000000-aaaa"
RUN_BACK = "rb-20261206-000001-bbbb"


def _make_xlsx(tmp_path, rows, *, header_col=7):
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.cell(row=2, column=1, value="모니터링\n관리번호")
    ws.cell(row=3, column=header_col, value="최종\n판정결과")
    for offset, (mgmt_no, verdict) in enumerate(rows):
        ws.cell(row=5 + offset, column=1, value=mgmt_no)
        ws.cell(row=5 + offset, column=header_col, value=verdict)
    path = tmp_path / "ledger.xlsx"
    wb.save(path)
    return path


def _seed(db_session, make_building):
    """빈칸 1동(단계 supplement_2), 이미 완료된 값 다름 1동, 같은 값 1동."""
    blank = make_building(mgmt_no="B-1")
    blank.current_phase = "supplement_2"
    done = make_building(mgmt_no="B-2")
    done.final_result, done.current_phase = "pass_supplement", "completed"
    same = make_building(mgmt_no="B-3")
    same.final_result, same.current_phase = "pass", "completed"
    db_session.commit()
    return blank, done, same


ROWS = [("B-1", "대상제외(미제출)"), ("B-2", "대상제외"), ("B-3", "원적합")]


def _apply(db_session, tmp_path, *, run_id=RUN, actor_user_id=None):
    changes = []
    summary = plan_final_results(
        db_session, read_sheet_final_results(_make_xlsx(tmp_path, ROWS)),
        actor_user_id=actor_user_id, apply=True, run_id=run_id, changes_out=changes,
    )
    db_session.commit()
    return summary, changes


# ── 실행 식별 값 ─────────────────────────────────────────────────────────────

def test_make_run_id_is_unique_and_safe():
    first, second = make_run_id("fr"), make_run_id("fr")

    assert first != second
    assert first.startswith("fr-")
    assert "_" not in first and "%" not in first


def test_apply_requires_valid_run_id(tmp_path, db_session, make_building):
    _seed(db_session, make_building)
    sheet = read_sheet_final_results(_make_xlsx(tmp_path, ROWS))

    with pytest.raises(FinalResultSheetError, match="실행 식별 값"):
        plan_final_results(db_session, sheet, actor_user_id=None, apply=True)
    with pytest.raises(FinalResultSheetError, match="실행 식별 값"):
        plan_final_results(db_session, sheet, actor_user_id=None, apply=True, run_id="bad_id%")
    db_session.rollback()
    assert db_session.query(AuditLog).count() == 0


def test_apply_marks_audit_and_transition_with_run_id(tmp_path, db_session, make_building):
    _seed(db_session, make_building)

    summary, _ = _apply(db_session, tmp_path)

    assert summary["run_id"] == RUN
    assert summary["audit_rows"] == 2
    assert summary["transition_rows"] == 1
    assert summary["mismatched_after"] == 0
    audits = db_session.query(AuditLog).filter(AuditLog.action == FINAL_RESULT_AUDIT_ACTION).all()
    assert {a.after_data["run_id"] for a in audits} == {RUN}
    logs = db_session.query(PhaseTransitionLog).all()
    assert [log.reason for log in logs] == [f"final_result_sheet_apply:final_result:{NEW_CODE}:run:{RUN}"]


def test_apply_counts_only_this_run_records(tmp_path, db_session, make_building):
    """같은 동작명의 과거 감사 로그가 있어도 이번 실행 행 수만 센다."""
    _, done, _ = _seed(db_session, make_building)
    log_action(
        db_session, None, FINAL_RESULT_AUDIT_ACTION, "building", done.id,
        before_data={"mgmt_no": "B-2"}, after_data={"mgmt_no": "B-2", "run_id": "fr-old-run-0001"},
    )
    log_action(
        db_session, None, FINAL_RESULT_AUDIT_ACTION, "building", done.id,
        before_data={"mgmt_no": "B-2"}, after_data={"mgmt_no": "B-2"},
    )
    db_session.commit()

    summary, _ = _apply(db_session, tmp_path)

    assert summary["audit_rows"] == 2
    assert db_session.query(AuditLog).filter(AuditLog.action == FINAL_RESULT_AUDIT_ACTION).count() == 4


def test_apply_refuses_reused_run_id(tmp_path, db_session, make_building):
    _, done, _ = _seed(db_session, make_building)
    log_action(
        db_session, None, FINAL_RESULT_AUDIT_ACTION, "building", done.id,
        before_data={"mgmt_no": "B-2"}, after_data={"mgmt_no": "B-2", "run_id": RUN},
    )
    db_session.commit()
    sheet = read_sheet_final_results(_make_xlsx(tmp_path, ROWS))

    with pytest.raises(FinalResultSheetError, match="이미 쓰인"):
        plan_final_results(db_session, sheet, actor_user_id=None, apply=True, run_id=RUN)
    db_session.rollback()
    db_session.refresh(done)
    assert done.final_result == "pass_supplement"


def test_apply_refuses_when_a_building_differs_before_commit(tmp_path, db_session, make_building, monkeypatch):
    """판정별 건수는 같아도 관리번호별 값이 다르면 커밋 전에 거부한다."""
    first = make_building(mgmt_no="X-1")
    second = make_building(mgmt_no="X-2")
    first.current_phase = second.current_phase = "preliminary"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("X-1", "원적합"), ("X-2", "보완적합")])
    real_update = apply_engine._apply_final_result_update

    def _swapped(db, building, *, final_result, **kwargs):
        wrong = "pass_supplement" if final_result == "pass" else "pass"
        return real_update(db, building, final_result=wrong, **kwargs)

    monkeypatch.setattr(apply_engine, "_apply_final_result_update", _swapped)
    with pytest.raises(FinalResultSheetError, match="관리번호별 판정이 엑셀과 다른 동 2건"):
        plan_final_results(
            db_session, read_sheet_final_results(path), actor_user_id=None, apply=True, run_id=RUN,
        )
    db_session.rollback()
    db_session.refresh(first)
    db_session.refresh(second)
    assert first.final_result is None and second.final_result is None


def test_apply_refuses_when_phase_is_not_completed_before_commit(tmp_path, db_session, make_building, monkeypatch):
    """판정은 맞아도 진행 단계가 completed 가 아니면 커밋 전에 거부한다."""
    target = make_building(mgmt_no="Y-1")
    target.current_phase = "supplement_1"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("Y-1", "원적합")])
    real_update = apply_engine._apply_final_result_update

    def _phase_left(db, building, **kwargs):
        real_update(db, building, **kwargs)
        building.current_phase = "supplement_1"

    monkeypatch.setattr(apply_engine, "_apply_final_result_update", _phase_left)
    with pytest.raises(FinalResultSheetError, match="진행 단계가 completed 가 아닌 반영 대상 1건"):
        plan_final_results(
            db_session, read_sheet_final_results(path), actor_user_id=None, apply=True, run_id=RUN,
        )
    db_session.rollback()
    db_session.refresh(target)
    assert target.final_result is None


def test_apply_refuses_when_a_building_has_no_audit_record(tmp_path, db_session, make_building, monkeypatch):
    """기록 총수는 같아도 동별 감사 로그가 맞지 않으면 커밋 전에 거부한다."""
    first = make_building(mgmt_no="Z-1")
    second = make_building(mgmt_no="Z-2")
    first.current_phase = second.current_phase = "completed"
    first.final_result = second.final_result = "pass_supplement"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("Z-1", "원적합"), ("Z-2", "원적합")])
    real_log = log_action
    import engines.ledger_phase_compare as compare_engine

    def _all_on_first(db, user_id, action, target_type, target_id, **kwargs):
        return real_log(db, user_id, action, target_type, first.id, **kwargs)

    monkeypatch.setattr(compare_engine, "log_action", _all_on_first)
    with pytest.raises(FinalResultSheetError, match="감사 로그가 동별로 맞지 않다"):
        plan_final_results(
            db_session, read_sheet_final_results(path), actor_user_id=None, apply=True, run_id=RUN,
        )
    db_session.rollback()


# ── 되돌리기 엔진 ────────────────────────────────────────────────────────────

def _write_csv(tmp_path, changes, *, run_id=RUN, name="rollback.csv"):
    from scripts.apply_final_results_sheet import _write_rollback_csv

    path = tmp_path / name
    _write_rollback_csv(changes, path, run_id=run_id)
    return path


def test_read_rollback_csv_returns_run_id_and_rows(tmp_path, db_session, make_building):
    _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)

    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))

    assert source_run_id == RUN
    assert [(r.mgmt_no, r.before_final_result, r.before_current_phase, r.after_final_result) for r in rows] == [
        ("B-1", None, "supplement_2", NEW_CODE),
        ("B-2", "pass_supplement", "completed", "excluded"),
    ]
    assert all(r.applied_updated_at for r in rows)


def test_read_rollback_csv_rejects_mixed_run_ids(tmp_path):
    path = tmp_path / "mixed.csv"
    path.write_text(
        "run_id,mgmt_no,before_final_result,before_current_phase,after_final_result,applied_updated_at\n"
        "fr-a-00000001,M-1,,preliminary,pass,2026-12-06T00:00:00\n"
        "fr-b-00000002,M-2,,preliminary,pass,2026-12-06T00:00:00\n",
        encoding="utf-8",
    )

    with pytest.raises(FinalResultSheetError, match="실행 식별 값이 하나가 아니다"):
        read_rollback_csv(path)


def test_rollback_dry_run_counts_without_changing_db(tmp_path, db_session, make_building):
    blank, done, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))

    summary = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=None, actor_user_id=None, apply=False,
    )
    db_session.rollback()

    assert summary["total_rows"] == 2
    assert summary["restorable"] == 2
    assert summary["phase_to_restore"] == 1
    assert summary["skipped_changed"] == 0
    assert summary["applied"] is False
    db_session.refresh(blank)
    assert (blank.final_result, blank.current_phase) == (NEW_CODE, "completed")
    assert db_session.query(AuditLog).filter(AuditLog.action == ROLLBACK_AUDIT_ACTION).count() == 0


def test_rollback_restores_result_phase_and_records_history(tmp_path, db_session, make_building, make_user):
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    blank, done, same = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path, actor_user_id=user.id)
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))

    summary = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK,
        actor_user_id=user.id, apply=True,
    )
    db_session.commit()

    assert summary["applied"] is True
    assert summary["restored"] == 2
    assert summary["audit_rows"] == 2
    assert summary["transition_rows"] == 1
    db_session.expire_all()
    assert (blank.final_result, blank.current_phase) == (None, "supplement_2")
    assert (done.final_result, done.current_phase) == ("pass_supplement", "completed")
    assert (same.final_result, same.current_phase) == ("pass", "completed")
    # 복구 사실이 단계 전환 이력에 남는다 (단계가 되돌아간 동만)
    back_logs = [
        log for log in db_session.query(PhaseTransitionLog).all() if log.reason.endswith(f":run:{RUN_BACK}")
    ]
    assert [(log.mgmt_no, log.from_phase, log.to_phase) for log in back_logs] == [
        ("B-1", "completed", "supplement_2"),
    ]
    assert back_logs[0].reason == f"final_result_sheet_rollback:of:{RUN}:run:{RUN_BACK}"
    # 복구 사실이 감사 로그에 남는다. 반영 때의 감사 로그는 지우지 않는다.
    audits = {
        a.after_data["mgmt_no"]: a
        for a in db_session.query(AuditLog).filter(AuditLog.action == ROLLBACK_AUDIT_ACTION).all()
    }
    assert set(audits) == {"B-1", "B-2"}
    assert audits["B-2"].user_id == user.id
    assert audits["B-2"].before_data["final_result"] == "excluded"
    assert audits["B-2"].after_data["final_result"] == "pass_supplement"
    assert audits["B-2"].after_data["run_id"] == RUN_BACK
    assert audits["B-2"].after_data["source_run_id"] == RUN
    assert audits["B-1"].after_data["current_phase"] == "supplement_2"
    assert db_session.query(AuditLog).filter(AuditLog.action == FINAL_RESULT_AUDIT_ACTION).count() == 2


def test_rollback_skips_building_whose_value_changed_after_apply(tmp_path, db_session, make_building):
    blank, done, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    done.final_result = "fail_recalculate"  # 반영 뒤 다른 경로가 판정을 바꿨다
    db_session.commit()
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))
    skipped: list[str] = []

    summary = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK,
        actor_user_id=None, apply=True, skipped_out=skipped,
    )
    db_session.commit()

    assert summary["restored"] == 1
    assert summary["skipped_changed"] == 1
    assert skipped == ["B-2"]
    db_session.expire_all()
    assert done.final_result == "fail_recalculate"
    assert (blank.final_result, blank.current_phase) == (None, "supplement_2")


def test_rollback_skips_building_with_later_audit(tmp_path, db_session, make_building):
    """값은 반영 직후와 같아도 뒤에 그 동의 감사 로그가 생겼으면 덮어쓰지 않는다."""
    blank, done, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    log_action(
        db_session, None, "update", "building", done.id,
        before_data={"mgmt_no": "B-2"}, after_data={"mgmt_no": "B-2"},
    )
    db_session.commit()
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))

    summary = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK,
        actor_user_id=None, apply=True,
    )
    db_session.commit()

    assert summary["restored"] == 1
    assert summary["skipped_changed"] == 1
    db_session.expire_all()
    assert (blank.final_result, blank.current_phase) == (None, "supplement_2")
    assert done.final_result == "excluded"


def test_rollback_refuses_rows_without_source_record(tmp_path, db_session, make_building):
    """되돌리기 파일의 실행 식별 값으로 남은 감사 로그가 없으면 반영하지 않는다."""
    blank, _, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes, run_id="fr-other-run-0009"))

    dry = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=None, actor_user_id=None, apply=False,
    )
    assert dry["no_source_record"] == 2

    with pytest.raises(FinalResultSheetError, match="되돌릴 수 없다"):
        plan_rollback(
            db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK,
            actor_user_id=None, apply=True,
        )
    db_session.rollback()
    db_session.refresh(blank)
    assert blank.final_result == NEW_CODE


def test_rollback_twice_restores_nothing_second_time(tmp_path, db_session, make_building):
    _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))
    plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK, actor_user_id=None, apply=True,
    )
    db_session.commit()

    again = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id="rb-20261206-000002-cccc",
        actor_user_id=None, apply=True,
    )
    db_session.commit()

    assert again["restored"] == 0
    assert again["skipped_changed"] == 2


# ── 되돌리기 스크립트 ────────────────────────────────────────────────────────

@pytest.fixture
def scripts(db_session, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import scripts.apply_final_results_sheet as apply_script
    import scripts.rollback_final_results_sheet as rollback_script

    factory = sessionmaker(bind=db_session.get_bind(), autocommit=False, autoflush=False)
    monkeypatch.setattr(apply_script, "SessionLocal", factory)
    monkeypatch.setattr(rollback_script, "SessionLocal", factory)
    return apply_script.main, rollback_script.main


def _apply_by_script(tmp_path, apply_main, user, rollback_csv):
    return apply_main([
        "--file", str(_make_xlsx(tmp_path, ROWS)), "--apply", "--expected-updates", "2",
        "--expected-phase-changes", "1", "--actor-user-id", str(user.id),
        "--rollback-csv", str(rollback_csv), "--run-id", RUN,
    ])


def test_scripts_apply_then_rollback_round_trip(tmp_path, db_session, make_building, make_user, scripts):
    apply_main, rollback_main = scripts
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    blank, done, _ = _seed(db_session, make_building)
    rollback_csv = tmp_path / "rollback.csv"
    assert _apply_by_script(tmp_path, apply_main, user, rollback_csv) == 0
    assert rollback_csv.read_text(encoding="utf-8").splitlines()[0] == (
        "run_id,mgmt_no,before_final_result,before_current_phase,after_final_result,applied_updated_at"
    )

    assert rollback_main(["--rollback-csv", str(rollback_csv)]) == 0  # dry 실행
    db_session.expire_all()
    assert blank.final_result == NEW_CODE

    code = rollback_main([
        "--rollback-csv", str(rollback_csv), "--apply", "--expected-restores", "2",
        "--expected-skipped", "0", "--actor-user-id", str(user.id), "--run-id", RUN_BACK,
    ])

    assert code == 0
    db_session.expire_all()
    assert (blank.final_result, blank.current_phase) == (None, "supplement_2")
    assert (done.final_result, done.current_phase) == ("pass_supplement", "completed")


def test_rollback_script_refuses_when_expected_counts_differ(tmp_path, db_session, make_building, make_user, scripts):
    apply_main, rollback_main = scripts
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    blank, done, _ = _seed(db_session, make_building)
    rollback_csv = tmp_path / "rollback.csv"
    assert _apply_by_script(tmp_path, apply_main, user, rollback_csv) == 0
    db_session.expire_all()
    done.final_result = "fail_recalculate"
    db_session.commit()

    code = rollback_main([
        "--rollback-csv", str(rollback_csv), "--apply", "--expected-restores", "2",
        "--expected-skipped", "0", "--actor-user-id", str(user.id),
    ])

    assert code == 2
    db_session.expire_all()
    assert (blank.final_result, blank.current_phase) == (NEW_CODE, "completed")
    assert db_session.query(AuditLog).filter(AuditLog.action == ROLLBACK_AUDIT_ACTION).count() == 0


def test_rollback_script_writes_skipped_list_to_new_file(tmp_path, db_session, make_building, make_user, scripts):
    apply_main, rollback_main = scripts
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    _, done, _ = _seed(db_session, make_building)
    rollback_csv = tmp_path / "rollback.csv"
    skipped_csv = tmp_path / "skipped.csv"
    assert _apply_by_script(tmp_path, apply_main, user, rollback_csv) == 0
    db_session.expire_all()
    done.final_result = "fail_recalculate"
    db_session.commit()

    code = rollback_main([
        "--rollback-csv", str(rollback_csv), "--apply", "--expected-restores", "1",
        "--expected-skipped", "1", "--actor-user-id", str(user.id), "--skipped-csv", str(skipped_csv),
    ])

    assert code == 0
    assert skipped_csv.read_text(encoding="utf-8").splitlines() == ["mgmt_no", "B-2"]


# ── 잠금 대기 제한 ───────────────────────────────────────────────────────────

def test_lock_timeout_is_skipped_on_sqlite(db_session):
    assert apply_engine.set_lock_timeout(db_session, 10) is False


def test_lock_timeout_is_set_on_postgresql():
    class _Dialect:
        name = "postgresql"

    class _Bind:
        dialect = _Dialect()

    class _FakeSession:
        def __init__(self):
            self.calls = []

        def get_bind(self):
            return _Bind()

        def execute(self, statement, params):
            self.calls.append((str(statement), params))

    fake = _FakeSession()

    assert apply_engine.set_lock_timeout(fake, 2.5) is True
    assert fake.calls == [("SELECT set_config('lock_timeout', :value, true)", {"value": "2500ms"})]
    assert apply_engine.set_lock_timeout(fake, None) is False


def test_lock_timeout_rejects_zero_or_tiny_value(db_session):
    """0ms 는 PostgreSQL 에서 「제한 없음」이므로 받지 않는다."""
    with pytest.raises(FinalResultSheetError, match="1ms 이상"):
        apply_engine.set_lock_timeout(db_session, 0.0005)
    with pytest.raises(FinalResultSheetError, match="1ms 이상"):
        apply_engine.set_lock_timeout(db_session, 0)


def test_run_id_lock_is_taken_on_postgresql_only(db_session):
    class _Dialect:
        name = "postgresql"

    class _Bind:
        dialect = _Dialect()

    class _FakeSession:
        def __init__(self):
            self.calls = []

        def get_bind(self):
            return _Bind()

        def execute(self, statement, params):
            self.calls.append((str(statement), params))

    fake = _FakeSession()

    assert apply_engine.lock_run_id(fake, RUN) is True
    assert fake.calls == [("SELECT pg_advisory_xact_lock(hashtext(:run_id))", {"run_id": RUN})]
    assert apply_engine.lock_run_id(db_session, RUN) is False


# ── 되돌리기 파일과 반영 기록의 대조 ─────────────────────────────────────────

def _rewrite_csv(path, transform):
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join([lines[0], *transform(lines[1:])]) + "\n", encoding="utf-8")


def test_rollback_refuses_csv_whose_before_value_differs_from_audit(tmp_path, db_session, make_building):
    """파일의 이전 값이 바뀌었으면 그 값으로 복원하지 않는다."""
    blank, _, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    path = _write_csv(tmp_path, changes)
    _rewrite_csv(path, lambda body: [
        line.replace("B-1,,supplement_2", "B-1,fail_recalculate,supplement_2") for line in body
    ])
    source_run_id, rows = read_rollback_csv(path)

    dry = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=None, actor_user_id=None, apply=False,
    )
    assert dry["csv_mismatch"] == 1

    with pytest.raises(FinalResultSheetError, match="파일 값이 반영 기록과 다른 동 1건"):
        plan_rollback(
            db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK, actor_user_id=None, apply=True,
        )
    db_session.rollback()
    db_session.refresh(blank)
    assert (blank.final_result, blank.current_phase) == (NEW_CODE, "completed")


def test_rollback_refuses_csv_with_a_missing_row(tmp_path, db_session, make_building):
    """파일에서 행이 빠지면 그 동을 반영 상태로 남긴 채 성공하지 않는다."""
    blank, done, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    path = _write_csv(tmp_path, changes)
    _rewrite_csv(path, lambda body: body[:-1])
    source_run_id, rows = read_rollback_csv(path)

    dry = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=None, actor_user_id=None, apply=False,
    )
    assert dry["total_rows"] == 1 and dry["source_records"] == 2 and dry["not_in_csv"] == 1

    with pytest.raises(FinalResultSheetError, match="파일에 없는 반영 기록 1건"):
        plan_rollback(
            db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK, actor_user_id=None, apply=True,
        )
    db_session.rollback()
    db_session.refresh(blank)
    assert (blank.final_result, blank.current_phase) == (NEW_CODE, "completed")


def test_rollback_skips_building_modified_without_any_log(tmp_path, db_session, make_building):
    """감사 로그·전환 이력 없이 다른 칸만 바뀐 동도 덮어쓰지 않는다 (updated_at 비교)."""
    from datetime import timedelta

    blank, done, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    db_session.refresh(done)
    done.reviewer_id = None  # 배정 해제 같은 수정. 판정과 단계는 그대로다.
    done.updated_at = done.updated_at + timedelta(seconds=5)
    db_session.commit()
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))
    skipped: list[str] = []

    summary = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK,
        actor_user_id=None, apply=True, skipped_out=skipped,
    )
    db_session.commit()

    assert summary["restored"] == 1 and summary["skipped_changed"] == 1
    assert skipped == ["B-2"]
    db_session.expire_all()
    assert done.final_result == "excluded"
    assert (blank.final_result, blank.current_phase) == (None, "supplement_2")


def test_rollback_refuses_csv_whose_applied_time_differs_from_audit(tmp_path, db_session, make_building):
    """반영 직후 수정 시각의 기준은 감사 로그다. 파일의 시각만 바꿔도 건너뛸 동을 복원하지 않는다."""
    from datetime import timedelta

    _, done, _ = _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    db_session.refresh(done)
    done.reviewer_id = None
    done.updated_at = done.updated_at + timedelta(seconds=5)
    db_session.commit()
    db_session.refresh(done)
    path = _write_csv(tmp_path, changes)
    now_text = apply_engine.timestamp_text(done.updated_at)
    _rewrite_csv(path, lambda body: [
        line.rsplit(",", 1)[0] + "," + now_text if line.split(",")[1] == "B-2" else line for line in body
    ])
    source_run_id, rows = read_rollback_csv(path)

    with pytest.raises(FinalResultSheetError, match="파일 값이 반영 기록과 다른 동 1건"):
        plan_rollback(
            db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK, actor_user_id=None, apply=True,
        )
    db_session.rollback()
    db_session.refresh(done)
    assert done.final_result == "excluded"


def test_apply_stores_applied_time_in_audit(tmp_path, db_session, make_building):
    _seed(db_session, make_building)

    _, changes = _apply(db_session, tmp_path)

    audits = db_session.query(AuditLog).filter(AuditLog.action == FINAL_RESULT_AUDIT_ACTION).all()
    by_mgmt_no = {a.after_data["mgmt_no"]: a.after_data["applied_updated_at"] for a in audits}
    assert by_mgmt_no == {c.mgmt_no: c.applied_updated_at for c in changes}
    assert all(by_mgmt_no.values())


def test_rollback_keeps_empty_string_distinct_from_null(tmp_path, db_session, make_building):
    """반영 전 판정이 빈 문자열이었으면 NULL 이 아니라 빈 문자열로 복원한다."""
    target = make_building(mgmt_no="E-1")
    target.final_result, target.current_phase = "", "supplement_1"
    db_session.commit()
    changes = []
    plan_final_results(
        db_session, read_sheet_final_results(_make_xlsx(tmp_path, [("E-1", "원적합")])),
        actor_user_id=None, apply=True, run_id=RUN, changes_out=changes,
    )
    db_session.commit()
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))

    summary = plan_rollback(
        db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK, actor_user_id=None, apply=True,
    )
    db_session.commit()

    assert summary["restored"] == 1
    db_session.expire_all()
    assert target.final_result == "" and target.current_phase == "supplement_1"


def test_rollback_refuses_run_id_used_by_an_apply(tmp_path, db_session, make_building):
    """되돌리기 실행 식별 값으로 다른 반영의 식별 값을 다시 쓸 수 없다."""
    _seed(db_session, make_building)
    _, changes = _apply(db_session, tmp_path)
    other = make_building(mgmt_no="O-1")
    other.final_result, other.current_phase = "pass", "completed"
    db_session.commit()
    other_run = "fr-20261206-000009-zzzz"
    plan_final_results(
        db_session, read_sheet_final_results(_make_xlsx(tmp_path, [("O-1", "보완적합")])),
        actor_user_id=None, apply=True, run_id=other_run,
    )
    db_session.commit()
    source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))

    with pytest.raises(FinalResultSheetError, match="이미 쓰인"):
        plan_rollback(
            db_session, rows, source_run_id=source_run_id, rollback_run_id=other_run, actor_user_id=None, apply=True,
        )
    db_session.rollback()


def test_apply_treats_whitespace_phase_as_blank(tmp_path, db_session, make_building):
    target = make_building(mgmt_no="W-9")
    target.current_phase = " "
    db_session.commit()
    sheet = read_sheet_final_results(_make_xlsx(tmp_path, [("W-9", "원적합")]))

    with pytest.raises(FinalResultSheetError, match="진행 단계가 빈 반영 대상 1건"):
        plan_final_results(db_session, sheet, actor_user_id=None, apply=True, run_id=RUN)
    db_session.rollback()


def test_scripts_hide_sql_parameters_on_db_error(tmp_path, db_session, make_building, make_user, scripts, monkeypatch, capsys):
    """DB 오류 전문에는 관리번호 목록이 들어 있다. 드라이버 메시지만 출력한다."""
    from sqlalchemy.exc import OperationalError

    import scripts.apply_final_results_sheet as apply_script
    import scripts.rollback_final_results_sheet as rollback_script

    apply_main, rollback_main = scripts
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    _seed(db_session, make_building)
    rollback_csv = tmp_path / "rollback.csv"
    assert _apply_by_script(tmp_path, apply_main, user, rollback_csv) == 0

    def _lock_timeout(*args, **kwargs):
        raise OperationalError("SELECT ... FOR UPDATE", {"mgmt_no_1": ["B-1", "B-2"]}, Exception("lock timeout" + chr(10) + "DETAIL: Failing row contains (B-1)"))

    monkeypatch.setattr(apply_script, "plan_final_results", _lock_timeout)
    monkeypatch.setattr(rollback_script, "plan_rollback", _lock_timeout)
    capsys.readouterr()

    apply_code = apply_main([
        "--file", str(_make_xlsx(tmp_path, ROWS)), "--apply", "--expected-updates", "0",
        "--expected-phase-changes", "0", "--actor-user-id", str(user.id),
        "--rollback-csv", str(tmp_path / "second.csv"),
    ])
    rollback_code = rollback_main([
        "--rollback-csv", str(rollback_csv), "--apply", "--expected-restores", "2",
        "--expected-skipped", "0", "--actor-user-id", str(user.id),
    ])

    captured = capsys.readouterr()
    assert (apply_code, rollback_code) == (3, 3)
    assert "lock timeout" in captured.err
    assert "B-1" not in captured.err and "B-1" not in captured.out
    assert not (tmp_path / "second.csv").exists()


# ── 읽는 칸의 범위 ───────────────────────────────────────────────────────────

def test_engines_do_not_read_name_or_address_columns(tmp_path, db_session, make_building):
    """dry 실행, 반영, 되돌리기는 건축물 이름·지번 같은 칸을 읽지 않는다."""
    from sqlalchemy import event

    _seed(db_session, make_building)
    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    bind = db_session.get_bind()
    event.listen(bind, "before_cursor_execute", _record)
    try:
        sheet = read_sheet_final_results(_make_xlsx(tmp_path, ROWS))
        plan_final_results(db_session, sheet, actor_user_id=None, apply=False)
        db_session.rollback()
        _, changes = _apply(db_session, tmp_path)
        source_run_id, rows = read_rollback_csv(_write_csv(tmp_path, changes))
        plan_rollback(
            db_session, rows, source_run_id=source_run_id, rollback_run_id=RUN_BACK, actor_user_id=None, apply=True,
        )
        db_session.commit()
    finally:
        event.remove(bind, "before_cursor_execute", _record)

    building_selects = [s for s in statements if s.lstrip().upper().startswith("SELECT") and "buildings" in s]
    assert building_selects
    for column in ("building_name", "address", "lot_number", "struct_eng_name", "reviewer_id"):
        assert not any(column in s for s in building_selects), column


def test_script_session_factory_uses_app_session_on_sqlite():
    import database

    assert apply_engine.script_session_factory() is database.SessionLocal


def test_apply_refuses_when_applied_time_is_not_stored_in_audit(tmp_path, db_session, make_building, monkeypatch):
    """감사 로그에 반영 직후 수정 시각이 실제로 저장되지 않았으면 커밋 전에 거부한다."""
    _seed(db_session, make_building)
    real_fetch = apply_engine.fetch_run_audits
    calls = {"n": 0}

    def _detached_on_second_call(db, **kwargs):
        calls["n"] += 1
        audits = real_fetch(db, **kwargs)
        if calls["n"] == 2:  # 두 번째 호출이 시각을 써 넣는 곳이다. 세션에서 떼어 저장되지 않게 한다.
            for audit in audits:
                db.expunge(audit)
        return audits

    monkeypatch.setattr(apply_engine, "fetch_run_audits", _detached_on_second_call)
    with pytest.raises(FinalResultSheetError, match="반영 직후 수정 시각이 맞지 않는 동 2건"):
        plan_final_results(
            db_session, read_sheet_final_results(_make_xlsx(tmp_path, ROWS)),
            actor_user_id=None, apply=True, run_id=RUN,
        )
    db_session.rollback()
