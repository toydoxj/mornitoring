"""최종보고서 통계·분석 표 생성 패키지.

모든 조회는 READ ONLY 트랜잭션에서 실행한다. 결과 표는 저장소 밖에 쓴다.
분류 규칙과 지표 정의는 `classify.py`, 조회는 `extract.py`,
기술통계는 `descriptive.py`, 회귀분석은 `modeling.py`, 실행 진입점은 `run.py` 다.
"""
