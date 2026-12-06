"""통합 보완대장 「최종 판정결과」 열을 DB 에 반영하는 스크립트.

기본은 dry 실행이다. 건수만 출력하고 DB 를 바꾸지 않는다.
관리번호, 건축물 이름 같은 행별 자료는 출력하지 않는다.

반영(--apply)의 순서와 안전장치
  0. 실행 식별 값(run_id)을 정한다(--run-id 가 없으면 새로 만든다). 이미 쓰인 값이면 되돌린다.
     이 값은 감사 로그 after_data.run_id 와 단계 전환 이력 reason 끝(:run:<값>)에 남는다.
  1. 대상 행을 잠그고(FOR UPDATE) 한 번 읽는다. 그 값으로 견주고 반영한다(커밋 전).
     PostgreSQL 에서는 잠금 대기 제한(--lock-timeout-seconds)을 건다. 제한을 넘으면 실패하고 되돌린다.
  2. 바뀐 건수가 --expected-updates 와 다르면 되돌린다.
  3. 단계가 completed 로 바뀐 건수가 --expected-phase-changes 와 다르면 되돌린다.
  4. 대응 값이 없는 표기, DB 에 없는 관리번호, 관리번호가 빈 판정 행이 있으면 되돌린다.
     진행 단계가 빈 반영 대상이 있어도 되돌린다(이력을 남기며 되돌릴 수 없는 동이다).
  5. 반영 값을 DB 에 flush 한 뒤 DB 에서 다시 읽어 검산한다. 아래 중 하나라도 다르면 되돌린다.
     - 관리번호마다 판정이 엑셀과 같다(다른 동 0건).
     - 시트에 있는 건의 판정별 건수가 엑셀과 같다.
     - 반영 대상의 진행 단계가 모두 completed 다.
     - 이번 실행 식별 값의 감사 로그가 바뀐 동마다 정확히 1건이고 이전·새 값이 맞다.
     - 이번 실행 식별 값의 단계 전환 이력이 단계가 바뀐 동마다 정확히 1건이고 앞·뒤 단계가 맞다.
  6. 1에서 읽은 이전 값(실행 식별 값, 관리번호, final_result, current_phase)과 반영 직후의
     updated_at 을 --rollback-csv 에 새 파일로 쓴다.
     이 파일은 scripts.rollback_final_results_sheet 의 입력이다.
     파일이 이미 있으면 되돌린다(덮어쓰지 않는다). 쓰다 실패하면 그 파일을 지운다.
     커밋이 실패하면 파일 이름 끝에 .commit-failed 를 붙여 남긴다.
  7. 트랜잭션 하나로 커밋한다. 어느 단계든 실패하면 전부 되돌린다.

사용:
  python -m scripts.apply_final_results_sheet --file <xlsx>                       # dry 실행
  python -m scripts.apply_final_results_sheet --file <xlsx> --apply \
      --expected-updates 1290 --expected-phase-changes <dry 실행 값> \
      --actor-user-id <id> --rollback-csv <새 파일 경로>
"""

import argparse
import csv
import json
import os
import sys
from pathlib import Path

# backend 모듈 경로 보장
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.exc import DBAPIError

from engines.final_result_sheet_apply import (
    FinalResultChange,
    FinalResultSheetError,
    make_run_id,
    plan_final_results,
    read_sheet_final_results,
    script_session_factory,
    set_lock_timeout,
)
from engines.final_result_sheet_rollback import ROLLBACK_CSV_HEADER
from engines.ledger_phase_compare import SUPPLEMENT_SHEET_NAME
from models.user import User

# PostgreSQL 에서는 UPDATE 를 묶어 보내는 전용 세션을 쓴다 (잠금 유지 시간을 줄인다).
SessionLocal = script_session_factory()

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_DB_ERROR = 3
COMMIT_FAILED_SUFFIX = ".commit-failed"
DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0


def _print_summary(summary: dict[str, object]) -> None:
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))


def _write_rollback_csv(changes: list[FinalResultChange], path: Path, *, run_id: str) -> None:
    """반영한 건의 이전 값을 새 파일에 쓴다. 이미 있는 파일은 열지 않고 실패한다."""
    try:
        handle = path.open("x", encoding="utf-8", newline="")
    except FileExistsError as exc:
        raise FinalResultSheetError(f"되돌리기 파일이 이미 있다: {path}") from exc
    try:
        with handle:
            writer = csv.writer(handle)
            writer.writerow(ROLLBACK_CSV_HEADER)
            for change in changes:
                writer.writerow([
                    run_id,
                    change.mgmt_no,
                    change.before_final_result or "",
                    change.before_current_phase or "",
                    change.after_final_result,
                    change.applied_updated_at or "",
                ])
    except Exception:
        # 쓰다 만 파일을 남기지 않는다 (이 실행이 만든 파일만 지운다).
        path.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", required=True, help="관리대장 xlsx 경로")
    parser.add_argument("--sheet", default=SUPPLEMENT_SHEET_NAME, help="시트 이름 (정확히 같아야 한다)")
    parser.add_argument("--apply", action="store_true", help="실제로 반영한다 (없으면 dry 실행)")
    parser.add_argument("--expected-updates", type=int, help="바뀔 건수의 기대값 (--apply 에 필수)")
    parser.add_argument("--expected-phase-changes", type=int, help="단계가 completed 로 바뀔 건수의 기대값 (--apply 에 필수)")
    parser.add_argument("--actor-user-id", type=int, help="이력에 남길 실행자 users.id (--apply 에 필수)")
    parser.add_argument("--rollback-csv", type=Path, help="이전 값을 저장할 새 파일 경로 (--apply 에 필수)")
    parser.add_argument("--run-id", help="이번 반영의 실행 식별 값 (없으면 새로 만든다)")
    parser.add_argument(
        "--lock-timeout-seconds", type=float, default=DEFAULT_LOCK_TIMEOUT_SECONDS,
        help="잠금 대기 제한(초). PostgreSQL 에서만 적용한다",
    )
    args = parser.parse_args(argv)

    if args.apply:
        missing = [
            name for name, value in (
                ("--expected-updates", args.expected_updates),
                ("--expected-phase-changes", args.expected_phase_changes),
                ("--actor-user-id", args.actor_user_id),
                ("--rollback-csv", args.rollback_csv),
            ) if value is None
        ]
        if missing:
            parser.error(f"--apply 에는 {', '.join(missing)} 가 필요하다")

    db = SessionLocal()
    try:
        sheet = read_sheet_final_results(args.file, sheet_name=args.sheet)
        if not args.apply:
            summary = plan_final_results(db, sheet, actor_user_id=None, apply=False)
            db.rollback()
            _print_summary(summary)
            print("dry 실행: DB 를 바꾸지 않았다")
            return EXIT_OK

        # 첫 DB 조회보다 먼저 잠금 대기 제한을 건다.
        set_lock_timeout(db, args.lock_timeout_seconds)
        if db.get(User, args.actor_user_id) is None:
            raise FinalResultSheetError(f"users.id={args.actor_user_id} 가 없다")
        run_id = args.run_id or make_run_id()
        changes: list[FinalResultChange] = []
        summary = plan_final_results(
            db, sheet, actor_user_id=args.actor_user_id, apply=True, run_id=run_id, changes_out=changes,
            lock_timeout_seconds=args.lock_timeout_seconds,
        )
        if summary["to_update"] != args.expected_updates or len(changes) != args.expected_updates:
            raise FinalResultSheetError(
                f"바뀔 건수가 기대값과 다르다: {summary['to_update']} != {args.expected_updates}"
            )
        if summary["phase_to_completed"] != args.expected_phase_changes:
            raise FinalResultSheetError(
                f"단계가 바뀔 건수가 기대값과 다르다: {summary['phase_to_completed']} != {args.expected_phase_changes}"
            )
        _write_rollback_csv(changes, args.rollback_csv, run_id=run_id)
        try:
            db.commit()
        except Exception:
            # 커밋 결과가 불확실할 수 있으므로 이전 값 기록은 지우지 않고 이름만 바꾼다.
            failed = args.rollback_csv.with_name(args.rollback_csv.name + COMMIT_FAILED_SUFFIX)
            args.rollback_csv.rename(failed)
            print(f"커밋 실패: DB 상태를 확인할 것. 이전 값 기록은 {failed.name} 로 남겼다", file=sys.stderr)
            raise
        _print_summary(summary)
        print("반영 완료: 관리번호별 판정, 판정별 건수, 이번 실행의 기록 행 수를 커밋 전에 확인했다")
        return EXIT_OK
    except FinalResultSheetError as exc:
        db.rollback()
        print(f"거부: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except DBAPIError as exc:
        # 예외 전문에는 SQL 매개변수(관리번호 목록)가, 드라이버 메시지의 DETAIL 줄에는 행 값이 들어갈 수 있다.
        # 드라이버 메시지의 첫 줄만 출력한다.
        db.rollback()
        first_line = (str(exc.orig).strip().splitlines() or [""])[0]
        print(f"DB 오류: {type(exc).__name__}: {first_line}", file=sys.stderr)
        return EXIT_DB_ERROR
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
