"""통합 보완대장 「최종 판정결과」 열을 DB 에 반영하는 스크립트.

기본은 dry 실행이다. 건수만 출력하고 DB 를 바꾸지 않는다.
관리번호, 건축물 이름 같은 행별 자료는 출력하지 않는다.

반영(--apply)의 순서와 안전장치
  1. 대상 행을 잠그고(FOR UPDATE) 한 번 읽는다. 그 값으로 견주고 반영한다(커밋 전).
  2. 바뀐 건수가 --expected-updates 와 다르면 되돌린다.
  3. 단계가 completed 로 바뀐 건수가 --expected-phase-changes 와 다르면 되돌린다.
  4. 대응 값이 없는 표기, DB 에 없는 관리번호, 관리번호가 빈 판정 행이 있으면 되돌린다.
  5. 반영 뒤 시트에 있는 건의 판정별 건수가 엑셀과 다르면 되돌린다.
     검산은 반영 값을 DB 에 flush 한 뒤 DB 에서 다시 세어 한다.
  6. 1에서 읽은 이전 값(관리번호, final_result, current_phase)을 --rollback-csv 에 새 파일로 쓴다.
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

from database import SessionLocal
from engines.final_result_sheet_apply import (
    FinalResultChange,
    FinalResultSheetError,
    plan_final_results,
    read_sheet_final_results,
)
from engines.ledger_phase_compare import SUPPLEMENT_SHEET_NAME
from models.user import User

EXIT_OK = 0
EXIT_REFUSED = 2
COMMIT_FAILED_SUFFIX = ".commit-failed"


def _print_summary(summary: dict[str, object]) -> None:
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))


def _write_rollback_csv(changes: list[FinalResultChange], path: Path) -> None:
    """반영한 건의 이전 값을 새 파일에 쓴다. 이미 있는 파일은 열지 않고 실패한다."""
    try:
        handle = path.open("x", encoding="utf-8", newline="")
    except FileExistsError as exc:
        raise FinalResultSheetError(f"되돌리기 파일이 이미 있다: {path}") from exc
    try:
        with handle:
            writer = csv.writer(handle)
            writer.writerow(["mgmt_no", "before_final_result", "before_current_phase", "after_final_result"])
            for change in changes:
                writer.writerow([
                    change.mgmt_no,
                    change.before_final_result or "",
                    change.before_current_phase or "",
                    change.after_final_result,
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

        if db.get(User, args.actor_user_id) is None:
            raise FinalResultSheetError(f"users.id={args.actor_user_id} 가 없다")
        changes: list[FinalResultChange] = []
        summary = plan_final_results(
            db, sheet, actor_user_id=args.actor_user_id, apply=True, changes_out=changes,
        )
        if summary["to_update"] != args.expected_updates or len(changes) != args.expected_updates:
            raise FinalResultSheetError(
                f"바뀔 건수가 기대값과 다르다: {summary['to_update']} != {args.expected_updates}"
            )
        if summary["phase_to_completed"] != args.expected_phase_changes:
            raise FinalResultSheetError(
                f"단계가 바뀔 건수가 기대값과 다르다: {summary['phase_to_completed']} != {args.expected_phase_changes}"
            )
        _write_rollback_csv(changes, args.rollback_csv)
        try:
            db.commit()
        except Exception:
            # 커밋 결과가 불확실할 수 있으므로 이전 값 기록은 지우지 않고 이름만 바꾼다.
            failed = args.rollback_csv.with_name(args.rollback_csv.name + COMMIT_FAILED_SUFFIX)
            args.rollback_csv.rename(failed)
            print(f"커밋 실패: DB 상태를 확인할 것. 이전 값 기록은 {failed.name} 로 남겼다", file=sys.stderr)
            raise
        _print_summary(summary)
        print("반영 완료: 판정별 건수가 엑셀과 같다 (커밋 전에 확인함)")
        return EXIT_OK
    except FinalResultSheetError as exc:
        db.rollback()
        print(f"거부: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
