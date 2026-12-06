// 사용자 역할
export type UserRole =
  | "team_leader"
  | "chief_secretary"
  | "secretary"
  | "manager"
  | "reviewer"
export type KakaoIdentityStatus = "matched" | "mismatch" | "unknown" | "unmatched" | "not_linked"

// 사용자
export interface User {
  id: number
  name: string
  email: string
  role: UserRole
  phone: string | null
  is_active: boolean
  kakao_linked?: boolean      // 카카오 로그인 완료
  kakao_matched?: boolean     // 친구 매칭 완료
  kakao_uuid?: string | null
  kakao_login_uuid?: string | null
  kakao_identity_status?: KakaoIdentityStatus
  // 카카오 토큰 상태 (access token 만료/refresh 가능 여부)
  kakao_token_status?: KakaoTokenStatus | null
  kakao_token_expires_at?: string | null
  // 카카오 동의 캐시 — ok/insufficient/unknown (관리자 목록 응답)
  kakao_scopes_status?: KakaoScopesStatus | null
  kakao_scopes_checked_at?: string | null
  // /api/auth/me 응답: 본인 OAuth 콜백 시 자동 갱신된 동의 상태
  kakao_scopes_ok?: boolean | null
  kakao_reauthorize_url?: string | null
  must_change_password?: boolean
  // 비밀번호 셋업 상태 (목록 응답에만 포함)
  setup_status?: SetupStatus | null
  last_invite_sent_at?: string | null
  // 조 (1~7 또는 null). 검토위원이면 Reviewer.group_no, 그 외엔 User.group_no.
  group_no?: number | null
}

export type KakaoScopesStatus = "ok" | "insufficient" | "unknown"

export const KAKAO_SCOPES_LABELS: Record<KakaoScopesStatus, string> = {
  ok: "동의 OK",
  insufficient: "동의 부족",
  unknown: "조회 결과 없음",
}

export type KakaoTokenStatus =
  | "not_linked"
  | "missing_token"
  | "valid"
  | "refresh_needed"
  | "refresh_unavailable"
  | "invalid"
  | "unknown"

export const KAKAO_TOKEN_STATUS_LABELS: Record<KakaoTokenStatus, string> = {
  not_linked: "미연동",
  missing_token: "토큰 없음",
  valid: "유효",
  refresh_needed: "갱신 필요",
  refresh_unavailable: "갱신 불가",
  invalid: "갱신 실패",
  unknown: "조회 결과 없음",
}

// API 응답에 상태 필드가 없을 때 표시한다. API가 준 unknown 과 구분한다.
export const KAKAO_STATUS_MISSING_LABEL = "상태 정보 없음"

export const KAKAO_IDENTITY_STATUS_LABELS: Record<KakaoIdentityStatus, string> = {
  matched: "일치",
  mismatch: "불일치",
  unknown: "비교 불가(로그인 UUID 없음)",
  unmatched: "미매칭",
  not_linked: "미완료",
}

export type SetupStatus = "setup_completed" | "pending" | "expired" | "not_invited"

export const SETUP_STATUS_LABELS: Record<SetupStatus, string> = {
  setup_completed: "완료",
  pending: "대기",
  expired: "만료",
  not_invited: "미발송",
}

export interface ReviewerDetail {
  name: string
  group_no: number | null
  email: string | null
  phone: string | null
}

// 배포차수 — 관리번호 일련번호 구간으로 구분한 설계도서 배포 배치.
// 예비/보완 1~5차(PhaseType)와는 다른 개념이다.
export const DEPLOY_BATCH_NUMBERS = [1, 2, 3, 4, 5] as const
export type DeployBatch = (typeof DEPLOY_BATCH_NUMBERS)[number]

export function deployBatchLabel(batch: number | null | undefined) {
  return batch ? `${batch}차수` : "-"
}

// 건축물 (통합관리대장)
export interface Building {
  id: number
  mgmt_no: string
  deploy_batch?: number | null
  building_name: string | null
  sido: string | null
  sigungu: string | null
  beopjeongdong: string | null
  main_lot_no: string | null
  sub_lot_no: string | null
  special_lot_no: string | null
  main_structure: string | null
  main_usage: string | null
  gross_area: number | null
  floors_above: number | null
  floors_below: number | null
  high_risk_type: string | null
  is_special_structure?: boolean | null
  is_high_rise?: boolean | null
  is_multi_use?: boolean | null
  is_quasi_multi_use?: boolean | null
  architect_firm?: string | null
  architect_name?: string | null
  struct_eng_firm?: string | null
  struct_eng_name?: string | null
  drawing_creator_firm?: string | null
  drawing_creator_name?: string | null
  drawing_creator_qualification?: string | null
  seismic_level?: string | null
  current_phase: string | null
  final_result: string | null
  reviewer_id: number | null
  reviewer_name: string | null
  assigned_reviewer_name: string | null
  reviewer_registered: boolean
  reviewer_detail: ReviewerDetail | null
  // 내 검토대상 파생 필드
  full_address?: string | null
  latest_result?: string | null
  latest_inappropriate?: boolean
  report_due_date?: string | null
}

export interface BuildingListResponse {
  items: Building[]
  total: number
}

// 검토 단계
export type PhaseType =
  | "preliminary"
  | "supplement_1"
  | "supplement_2"
  | "supplement_3"
  | "supplement_4"
  | "supplement_5"

export type ResultType = "pass" | "simple_error" | "recalculate"

export type InappropriateDecisionType =
  | "pending"
  | "collapse_risk"
  | "confirmed_serious"
  | "confirmed_simple"
  | "excluded"

export interface ReviewSeveritySummary {
  category: string
  severity: "L0" | "L1" | "L2" | "L3" | "L4"
  count: number
}

export interface ReviewStage {
  id: number
  building_id: number
  phase: PhaseType
  phase_order: number
  doc_received_at: string | null
  report_submitted_at: string | null
  reviewer_name: string | null
  result: ResultType | null
  review_opinion: string | null
  defect_type_1: string | null
  defect_type_2: string | null
  defect_type_3: string | null
  severity_l0_count: number
  severity_l1_count: number
  severity_l2_count: number
  severity_l3_count: number
  severity_l4_count: number
  severity_summaries?: ReviewSeveritySummary[]
  inappropriate_review_needed?: boolean
  inappropriate_decision?: InappropriateDecisionType | null
}

// 역할 한글 라벨
export const ROLE_LABELS: Record<UserRole, string> = {
  team_leader: "팀장",
  chief_secretary: "총괄간사",
  secretary: "간사",
  manager: "관리원",
  reviewer: "검토위원",
}

// 단계 한글 라벨
// 흐름: 배정완료 → 예비도서 접수 → 예비검토서 제출 → 보완도서(1차) 접수 → 보완검토서(1차) 제출 → ...
export const PHASE_LABELS: Record<string, string> = {
  assigned: "배정완료",
  doc_received: "예비도서 접수",
  preliminary: "예비검토서 제출",
  supplement_1_received: "보완도서(1차) 접수",
  supplement_1: "보완검토서(1차) 제출",
  supplement_2_received: "보완도서(2차) 접수",
  supplement_2: "보완검토서(2차) 제출",
  supplement_3_received: "보완도서(3차) 접수",
  supplement_3: "보완검토서(3차) 제출",
  supplement_4_received: "보완도서(4차) 접수",
  supplement_4: "보완검토서(4차) 제출",
  supplement_5_received: "보완도서(5차) 접수",
  supplement_5: "보완검토서(5차) 제출",
  completed: "완료",
}

// 결과 한글 라벨
// 검토단계 판정(simple_error/recalculate)과 최종판정(final_result) 코드를 함께 담는다.
// fail 은 레거시 부적합(신규 기입 없음, 기존 데이터 표시용)으로만 유지한다.
export const RESULT_LABELS: Record<string, string> = {
  pass: "적합",
  pass_supplement: "보완적합",
  simple_error: "단순오류",
  recalculate: "재계산",
  fail_simple_error: "부적합(단순오류)",
  fail_recalculate: "부적합(재계산)",
  fail: "부적합",
  fail_no_response: "부적합(미회신)",
  excluded: "대상제외",
  excluded_no_submission: "대상제외(미제출)",
}

// 재제출 요청
export type ResubmissionStatus = "pending" | "completed" | "rejected"

export interface ResubmissionRequest {
  id: number
  building_id: number | null
  mgmt_no: string
  building_name: string | null
  phase: string
  from_phase: string | null
  to_phase: string | null
  current_phase: string | null
  current_due_date: string | null
  cleared_due_date: string | null
  requester_id: number | null
  requester_name: string
  reviewer_group_no: number | null
  reason: string
  status: ResubmissionStatus
  reply: string | null
  re_received_at: string | null
  handled_by_name: string | null
  handled_at: string | null
  created_at: string
  updated_at: string
}

export interface ResubmissionListResponse {
  items: ResubmissionRequest[]
  total: number
}

export const RESUBMISSION_STATUS_LABELS: Record<ResubmissionStatus, string> = {
  pending: "대기",
  completed: "처리완료",
  rejected: "반려",
}

// 도서 접수 상태 — 재제출 요청이 가능한 단계
export const RECEIVED_PHASES = new Set([
  "doc_received",
  "supplement_1_received",
  "supplement_2_received",
  "supplement_3_received",
  "supplement_4_received",
  "supplement_5_received",
])
