"""최종판정 반영(apply_final_results_sheet)을 되돌리는 스크립트.

기본은 dry 실행이다. 건수만 출력하고 DB 를 바꾸지 않는다.
관리번호 같은 행별 자료는 출력하지 않는다.

되돌리기(--apply)의 순서와 안전장치
  1. 되돌리기 파일(반영 때 --rollback-csv 로 만든 파일)을 읽는다. 실행 식별 값은 파일에 있다.
  2. 대상 행을 잠그고(FOR UPDATE) 한 번 읽는다.
  3. 복원 기준은 그 실행 식별 값의 감사 로그(before_data)다. 파일은 그 로그와 대조한다.
     감사 로그가 없는 동, DB 에 없는 관리번호, 파일에서 빠진 반영 기록, 한 동에 여러 건인 반영 기록,
     파일 값이 감사 로그와 다른 동, 이전 진행 단계가 빈 동이 하나라도 있으면 되돌리지 않는다.
  4. 반영 뒤 다른 수정이 생긴 동은 덮어쓰지 않는다. 수만 출력한다.
     (판정·단계가 반영 직후와 다름, updated_at 이 반영 직후와 다름, 뒤에 생긴 감사 로그·단계 전환 이력)
     --skipped-csv 를 주면 그 관리번호를 새 파일에 쓴다(이 기기에만 둔다).
  5. 복구할 건수가 --expected-restores, 건너뛸 건수가 --expected-skipped 와 다르면 되돌리지 않는다.
  6. 판정과 진행 단계를 이전 값으로 복원한다. 복구 사실을 감사 로그와 단계 전환 이력에 남긴다.
     반영 때의 감사 로그와 이력은 지우지 않는다.
  7. 커밋 전에 DB 에서 다시 읽어 값과 기록 행 수를 확인한다. 다르면 전부 되돌린다.

사용:
  python -m scripts.rollback_final_results_sheet --rollback-csv <파일>            # dry 실행
  python -m scripts.rollback_final_results_sheet --rollback-csv <파일> --apply \
      --expected-restores <dry 실행 값> --expected-skipped <dry 실행 값> --actor-user-id <id>
"""

import argparse
import json
import os
import sys
from pathlib import Path

# backend 모듈 경로 보장
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.exc import DBAPIError

from engines.final_result_sheet_apply import (
    FinalResultSheetError,
    make_run_id,
    script_session_factory,
    set_lock_timeout,
)
from engines.final_result_sheet_rollback import (
    ROLLBACK_RUN_ID_PREFIX,
    plan_rollback,
    read_rollback_csv,
)
from models.user import User

# PostgreSQL 에서는 UPDATE 를 묶어 보내는 전용 세션을 쓴다 (잠금 유지 시간을 줄인다).
SessionLocal = script_session_factory()

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_DB_ERROR = 3
DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0


def _print_summary(summary: dict[str, object]) -> None:
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))


def _write_skipped_csv(mgmt_nos: list[str], path: Path) -> None:
    """건너뛴 동의 관리번호를 새 파일에 쓴다. 이미 있는 파일은 열지 않고 실패한다."""
    try:
        handle = path.open("x", encoding="utf-8", newline="")
    except FileExistsError as exc:
        raise FinalResultSheetError(f"건너뛴 동 파일이 이미 있다: {path}") from exc
    try:
        with handle:
            handle.write("mgmt_no\n")
            for mgmt_no in mgmt_nos:
                handle.write(f"{mgmt_no}\n")
    except Exception:
        path.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rollback-csv", required=True, type=Path, help="반영 때 만든 되돌리기 파일")
    parser.add_argument("--apply", action="store_true", help="실제로 되돌린다 (없으면 dry 실행)")
    parser.add_argument("--expected-restores", type=int, help="복구할 건수의 기대값 (--apply 에 필수)")
    parser.add_argument("--expected-skipped", type=int, help="건너뛸 건수의 기대값 (--apply 에 필수)")
    parser.add_argument("--actor-user-id", type=int, help="이력에 남길 실행자 users.id (--apply 에 필수)")
    parser.add_argument("--run-id", help="이번 되돌리기의 실행 식별 값 (없으면 새로 만든다)")
    parser.add_argument("--skipped-csv", type=Path, help="건너뛴 동의 관리번호를 쓸 새 파일 경로")
    parser.add_argument(
        "--lock-timeout-seconds", type=float, default=DEFAULT_LOCK_TIMEOUT_SECONDS,
        help="잠금 대기 제한(초). PostgreSQL 에서만 적용한다",
    )
    args = parser.parse_args(argv)

    if args.apply:
        missing = [
            name for name, value in (
                ("--expected-restores", args.expected_restores),
                ("--expected-skipped", args.expected_skipped),
                ("--actor-user-id", args.actor_user_id),
            ) if value is None
        ]
        if missing:
            parser.error(f"--apply 에는 {', '.join(missing)} 가 필요하다")

    db = SessionLocal()
    skipped_written = False
    try:
        source_run_id, rows = read_rollback_csv(args.rollback_csv)
        skipped: list[str] = []
        if not args.apply:
            summary = plan_rollback(
                db, rows, source_run_id=source_run_id, rollback_run_id=None,
                actor_user_id=None, apply=False, skipped_out=skipped,
            )
            db.rollback()
            if args.skipped_csv is not None:
                _write_skipped_csv(skipped, args.skipped_csv)
            _print_summary(summary)
            print("dry 실행: DB 를 바꾸지 않았다")
            return EXIT_OK

        # 첫 DB 조회보다 먼저 잠금 대기 제한을 건다.
        set_lock_timeout(db, args.lock_timeout_seconds)
        if db.get(User, args.actor_user_id) is None:
            raise FinalResultSheetError(f"users.id={args.actor_user_id} 가 없다")
        run_id = args.run_id or make_run_id(ROLLBACK_RUN_ID_PREFIX)
        summary = plan_rollback(
            db, rows, source_run_id=source_run_id, rollback_run_id=run_id,
            actor_user_id=args.actor_user_id, apply=True, skipped_out=skipped,
            lock_timeout_seconds=args.lock_timeout_seconds,
        )
        if summary["restored"] != args.expected_restores:
            raise FinalResultSheetError(
                f"복구할 건수가 기대값과 다르다: {summary['restored']} != {args.expected_restores}"
            )
        if summary["skipped_changed"] != args.expected_skipped:
            raise FinalResultSheetError(
                f"건너뛸 건수가 기대값과 다르다: {summary['skipped_changed']} != {args.expected_skipped}"
            )
        if args.skipped_csv is not None:
            _write_skipped_csv(skipped, args.skipped_csv)
            skipped_written = True
        try:
            db.commit()
        except Exception:
            print("커밋 실패: DB 상태를 확인할 것", file=sys.stderr)
            raise
        _print_summary(summary)
        print("되돌리기 완료: 복구한 값과 기록 행 수를 커밋 전에 확인했다")
        return EXIT_OK
    except FinalResultSheetError as exc:
        db.rollback()
        if skipped_written:
            args.skipped_csv.unlink(missing_ok=True)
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
