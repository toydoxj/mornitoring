"""통합 보완대장 「최종 판정결과」 열을 DB 에 반영하는 엔진 테스트.

- dry 실행은 건수만 세고 DB 를 바꾸지 않는다.
- 반영은 final_result, current_phase(completed), 단계 전환 이력, 감사 로그를 함께 쓴다.
- 이미 완료된 건의 판정을 덮어쓰면 전환 이력은 생기지 않고 감사 로그에 이전 값이 남는다.
- 대응 값이 없는 표기나 DB 에 없는 관리번호가 있으면 반영을 거부한다.
"""

import pytest
from openpyxl import Workbook

from engines.final_result_sheet_apply import (
    FinalResultSheetError,
    plan_final_results,
    read_sheet_final_results,
)
from models.audit_log import AuditLog
from models.phase_transition_log import PhaseTransitionLog
from models.user import UserRole

SHEET = "통합 보완대장"
NEW_CODE = "excluded_no_submission"
RUN = "fr-20261206-000000-test"


def _make_xlsx(tmp_path, rows, *, header="최종\n판정결과", header_col=7):
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.cell(row=2, column=1, value="모니터링\n관리번호")
    ws.cell(row=3, column=header_col, value=header)
    for offset, (mgmt_no, verdict) in enumerate(rows):
        ws.cell(row=5 + offset, column=1, value=mgmt_no)
        ws.cell(row=5 + offset, column=header_col, value=verdict)
    path = tmp_path / "ledger.xlsx"
    wb.save(path)
    return path


def test_read_sheet_finds_header_column_and_parses(tmp_path):
    path = _make_xlsx(tmp_path, [("A-1", "보완적합"), ("A-2", "대상제외(미제출)"), ("A-3", "이상한값")])

    sheet = read_sheet_final_results(path)

    assert sheet.sheet_name == SHEET
    assert sheet.column == "G"
    assert sheet.rows["A-1"].code == "pass_supplement"
    assert sheet.rows["A-2"].code == NEW_CODE
    assert sheet.rows["A-3"].code is None
    assert sheet.rows["A-3"].row_number == 7


def test_read_sheet_rejects_duplicate_mgmt_no(tmp_path):
    path = _make_xlsx(tmp_path, [("A-1", "보완적합"), ("A-1", "원적합")])

    with pytest.raises(FinalResultSheetError, match="중복"):
        read_sheet_final_results(path)


def test_read_sheet_requires_header(tmp_path):
    path = _make_xlsx(tmp_path, [("A-1", "보완적합")], header="판정")

    with pytest.raises(FinalResultSheetError, match="최종 판정결과"):
        read_sheet_final_results(path)


def test_dry_run_counts_without_changing_db(tmp_path, db_session, make_building):
    same = make_building(mgmt_no="S-1")
    same.final_result, same.current_phase = "pass", "completed"
    blank = make_building(mgmt_no="S-2")
    blank.current_phase = "supplement_1"
    diff = make_building(mgmt_no="S-3")
    diff.final_result, diff.current_phase = "fail_simple_error", "completed"
    make_building(mgmt_no="S-9")  # 엑셀에 없는 건
    db_session.commit()
    path = _make_xlsx(tmp_path, [("S-1", "원적합"), ("S-2", "대상제외(미제출)"), ("S-3", "부적합(재계산)")])

    summary = plan_final_results(db_session, read_sheet_final_results(path), actor_user_id=None, apply=False)
    db_session.rollback()

    assert summary["total_rows"] == 3
    assert summary["matched"] == 1
    assert summary["fill_blank"] == 1
    assert summary["overwrite"] == 1
    assert summary["to_update"] == 2
    assert summary["phase_to_completed"] == 1
    assert summary["missing_db"] == 0
    assert summary["db_only"] == 1
    assert summary["unmapped"] == {}
    assert summary["overwrite_combos"] == {"fail_simple_error -> fail_recalculate": 1}
    assert summary["applied"] is False
    db_session.refresh(blank)
    assert blank.final_result is None and blank.current_phase == "supplement_1"
    assert db_session.query(AuditLog).count() == 0


def test_apply_writes_result_phase_transition_and_audit(tmp_path, db_session, make_building):
    blank = make_building(mgmt_no="W-1")
    blank.current_phase = "supplement_2"
    done = make_building(mgmt_no="W-2")
    done.final_result, done.current_phase = "pass_supplement", "completed"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("W-1", "대상제외(미제출)"), ("W-2", "대상제외")])

    summary = plan_final_results(db_session, read_sheet_final_results(path), actor_user_id=None, apply=True, run_id=RUN)
    db_session.commit()

    assert summary["applied"] is True and summary["to_update"] == 2
    db_session.refresh(blank)
    db_session.refresh(done)
    assert (blank.final_result, blank.current_phase) == (NEW_CODE, "completed")
    assert (done.final_result, done.current_phase) == ("excluded", "completed")
    # 단계가 바뀐 건만 전환 이력이 생긴다
    logs = db_session.query(PhaseTransitionLog).all()
    assert [(log.mgmt_no, log.from_phase, log.to_phase) for log in logs] == [("W-1", "supplement_2", "completed")]
    assert logs[0].reason == f"final_result_sheet_apply:final_result:{NEW_CODE}:run:{RUN}"
    # 감사 로그는 두 건 모두 남고, 덮어쓴 건의 이전 판정이 before_data 에 남는다
    audits = {a.after_data["mgmt_no"]: a for a in db_session.query(AuditLog).all()}
    assert set(audits) == {"W-1", "W-2"}
    assert audits["W-2"].action == "ledger_final_result_update"
    assert audits["W-2"].before_data["final_result"] == "pass_supplement"
    assert audits["W-2"].after_data["final_result"] == "excluded"
    assert audits["W-2"].after_data["sheet"] == SHEET
    assert audits["W-2"].after_data["excel_column"] == "G"
    assert audits["W-1"].after_data["final_result_raw"] == "대상제외(미제출)"


def test_apply_refuses_unmapped_or_missing(tmp_path, db_session, make_building):
    target = make_building(mgmt_no="R-1")
    db_session.commit()
    path = _make_xlsx(tmp_path, [("R-1", "원적합"), ("R-2", "보완적합"), ("R-3", "이상한값")])
    sheet = read_sheet_final_results(path)

    dry = plan_final_results(db_session, sheet, actor_user_id=None, apply=False)
    assert dry["missing_db"] == 2
    assert dry["unmapped"] == {"이상한값": 1}

    with pytest.raises(FinalResultSheetError, match="반영할 수 없다"):
        plan_final_results(db_session, sheet, actor_user_id=None, apply=True, run_id=RUN)
    db_session.rollback()
    db_session.refresh(target)
    assert target.final_result is None


def test_matched_but_not_completed_is_counted_and_left_alone(tmp_path, db_session, make_building):
    odd = make_building(mgmt_no="M-1")
    odd.final_result, odd.current_phase = "pass", "supplement_1"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("M-1", "원적합")])

    summary = plan_final_results(db_session, read_sheet_final_results(path), actor_user_id=None, apply=True, run_id=RUN)
    db_session.commit()

    assert summary["matched"] == 1
    assert summary["matched_not_completed"] == 1
    assert summary["to_update"] == 0
    db_session.refresh(odd)
    assert odd.current_phase == "supplement_1"


# ── 스크립트(scripts.apply_final_results_sheet) ──────────────────────────────

@pytest.fixture
def run_script(db_session, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    import scripts.apply_final_results_sheet as script

    monkeypatch.setattr(
        script, "SessionLocal", sessionmaker(bind=db_session.get_bind(), autocommit=False, autoflush=False)
    )
    return script.main


def test_script_dry_run_changes_nothing(tmp_path, db_session, make_building, run_script):
    target = make_building(mgmt_no="C-1")
    path = _make_xlsx(tmp_path, [("C-1", "보완적합")])

    assert run_script(["--file", str(path)]) == 0

    db_session.refresh(target)
    assert target.final_result is None


def test_script_apply_refuses_when_expected_count_differs(tmp_path, db_session, make_building, make_user, run_script):
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    target = make_building(mgmt_no="C-2")
    target.current_phase = "preliminary"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("C-2", "보완적합")])
    rollback_csv = tmp_path / "rollback.csv"

    code = run_script([
        "--file", str(path), "--apply", "--expected-updates", "5", "--expected-phase-changes", "1",
        "--actor-user-id", str(user.id), "--rollback-csv", str(rollback_csv),
    ])

    assert code == 2
    assert not rollback_csv.exists()
    db_session.refresh(target)
    assert target.final_result is None and target.current_phase == "preliminary"


def test_script_apply_writes_rollback_csv_and_commits(tmp_path, db_session, make_building, make_user, run_script):
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    blank = make_building(mgmt_no="C-3")
    blank.current_phase = "preliminary"
    done = make_building(mgmt_no="C-4")
    done.final_result, done.current_phase = "fail_simple_error", "completed"
    same = make_building(mgmt_no="C-5")
    same.final_result, same.current_phase = "pass", "completed"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("C-3", "대상제외(미제출)"), ("C-4", "부적합(미회신)"), ("C-5", "원적합")])
    rollback_csv = tmp_path / "rollback.csv"

    code = run_script([
        "--file", str(path), "--apply", "--expected-updates", "2", "--expected-phase-changes", "1",
        "--actor-user-id", str(user.id), "--rollback-csv", str(rollback_csv),
    "--run-id", f"{RUN}-s",
    ])

    assert code == 0
    lines = rollback_csv.read_text(encoding="utf-8").splitlines()
    assert lines[0] == (
        "run_id,mgmt_no,before_final_result,before_current_phase,after_final_result,applied_updated_at"
    )
    assert sorted(line.rsplit(",", 1)[0] for line in lines[1:]) == [
        f"{RUN}-s,C-3,,preliminary,{NEW_CODE}",
        f"{RUN}-s,C-4,fail_simple_error,completed,fail_no_response",
    ]
    assert all(line.rsplit(",", 1)[1] for line in lines[1:])  # 반영 직후 수정 시각이 빈 행이 없다
    db_session.expire_all()
    assert blank.final_result == NEW_CODE and blank.current_phase == "completed"
    assert done.final_result == "fail_no_response"
    assert db_session.query(AuditLog).filter(AuditLog.user_id == user.id).count() == 2


# ── 리뷰 지적 반영 ───────────────────────────────────────────────────────────

def test_read_sheet_requires_exact_sheet_name(tmp_path):
    path = _make_xlsx(tmp_path, [("A-1", "보완적합")])

    with pytest.raises(FinalResultSheetError, match="찾을 수 없다"):
        read_sheet_final_results(path, sheet_name="통합 보완대장(사본)")


def test_verdict_row_without_mgmt_no_blocks_apply(tmp_path, db_session, make_building):
    target = make_building(mgmt_no="N-1")
    path = _make_xlsx(tmp_path, [("N-1", "보완적합"), (None, "원적합"), (None, None)])
    sheet = read_sheet_final_results(path)

    assert sheet.rows_without_mgmt_no == 1
    dry = plan_final_results(db_session, sheet, actor_user_id=None, apply=False)
    assert dry["rows_without_mgmt_no"] == 1
    with pytest.raises(FinalResultSheetError, match="관리번호가 빈 판정 행 1건"):
        plan_final_results(db_session, sheet, actor_user_id=None, apply=True, run_id=RUN)
    db_session.rollback()
    db_session.refresh(target)
    assert target.final_result is None


def test_changes_out_matches_applied_rows(tmp_path, db_session, make_building):
    blank = make_building(mgmt_no="K-1")
    blank.current_phase = "preliminary"
    same = make_building(mgmt_no="K-2")
    same.final_result, same.current_phase = "pass", "completed"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("K-1", "원적합"), ("K-2", "원적합")])
    changes = []

    summary = plan_final_results(
        db_session, read_sheet_final_results(path), actor_user_id=None, apply=True, run_id=RUN, changes_out=changes,
    )
    db_session.commit()

    assert summary["after_by_code"] == {"pass": 2}
    assert [(c.mgmt_no, c.before_final_result, c.before_current_phase, c.after_final_result) for c in changes] == [
        ("K-1", None, "preliminary", "pass"),
    ]


def test_script_refuses_when_phase_change_count_differs(tmp_path, db_session, make_building, make_user, run_script):
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    target = make_building(mgmt_no="C-6")
    target.current_phase = "supplement_1"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("C-6", "보완적합")])
    rollback_csv = tmp_path / "rollback.csv"

    code = run_script([
        "--file", str(path), "--apply", "--expected-updates", "1", "--expected-phase-changes", "0",
        "--actor-user-id", str(user.id), "--rollback-csv", str(rollback_csv),
    ])

    assert code == 2
    assert not rollback_csv.exists()
    db_session.expire_all()
    assert target.final_result is None and target.current_phase == "supplement_1"
    assert db_session.query(AuditLog).count() == 0


def test_script_refuses_to_overwrite_existing_rollback_csv(tmp_path, db_session, make_building, make_user, run_script):
    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    target = make_building(mgmt_no="C-7")
    target.current_phase = "preliminary"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("C-7", "보완적합")])
    rollback_csv = tmp_path / "rollback.csv"
    rollback_csv.write_text("keep", encoding="utf-8")

    code = run_script([
        "--file", str(path), "--apply", "--expected-updates", "1", "--expected-phase-changes", "1",
        "--actor-user-id", str(user.id), "--rollback-csv", str(rollback_csv),
    ])

    assert code == 2
    assert rollback_csv.read_text(encoding="utf-8") == "keep"
    db_session.expire_all()
    assert target.final_result is None


def test_script_keeps_rollback_csv_renamed_when_commit_fails(
    tmp_path, db_session, make_building, make_user, run_script, monkeypatch
):
    from sqlalchemy.orm import Session

    user, _ = make_user(UserRole.CHIEF_SECRETARY)
    target = make_building(mgmt_no="C-8")
    target.current_phase = "preliminary"
    db_session.commit()
    path = _make_xlsx(tmp_path, [("C-8", "보완적합")])
    rollback_csv = tmp_path / "rollback.csv"

    def _boom(self):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(Session, "commit", _boom)
    with pytest.raises(RuntimeError, match="commit failed"):
        run_script([
            "--file", str(path), "--apply", "--expected-updates", "1", "--expected-phase-changes", "1",
            "--actor-user-id", str(user.id), "--rollback-csv", str(rollback_csv),
        ])
    monkeypatch.undo()

    assert not rollback_csv.exists()
    assert (tmp_path / "rollback.csv.commit-failed").exists()
    db_session.expire_all()
    assert target.final_result is None


def test_apply_refuses_target_with_blank_phase(tmp_path, db_session, make_building):
    """진행 단계가 빈 동은 이력을 남기며 되돌릴 수 없으므로 반영하지 않는다."""
    target = make_building(mgmt_no="P-1")  # current_phase 가 비어 있다
    sheet = read_sheet_final_results(_make_xlsx(tmp_path, [("P-1", "보완적합")]))

    dry = plan_final_results(db_session, sheet, actor_user_id=None, apply=False)
    assert dry["phase_blank_targets"] == 1

    with pytest.raises(FinalResultSheetError, match="진행 단계가 빈 반영 대상 1건"):
        plan_final_results(db_session, sheet, actor_user_id=None, apply=True, run_id=RUN)
    db_session.rollback()
    db_session.refresh(target)
    assert target.final_result is None and target.current_phase is None
    assert db_session.query(AuditLog).count() == 0
