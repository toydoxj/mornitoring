"use client"

import { useEffect, useRef, useState } from "react"
import { useRouter } from "next/navigation"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Skeleton } from "@/components/ui/skeleton"
import apiClient from "@/lib/api/client"
import { useAuthStore } from "@/stores/authStore"
import { DeployBatchFilter } from "@/components/DeployBatchFilter"

interface ReviewerStat {
  name: string
  total: number
  total_area: number
  area_over_1000: number
  high_risk: number
  doc_received: number
  submitted: number
  not_submitted: number
  completed: number
}

interface FinalCounts {
  pass: number
  pass_supplement: number
  fail_simple_error: number
  fail_recalculate: number
  fail_no_response: number
  excluded: number
  excluded_no_submission: number
  fail: number // 레거시 부적합 (신규 기입 없음, 기존 데이터 표시용)
}

interface InquiryCounts {
  open: number
  asking_agency: number
  completed: number
}

// 배포차수별 진행 현황 한 줄. batch가 null이면 관리번호가 정규 형식이 아닌 건.
// 네 구간은 서로 겹치지 않아 합이 total과 일치한다.
interface DeployBatchProgress {
  batch: number | null
  not_distributed: number // 총합 - (예비 + 보완 + 최종) — 미배정·배정완료 단계
  preliminary: number     // 예비도서 접수 + 예비검토서 제출
  supplement: number      // 보완도서 접수 + 보완검토서 제출 (1~5차)
  completed: number       // 최종완료
  total: number
}

interface DueDateSubmissionStat {
  doc_received_at: string | null
  report_due_date: string
  phase_group: "preliminary" | "supplement"
  submitted: number
  not_submitted: number
  total: number
}

interface DashboardStats {
  total: number
  // 전체 흐름 요약
  unassigned: number
  assigned: number
  docs_waiting_review: number
  docs_waiting_review_preliminary: number
  docs_waiting_review_supplement: number
  review_in_progress: number
  review_in_progress_preliminary: number
  review_in_progress_supplement: number
  uploaded_reports_preliminary: number
  uploaded_reports_supplement: number
  deleted_submitted_reports_preliminary: number
  deleted_submitted_reports_supplement: number
  due_date_submission_stats: DueDateSubmissionStat[]
  completed: number
  final_counts: FinalCounts
  // 배포차수별 건수 — 배포차수 필터와 무관한 전체 분포. 키는 "1"~"5" 및 "none"
  deploy_batch_counts?: Record<string, number>
  deploy_batch_progress?: DeployBatchProgress[]
  inquiry_counts: InquiryCounts
  // 기존 호환
  doc_received: number
  not_submitted: number
  preliminary: number
  supplement: number
  phase_counts: Record<string, number>
  reviewer_stats: ReviewerStat[]
}

interface MyStats {
  total: number
  total_area: number
  area_over_1000: number
  high_risk: number
  need_review: number
  submitted: number
  submitted_preliminary: number
  submitted_supplement: number
  elapsed_buckets: Record<string, number>
  schedule_counts: {
    in_progress: number
    d_minus_3: number
    d_minus_2: number
    d_minus_1: number
    d_day: number
    overdue: number
  }
  final_counts: FinalCounts
}


interface PostItem {
  id: number
  author_name: string
  title: string
  created_at: string
  comment_count: number
}

interface NotificationItem {
  id: number
  template_type: string
  title: string
  message: string | null
  is_sent: boolean
  sent_at: string | null
  created_at: string
  error_message: string | null
}

interface ReviewerSchedule {
  reviewer_user_id: number
  reviewer_name: string
  kakao_matched: boolean
  in_progress: number
  d_minus_3: number
  d_minus_2: number
  d_minus_1: number
  d_day: number
  overdue: number
  on_time_rate: number | null
}

interface MyInquiryItem {
  id: number
  building_id: number
  mgmt_no: string
  content: string
  reply: string | null
  status: string
  created_at: string
}

const INQUIRY_STATUS_LABELS: Record<string, string> = {
  open: "접수",
  asking_agency: "관리원문의중",
  completed: "완료",
}

const TEMPLATE_LABELS: Record<string, string> = {
  doc_received: "도서 접수",
  review_request: "검토 요청",
  reminder: "리마인더",
}

export default function DashboardPage() {
  const router = useRouter()
  const user = useAuthStore((s) => s.user)
  const [stats, setStats] = useState<DashboardStats | null>(null)
  const [myStats, setMyStats] = useState<MyStats | null>(null)
  const [announcements, setAnnouncements] = useState<PostItem[] | null>(null)
  const [discussions, setDiscussions] = useState<PostItem[] | null>(null)
  const [notifications, setNotifications] = useState<NotificationItem[] | null>(null)
  const [myInquiries, setMyInquiries] = useState<MyInquiryItem[] | null>(null)
  const [reviewerSchedule, setReviewerSchedule] = useState<ReviewerSchedule[]>([])
  const [isLoading, setIsLoading] = useState(true)
  // 병렬 호출 진행률 표시용
  const [loadedCount, setLoadedCount] = useState(0)
  const [totalTasks, setTotalTasks] = useState(0)
  // 배포차수 필터 — 관리자 집계(stats)에만 적용된다
  const [batchFilter, setBatchFilter] = useState<number | "all">("all")
  const [statsRefreshing, setStatsRefreshing] = useState(false)
  const skipBatchRefetch = useRef(true)

  const isAdmin =
    !!user && ["team_leader", "chief_secretary", "secretary", "manager"].includes(user.role)
  // 검토서 관리 페이지 이동 권한: 팀장/총괄간사/관리원만 (간사는 카드 비클릭)
  const canManageReports =
    !!user && ["team_leader", "chief_secretary", "manager"].includes(user.role)

  useEffect(() => {
    let isMounted = true

    const runLimited = async (
      tasks: Array<() => Promise<void>>,
      limit: number,
    ) => {
      let nextIndex = 0
      const workers = Array.from({ length: Math.min(limit, tasks.length) }, async () => {
        while (nextIndex < tasks.length) {
          const task = tasks[nextIndex]
          nextIndex += 1
          await task()
        }
      })
      await Promise.all(workers)
    }

    // 각 섹션은 독립적이므로 개별 에러는 격리하되, DB 커넥션 풀이
    // 한꺼번에 고갈되지 않도록 동시 요청 수를 제한한다.
    const fetchAll = async () => {
      const trackProgress = <T,>(p: Promise<T>): Promise<T> => {
        return p.finally(() => {
          if (isMounted) {
            setLoadedCount((c) => c + 1)
          }
        })
      }

      const tasks: Array<() => Promise<void>> = [
        () => trackProgress(apiClient.get<MyStats>("/api/buildings/my-stats"))
          .then(({ data }) => {
            if (isMounted) setMyStats(data)
          })
          .catch((err) => console.error("개인 통계 조회 실패:", err)),
      ]

      if (isAdmin) {
        tasks.push(
          () => trackProgress(apiClient.get<DashboardStats>("/api/buildings/stats"))
            .then(({ data }) => {
              if (isMounted) setStats(data)
            })
            .catch((err) => console.error("전체 통계 조회 실패:", err))
        )
        tasks.push(
          () => trackProgress(apiClient.get<ReviewerSchedule[]>("/api/buildings/reviewer-schedule"))
            .then(({ data }) => {
              if (isMounted) setReviewerSchedule(data)
            })
            .catch((err) => console.error("검토위원 일정 조회 실패:", err))
        )
      }

      tasks.push(
        () => trackProgress(apiClient.get<{ items: PostItem[] }>("/api/announcements", { params: { size: 5 } }))
          .then(({ data }) => {
            if (isMounted) setAnnouncements(data.items)
          })
          .catch((err) => {
            console.error("공지사항 조회 실패:", err)
            if (isMounted) setAnnouncements([])
          }),
        () => trackProgress(apiClient.get<{ items: PostItem[] }>("/api/discussions", { params: { size: 5 } }))
          .then(({ data }) => {
            if (isMounted) setDiscussions(data.items)
          })
          .catch((err) => {
            console.error("토론방 조회 실패:", err)
            if (isMounted) setDiscussions([])
          }),
        () => trackProgress(apiClient.get<{ items: NotificationItem[] }>("/api/notifications/my", { params: { size: 5, page: 1 } }))
          .then(({ data }) => {
            if (isMounted) setNotifications(data.items)
          })
          .catch((err) => {
            console.error("내 알림 조회 실패:", err)
            if (isMounted) setNotifications([])
          }),
        () => trackProgress(apiClient.get<{ items: MyInquiryItem[] }>("/api/reviews/my-inquiries", { params: { size: 5 } }))
          .then(({ data }) => {
            if (isMounted) setMyInquiries(data.items)
          })
          .catch((err) => {
            console.error("내 문의사항 조회 실패:", err)
            if (isMounted) setMyInquiries([])
          }),
      )

      if (isMounted) {
        setTotalTasks(tasks.length)
        setLoadedCount(0)
        setIsLoading(true)
      }
      await runLimited(tasks, 3)
      if (isMounted) {
        setIsLoading(false)
      }
    }
    fetchAll()

    return () => {
      isMounted = false
    }
  }, [isAdmin])

  // 배포차수 필터가 바뀌면 관리자 집계만 다시 부른다(최초 로드는 위 useEffect 담당).
  useEffect(() => {
    if (!isAdmin) return
    if (skipBatchRefetch.current) {
      skipBatchRefetch.current = false
      return
    }
    let cancelled = false
    apiClient
      .get<DashboardStats>("/api/buildings/stats", {
        params: { batch: batchFilter === "all" ? undefined : batchFilter },
      })
      .then(({ data }) => {
        if (!cancelled) setStats(data)
      })
      .catch((err) => console.error("전체 통계 조회 실패:", err))
      .finally(() => {
        if (!cancelled) setStatsRefreshing(false)
      })
    return () => {
      cancelled = true
    }
  }, [batchFilter, isAdmin])

  // 갱신 표시는 이벤트 시점에 켠다(effect 본문에서 setState 하지 않기 위함).
  const handleBatchChange = (value: number | "all") => {
    if (value === batchFilter) return
    setStatsRefreshing(true)
    setBatchFilter(value)
  }

  const loadingPercent = totalTasks > 0
    ? Math.min(100, Math.round((loadedCount / totalTasks) * 100))
    : 0

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">대시보드</h1>
          <p className="text-sm text-muted-foreground">
            {user?.name}님, 환영합니다
          </p>
        </div>
        {isAdmin && (
          <div className="flex items-center gap-2">
            {statsRefreshing && (
              <span className="text-xs text-muted-foreground">집계 갱신 중...</span>
            )}
            <DeployBatchFilter
              value={batchFilter}
              onChange={handleBatchChange}
              counts={stats?.deploy_batch_counts}
            />
          </div>
        )}
      </div>

      {isLoading && (
        <div className="rounded-md border bg-white px-4 py-3">
          <div className="mb-2 flex items-center justify-between text-xs text-muted-foreground">
            <span>대시보드 불러오는 중</span>
            <span>{loadedCount}/{totalTasks || "-"}</span>
          </div>
          <div className="h-2 overflow-hidden rounded-full bg-muted">
            <div
              className="h-full bg-primary transition-all duration-300 ease-out"
              style={{ width: `${loadingPercent}%` }}
              role="progressbar"
              aria-valuenow={loadingPercent}
              aria-valuemin={0}
              aria-valuemax={100}
            />
          </div>
        </div>
      )}

      {/* 단계별 집계 / 현황 — 한 줄 2박스 (xl 이상), 그 이하는 세로 */}
      {isAdmin && stats && (
        <div className="grid gap-4 xl:grid-cols-5 xl:items-stretch">
          <Card className="xl:col-span-3 h-full">
            <CardHeader>
              <CardTitle>단계별 집계</CardTitle>
            </CardHeader>
            <CardContent className="flex-1">
              <FlowStages stats={stats} />
            </CardContent>
          </Card>

          <Card className="xl:col-span-2 h-full">
            <CardHeader>
              <CardTitle>현황</CardTitle>
            </CardHeader>
            <CardContent className="flex-1">
              <div className="flex h-full flex-col gap-3">
                <div className="grid gap-3 sm:grid-cols-3 xl:grid-cols-3 xl:auto-rows-fr">
                  <BreakdownCard
                    title="검토서 미접수"
                    total={stats.docs_waiting_review_preliminary + stats.docs_waiting_review_supplement}
                    accent="blue"
                    items={[
                      { label: "예비", value: stats.docs_waiting_review_preliminary },
                      { label: "보완", value: stats.docs_waiting_review_supplement },
                    ]}
                  />
                  <BreakdownCard
                    title="검토서 제출"
                    total={
                      stats.uploaded_reports_preliminary +
                      stats.uploaded_reports_supplement +
                      stats.deleted_submitted_reports_preliminary +
                      stats.deleted_submitted_reports_supplement
                    }
                    accent="slate"
                    onClick={canManageReports ? () => router.push("/review-files") : undefined}
                    items={[
                      { label: "예비 업로드", value: stats.uploaded_reports_preliminary },
                      { label: "보완 업로드", value: stats.uploaded_reports_supplement },
                      { label: "예비 제출(삭제)", value: stats.deleted_submitted_reports_preliminary },
                      { label: "보완 제출(삭제)", value: stats.deleted_submitted_reports_supplement },
                    ]}
                  />
                  <BreakdownCard
                    title="문의사항"
                    total={
                      stats.inquiry_counts.open +
                      stats.inquiry_counts.asking_agency +
                      stats.inquiry_counts.completed
                    }
                    accent="amber"
                    onClick={() => router.push("/inquiries")}
                    items={[
                      { label: "접수", value: stats.inquiry_counts.open },
                      { label: "관리원문의", value: stats.inquiry_counts.asking_agency },
                      { label: "완료", value: stats.inquiry_counts.completed },
                    ]}
                  />
                </div>
                <DueDateSubmissionStats rows={stats.due_date_submission_stats} />
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* 배포차수별 진행 현황 — 차수 필터와 무관하게 항상 전체 분해를 보여준다 */}
      {isAdmin && stats?.deploy_batch_progress && (
        <Card>
          <CardHeader>
            <CardTitle>배포차수별 진행 현황</CardTitle>
          </CardHeader>
          <CardContent>
            <DeployBatchProgressTable rows={stats.deploy_batch_progress} />
          </CardContent>
        </Card>
      )}

      {/* 내 담당 현황 (상단, 버킷 스타일) */}
      {myStats && myStats.total > 0 && (
        <section className="rounded-2xl border bg-gradient-to-br from-slate-50 to-white p-5 shadow-sm">
          <div className="mb-4 flex items-center gap-2">
            <span className="inline-block h-5 w-1 rounded-full bg-indigo-500" />
            <h2 className="text-lg font-bold">내 담당 현황</h2>
            <span className="text-xs text-muted-foreground">배정된 건물 기준</span>
          </div>

          <div className="space-y-4">
            {/* 1행: 진행 지표 4카드 */}
            <div className="grid gap-3 grid-cols-1 md:grid-cols-2 lg:grid-cols-4">
              <Bucket label="배정" value={myStats.total} tint="indigo" suffix="건" />
              <Bucket label="검토서 미제출" value={myStats.need_review} tint="red" suffix="건" />
              <SubmittedBucket
                preliminary={myStats.submitted_preliminary}
                supplement={myStats.submitted_supplement}
              />
              <FinalBucket counts={myStats.final_counts} />
            </div>

            {/* 구분선 */}
            <div className="border-t border-slate-200" />

            {/* 2행: 검토서 요청 예정일 기준 미제출 6버킷 */}
            <div>
              <p className="mb-2 text-sm font-medium text-slate-700">
                검토서 미제출 일정
                <span className="ml-2 text-xs text-muted-foreground">
                  (예정일 기준, 초과는 미제출 지난 건)
                </span>
              </p>
              <div className="grid gap-2 grid-cols-3 md:grid-cols-6">
                <Bucket
                  label="미제출 총합"
                  value={myStats.schedule_counts.in_progress}
                  tint={myStats.schedule_counts.in_progress > 0 ? "red" : "slate"}
                  compact
                />
                <Bucket
                  label="D-3"
                  value={myStats.schedule_counts.d_minus_3}
                  tint={myStats.schedule_counts.d_minus_3 > 0 ? "amber" : "slate"}
                  compact
                />
                <Bucket
                  label="D-2"
                  value={myStats.schedule_counts.d_minus_2}
                  tint={myStats.schedule_counts.d_minus_2 > 0 ? "amber" : "slate"}
                  compact
                />
                <Bucket
                  label="D-1"
                  value={myStats.schedule_counts.d_minus_1}
                  tint={myStats.schedule_counts.d_minus_1 > 0 ? "amber" : "slate"}
                  compact
                />
                <Bucket
                  label="D-day"
                  value={myStats.schedule_counts.d_day}
                  tint={myStats.schedule_counts.d_day > 0 ? "orange" : "slate"}
                  compact
                />
                <Bucket
                  label="초과"
                  value={myStats.schedule_counts.overdue}
                  tint={myStats.schedule_counts.overdue > 0 ? "red" : "slate"}
                  compact
                />
              </div>
            </div>
          </div>
        </section>
      )}

      {/* 상단 위젯 — 공지사항 / 카톡 알림 / 토론방 / 나의 문의사항 */}
      <div className="grid gap-4 md:grid-cols-2">
        {/* 공지사항 */}
        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-3">
            <CardTitle className="text-base">공지사항</CardTitle>
            <button
              className="text-xs text-primary hover:underline"
              onClick={() => router.push("/announcements")}
            >
              전체 보기 →
            </button>
          </CardHeader>
          <CardContent className="space-y-2">
            {announcements === null ? (
              <ListSkeleton />
            ) : announcements.length === 0 ? (
              <p className="text-sm text-muted-foreground py-2">등록된 공지가 없습니다.</p>
            ) : (
              announcements.map((a) => (
                <div
                  key={a.id}
                  className="flex items-center justify-between gap-2 rounded-md border p-2 cursor-pointer hover:bg-muted/30"
                  onClick={() => router.push(`/announcements/${a.id}`)}
                >
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-medium">{a.title}</p>
                    <p className="text-xs text-muted-foreground">
                      {a.author_name} · {new Date(a.created_at).toLocaleDateString("ko-KR")}
                    </p>
                  </div>
                  {a.comment_count > 0 && (
                    <Badge variant="secondary" className="text-xs shrink-0">
                      💬 {a.comment_count}
                    </Badge>
                  )}
                </div>
              ))
            )}
          </CardContent>
        </Card>

        {/* 내가 받은 카톡 알림 */}
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="text-base">내가 받은 카톡 알림</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2">
            {notifications === null ? (
              <ListSkeleton />
            ) : notifications.length === 0 ? (
              <p className="text-sm text-muted-foreground py-2">받은 알림이 없습니다.</p>
            ) : (
              notifications.map((n) => (
                <div
                  key={n.id}
                  className="rounded-md border p-2"
                >
                  <div className="flex items-center gap-2">
                    <Badge variant="outline" className="text-xs shrink-0">
                      {TEMPLATE_LABELS[n.template_type] ?? n.template_type}
                    </Badge>
                    <p className="truncate text-sm font-medium">{n.title}</p>
                  </div>
                  {n.message && (
                    <p className="mt-1 text-xs text-muted-foreground line-clamp-2 whitespace-pre-wrap break-words">
                      {n.message}
                    </p>
                  )}
                  <p className="mt-1 text-xs text-muted-foreground">
                    {new Date(n.sent_at ?? n.created_at).toLocaleString("ko-KR")}
                  </p>
                </div>
              ))
            )}
          </CardContent>
        </Card>

        {/* 토론방 */}
        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-3">
            <CardTitle className="text-base">토론방</CardTitle>
            <button
              className="text-xs text-primary hover:underline"
              onClick={() => router.push("/discussions")}
            >
              전체 보기 →
            </button>
          </CardHeader>
          <CardContent className="space-y-2">
            {discussions === null ? (
              <ListSkeleton />
            ) : discussions.length === 0 ? (
              <p className="text-sm text-muted-foreground py-2">등록된 글이 없습니다.</p>
            ) : (
              discussions.map((d) => (
                <div
                  key={d.id}
                  className="flex items-center justify-between gap-2 rounded-md border p-2 cursor-pointer hover:bg-muted/30"
                  onClick={() => router.push(`/discussions/${d.id}`)}
                >
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-medium">{d.title}</p>
                    <p className="text-xs text-muted-foreground">
                      {d.author_name} · {new Date(d.created_at).toLocaleDateString("ko-KR")}
                    </p>
                  </div>
                  {d.comment_count > 0 && (
                    <Badge variant="secondary" className="text-xs shrink-0">
                      💬 {d.comment_count}
                    </Badge>
                  )}
                </div>
              ))
            )}
          </CardContent>
        </Card>

        {/* 나의 문의사항 */}
        <Card>
          <CardHeader className="flex flex-row items-center justify-between pb-3">
            <CardTitle className="text-base">나의 문의사항</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2">
            {myInquiries === null ? (
              <ListSkeleton />
            ) : myInquiries.length === 0 ? (
              <p className="text-sm text-muted-foreground py-2">작성한 문의가 없습니다.</p>
            ) : (
              myInquiries.map((q) => (
                <div
                  key={q.id}
                  className="rounded-md border p-2 cursor-pointer hover:bg-muted/30"
                  onClick={() =>
                    router.push(`/buildings/${q.building_id}`)
                  }
                >
                  <div className="flex items-center gap-2">
                    <Badge
                      variant={q.status === "completed" ? "default" : "outline"}
                      className="text-xs shrink-0"
                    >
                      {INQUIRY_STATUS_LABELS[q.status] ?? q.status}
                    </Badge>
                    <p className="truncate text-sm font-medium font-mono">{q.mgmt_no}</p>
                  </div>
                  <p className="mt-1 text-xs text-muted-foreground line-clamp-2 whitespace-pre-wrap break-words">
                    {q.content}
                  </p>
                  <p className="mt-1 text-xs text-muted-foreground">
                    {new Date(q.created_at).toLocaleDateString("ko-KR")}
                  </p>
                </div>
              ))
            )}
          </CardContent>
        </Card>
      </div>

      {/* 검토위원별 일정관리 (관리자 전용) */}
      {isAdmin && reviewerSchedule.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>검토위원별 일정관리</CardTitle>
            <p className="mt-1 text-xs text-muted-foreground">
              검토서 미제출 건을 오늘 기준으로 D-3 ~ 초과로 분류. 긴급도 높은 순.
            </p>
          </CardHeader>
          <CardContent>
            <div className="rounded-md border max-h-[500px] overflow-y-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>검토위원</TableHead>
                    <TableHead className="w-[150px]">일정 준수율</TableHead>
                    <TableHead className="w-[80px] text-center">미제출</TableHead>
                    <TableHead className="w-[60px] text-center">D-3</TableHead>
                    <TableHead className="w-[60px] text-center">D-2</TableHead>
                    <TableHead className="w-[60px] text-center">D-1</TableHead>
                    <TableHead className="w-[70px] text-center">D-day</TableHead>
                    <TableHead className="w-[70px] text-center">초과</TableHead>
                    <TableHead className="w-[70px] text-center">카카오</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {reviewerSchedule.map((r) => (
                    <TableRow key={r.reviewer_user_id}>
                      <TableCell className="font-medium">{r.reviewer_name}</TableCell>
                      <TableCell>
                        <OnTimeRateBar rate={r.on_time_rate} />
                      </TableCell>
                      <TableCell className="text-center">{r.in_progress}</TableCell>
                      <TableCell className="text-center">
                        {r.d_minus_3 > 0 ? r.d_minus_3 : "-"}
                      </TableCell>
                      <TableCell className="text-center">
                        {r.d_minus_2 > 0 ? r.d_minus_2 : "-"}
                      </TableCell>
                      <TableCell className="text-center">
                        {r.d_minus_1 > 0 ? (
                          <Badge variant="secondary">{r.d_minus_1}</Badge>
                        ) : "-"}
                      </TableCell>
                      <TableCell className="text-center">
                        {r.d_day > 0 ? (
                          <Badge variant="default">{r.d_day}</Badge>
                        ) : "-"}
                      </TableCell>
                      <TableCell className="text-center">
                        {r.overdue > 0 ? (
                          <Badge variant="destructive">{r.overdue}</Badge>
                        ) : "-"}
                      </TableCell>
                      <TableCell className="text-center text-xs">
                        {r.kakao_matched ? "✓" : "✗"}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          </CardContent>
        </Card>
      )}

    </div>
  )
}

function ListSkeleton({ rows = 3 }: { rows?: number }) {
  return (
    <div className="space-y-2" aria-label="목록 로딩 중">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} className="rounded-md border p-2">
          <Skeleton className="h-4 w-3/5" />
          <Skeleton className="mt-2 h-3 w-2/5" />
        </div>
      ))}
    </div>
  )
}

type BucketTint = "indigo" | "red" | "green" | "blue" | "orange" | "slate" | "amber"

const BUCKET_VALUE_COLOR: Record<BucketTint, string> = {
  indigo: "text-indigo-600",
  red: "text-red-600",
  green: "text-emerald-600",
  blue: "text-blue-600",
  orange: "text-orange-600",
  slate: "text-slate-800",
  amber: "text-amber-600",
}

const BUCKET_ACCENT: Record<BucketTint, string> = {
  indigo: "before:bg-indigo-500",
  red: "before:bg-red-500",
  green: "before:bg-emerald-500",
  blue: "before:bg-blue-500",
  orange: "before:bg-orange-500",
  slate: "before:bg-slate-400",
  amber: "before:bg-amber-500",
}

function SubmittedBucket({
  preliminary,
  supplement,
}: {
  preliminary: number
  supplement: number
}) {
  const total = preliminary + supplement
  return (
    <div className="relative overflow-hidden rounded-xl border bg-white p-4 transition-all hover:shadow-md before:absolute before:left-0 before:top-0 before:h-full before:w-1 before:bg-emerald-500">
      <p className="text-xs font-medium text-muted-foreground">제출 검토서</p>
      <div className="mt-2 flex items-baseline gap-1">
        <p className="text-3xl font-bold tracking-tight text-emerald-600">
          {total.toLocaleString()}
        </p>
        <span className="text-sm text-muted-foreground">건</span>
      </div>
      <div className="mt-2 flex gap-3 text-xs text-muted-foreground">
        <span>예비 <strong className="text-slate-700">{preliminary}</strong></span>
        <span>보완 <strong className="text-slate-700">{supplement}</strong></span>
      </div>
    </div>
  )
}

function FinalBucket({ counts }: { counts: FinalCounts }) {
  const total =
    counts.pass +
    counts.pass_supplement +
    counts.fail_simple_error +
    counts.fail_recalculate +
    counts.fail_no_response +
    counts.excluded +
    counts.excluded_no_submission +
    counts.fail
  return (
    <div className="relative overflow-hidden rounded-xl border bg-white p-4 transition-all hover:shadow-md before:absolute before:left-0 before:top-0 before:h-full before:w-1 before:bg-violet-500">
      <p className="text-xs font-medium text-muted-foreground">최종 완료</p>
      <div className="mt-2 flex items-baseline gap-1">
        <p className="text-3xl font-bold tracking-tight text-violet-600">
          {total.toLocaleString()}
        </p>
        <span className="text-sm text-muted-foreground">건</span>
      </div>
      <div className="mt-2 grid grid-cols-2 gap-x-3 gap-y-0.5 text-xs text-muted-foreground">
        <span>적합 <strong className="text-emerald-700">{counts.pass}</strong></span>
        <span>보완적합 <strong className="text-blue-700">{counts.pass_supplement}</strong></span>
        <span>부적합(단순오류) <strong className="text-red-700">{counts.fail_simple_error}</strong></span>
        <span>부적합(재계산) <strong className="text-red-700">{counts.fail_recalculate}</strong></span>
        <span>부적합(미회신) <strong className="text-red-700">{counts.fail_no_response}</strong></span>
        <span>대상제외 <strong className="text-slate-700">{counts.excluded}</strong></span>
        <span>대상제외(미제출) <strong className="text-slate-700">{counts.excluded_no_submission}</strong></span>
        {counts.fail > 0 && (
          <span>부적합(기존) <strong className="text-red-700">{counts.fail}</strong></span>
        )}
      </div>
    </div>
  )
}

type BreakdownAccent = "blue" | "slate" | "amber" | "green" | "violet" | "indigo"

const BREAKDOWN_BAR: Record<BreakdownAccent, string> = {
  blue: "before:bg-blue-500",
  slate: "before:bg-slate-500",
  amber: "before:bg-amber-500",
  green: "before:bg-emerald-500",
  violet: "before:bg-violet-500",
  indigo: "before:bg-indigo-500",
}

const BREAKDOWN_VALUE: Record<BreakdownAccent, string> = {
  blue: "text-blue-600",
  slate: "text-slate-700",
  amber: "text-amber-600",
  green: "text-emerald-600",
  violet: "text-violet-600",
  indigo: "text-indigo-600",
}

const DUE_DATE_PHASE_LABELS: Record<DueDateSubmissionStat["phase_group"], string> = {
  preliminary: "예비",
  supplement: "보완",
}

function formatDashboardDate(value: string | null) {
  return value ? value.replaceAll("-", ".") : "-"
}

function BreakdownCard({
  title,
  total,
  items,
  accent = "slate",
  onClick,
}: {
  title: string
  total: number
  items: { label: string; value: number }[]
  accent?: BreakdownAccent
  onClick?: () => void
}) {
  return (
    <div
      onClick={onClick}
      role={onClick ? "button" : undefined}
      tabIndex={onClick ? 0 : undefined}
      onKeyDown={(e) => {
        if (!onClick) return
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault()
          onClick()
        }
      }}
      className={`
        relative flex h-full flex-col overflow-hidden rounded-xl border bg-white p-4 transition-all hover:shadow-md
        before:absolute before:left-0 before:top-0 before:h-full before:w-1 ${BREAKDOWN_BAR[accent]}
        ${onClick ? "cursor-pointer focus:outline-none focus:ring-2 focus:ring-primary/40" : ""}
      `}
    >
      <p className="text-xs font-medium text-muted-foreground">{title}</p>
      <div className="mt-2 flex items-baseline gap-1">
        <p className={`text-3xl font-bold tracking-tight ${BREAKDOWN_VALUE[accent]}`}>
          {total.toLocaleString()}
        </p>
        <span className="text-sm text-muted-foreground">건</span>
      </div>
      <div className="mt-2 flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-muted-foreground">
        {items.map((it) => (
          <span key={it.label}>
            {it.label} <strong className="text-slate-700">{it.value}</strong>
          </span>
        ))}
      </div>
    </div>
  )
}

function DueDateSubmissionStats({ rows }: { rows: DueDateSubmissionStat[] }) {
  return (
    <div className="border-t pt-3">
      <div className="mb-2 flex items-center justify-between gap-2">
        <p className="text-xs font-medium text-muted-foreground">
          제출예정일별 제출 현황
        </p>
        <span className="text-xs text-muted-foreground">
          {rows.length.toLocaleString()}건
        </span>
      </div>
      {rows.length === 0 ? (
        <div className="rounded-md border px-3 py-4 text-center text-sm text-muted-foreground">
          미제출 예정일 없음
        </div>
      ) : (
        <div className="max-h-52 overflow-y-auto rounded-md border">
          <Table>
            <TableHeader className="sticky top-0 bg-white">
              <TableRow>
                <TableHead className="h-8">접수일</TableHead>
                <TableHead className="h-8">제출예정일</TableHead>
                <TableHead className="h-8 w-[80px] text-center">예비/보완</TableHead>
                <TableHead className="h-8 w-[70px] text-right">제출</TableHead>
                <TableHead className="h-8 w-[70px] text-right">미제출</TableHead>
                <TableHead className="h-8 w-[70px] text-right">합계</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow
                  key={`${row.doc_received_at ?? "none"}-${row.report_due_date}-${row.phase_group}`}
                >
                  <TableCell className="h-8 font-mono text-xs">
                    {formatDashboardDate(row.doc_received_at)}
                  </TableCell>
                  <TableCell className="h-8 font-mono text-xs">
                    {formatDashboardDate(row.report_due_date)}
                  </TableCell>
                  <TableCell className="h-8 text-center">
                    {DUE_DATE_PHASE_LABELS[row.phase_group]}
                  </TableCell>
                  <TableCell className="h-8 text-right text-emerald-700">
                    {row.submitted.toLocaleString()}
                  </TableCell>
                  <TableCell className="h-8 text-right text-red-600">
                    {row.not_submitted.toLocaleString()}
                  </TableCell>
                  <TableCell className="h-8 text-right font-medium">
                    {row.total.toLocaleString()}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
    </div>
  )
}

function Bucket({
  label,
  value,
  tint = "slate",
  suffix,
  suffixSmall,
  compact,
}: {
  label: string
  value: number | string
  tint?: BucketTint
  suffix?: string
  suffixSmall?: boolean
  compact?: boolean
}) {
  if (compact) {
    return (
      <div className="rounded-lg border bg-white p-2 text-center transition-all hover:border-slate-300 hover:shadow-sm">
        <p className="text-[11px] text-muted-foreground">{label}</p>
        <p className={`mt-0.5 text-xl font-bold ${BUCKET_VALUE_COLOR[tint]}`}>
          {typeof value === "number" ? value.toLocaleString() : value}
        </p>
      </div>
    )
  }

  return (
    <div
      className={`
        relative overflow-hidden rounded-xl border bg-white p-4 transition-all hover:shadow-md
        before:absolute before:left-0 before:top-0 before:h-full before:w-1 ${BUCKET_ACCENT[tint]}
      `}
    >
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <div className="mt-2 flex items-baseline gap-1 flex-wrap">
        <p className={`text-3xl font-bold tracking-tight ${BUCKET_VALUE_COLOR[tint]}`}>
          {typeof value === "number" ? value.toLocaleString() : value}
        </p>
        {suffix && (
          <span className={`${suffixSmall ? "text-[11px]" : "text-sm"} text-muted-foreground`}>
            {suffix}
          </span>
        )}
      </div>
    </div>
  )
}

function OnTimeRateBar({ rate }: { rate: number | null }) {
  if (rate === null) {
    return <span className="text-xs text-muted-foreground">-</span>
  }
  const colorClass =
    rate >= 80 ? "bg-emerald-500"
    : rate >= 50 ? "bg-amber-500"
    : "bg-red-500"
  return (
    <div className="flex items-center gap-2">
      <div className="h-2 w-20 overflow-hidden rounded-full bg-slate-200">
        <div
          className={`h-full ${colorClass}`}
          style={{ width: `${Math.min(100, Math.max(0, rate))}%` }}
        />
      </div>
      <span className="w-10 text-right text-xs font-medium text-slate-700">{rate}%</span>
    </div>
  )
}

const DEPLOY_BATCH_PROGRESS_COLUMNS = [
  { key: "not_distributed", label: "미배포" },
  { key: "preliminary", label: "예비검토" },
  { key: "supplement", label: "보완검토" },
  { key: "completed", label: "최종완료" },
  { key: "total", label: "총합" },
] as const

function DeployBatchProgressTable({ rows }: { rows: DeployBatchProgress[] }) {
  // 1~5차수는 접수 전이라도 항상 보여주고, 미분류 행은 실제 건이 있을 때만 노출한다.
  const visibleRows = rows.filter((row) => row.batch !== null || row.total > 0)
  const totals = visibleRows.reduce(
    (acc, row) => ({
      not_distributed: acc.not_distributed + row.not_distributed,
      preliminary: acc.preliminary + row.preliminary,
      supplement: acc.supplement + row.supplement,
      completed: acc.completed + row.completed,
      total: acc.total + row.total,
    }),
    {
      not_distributed: 0,
      preliminary: 0,
      supplement: 0,
      completed: 0,
      total: 0,
    },
  )

  if (visibleRows.length === 0) {
    return <p className="py-6 text-center text-sm text-muted-foreground">집계할 건이 없습니다</p>
  }

  return (
    <div className="overflow-x-auto">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="w-24">배포차수</TableHead>
            {DEPLOY_BATCH_PROGRESS_COLUMNS.map((column) => (
              <TableHead
                key={column.key}
                className={`text-center ${column.key === "total" ? "border-l" : ""}`}
              >
                {column.label}
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {visibleRows.map((row) => (
            <TableRow key={row.batch ?? "none"} className={row.total === 0 ? "text-muted-foreground" : ""}>
              <TableCell className="font-medium">
                {row.batch === null ? "미분류" : `${row.batch}차수`}
              </TableCell>
              {DEPLOY_BATCH_PROGRESS_COLUMNS.map((column) => (
                <TableCell
                  key={column.key}
                  className={`text-center ${
                    column.key === "total" ? "border-l font-medium" : ""
                  }`}
                >
                  {row[column.key].toLocaleString()}
                </TableCell>
              ))}
            </TableRow>
          ))}
          <TableRow className="border-t-2 font-bold">
            <TableCell>합계</TableCell>
            {DEPLOY_BATCH_PROGRESS_COLUMNS.map((column) => (
              <TableCell
                key={column.key}
                className={`text-center ${column.key === "total" ? "border-l" : ""}`}
              >
                {totals[column.key].toLocaleString()}
              </TableCell>
            ))}
          </TableRow>
        </TableBody>
      </Table>
      <p className="mt-2 text-xs text-muted-foreground">
        미배포 = 총합 - (예비검토 + 보완검토 + 최종완료). 미배정 건과 배정완료 단계가 함께 들어갑니다.
      </p>
    </div>
  )
}

function FlowStages({ stats }: { stats: DashboardStats }) {
  const phaseCounts = stats.phase_counts

  const preliminaryReceived = phaseCounts["doc_received"] || 0
  const preliminarySubmitted = phaseCounts["preliminary"] || 0
  const preliminaryTotal = preliminaryReceived + preliminarySubmitted

  const supplementRows = [1, 2, 3].map((n) => ({
    nth: n,
    received: phaseCounts[`supplement_${n}_received`] || 0,
    submitted: phaseCounts[`supplement_${n}`] || 0,
  }))
  const supplementTotal = supplementRows.reduce(
    (acc, r) => acc + r.received + r.submitted,
    0,
  )

  const finalTotal =
    stats.final_counts.pass +
    stats.final_counts.pass_supplement +
    stats.final_counts.fail_simple_error +
    stats.final_counts.fail_recalculate +
    stats.final_counts.fail_no_response +
    stats.final_counts.excluded +
    stats.final_counts.excluded_no_submission +
    stats.final_counts.fail

  return (
    <div className="flex h-full flex-col items-stretch gap-3 lg:flex-row lg:items-stretch">
      <FlowStageCard
        title="총 등록건"
        total={stats.total}
        accent="indigo"
        items={[{ label: "미배포", value: stats.assigned }]}
      />
      {/* 총 등록건은 전체 요약. 진행 단계와 구분해 화살표 대신 세로선으로 분리 */}
      <div
        className="hidden self-stretch lg:block lg:border-l lg:border-slate-200 lg:mx-1"
        aria-hidden
      />
      <FlowStageCard
        title="예비검토"
        total={preliminaryTotal}
        accent="slate"
        items={[
          { label: "접수", value: preliminaryReceived },
          { label: "제출", value: preliminarySubmitted },
        ]}
      />
      <FlowArrow />
      <FlowStageCard
        title="보완검토"
        total={supplementTotal}
        accent="amber"
        items={supplementRows.flatMap((r) => [
          { label: `${r.nth}차 접수`, value: r.received },
          { label: `${r.nth}차 제출`, value: r.submitted },
        ])}
        itemCols={2}
      />
      <FlowArrow />
      <FlowStageCard
        title="최종 완료"
        total={finalTotal}
        accent="green"
        items={[
          { label: "적합", value: stats.final_counts.pass },
          { label: "보완적합", value: stats.final_counts.pass_supplement },
          { label: "부적합(단순오류)", value: stats.final_counts.fail_simple_error },
          { label: "부적합(재계산)", value: stats.final_counts.fail_recalculate },
          { label: "부적합(미회신)", value: stats.final_counts.fail_no_response },
          { label: "대상제외", value: stats.final_counts.excluded },
          { label: "대상제외(미제출)", value: stats.final_counts.excluded_no_submission },
          ...(stats.final_counts.fail > 0
            ? [{ label: "부적합(기존)", value: stats.final_counts.fail }]
            : []),
        ]}
      />
    </div>
  )
}

function FlowArrow() {
  return (
    <div className="flex items-center justify-center text-slate-400">
      <span className="text-2xl lg:rotate-0 rotate-90 select-none" aria-hidden>→</span>
    </div>
  )
}

function FlowStageCard({
  title,
  total,
  items,
  accent,
  itemCols = 1,
}: {
  title: string
  total: number
  items: { label: string; value: number }[]
  accent: BreakdownAccent
  itemCols?: 1 | 2
}) {
  return (
    <div
      className={`
        relative flex h-full flex-1 flex-col overflow-hidden rounded-xl border bg-white p-4 transition-all hover:shadow-sm
        before:absolute before:left-0 before:top-0 before:h-full before:w-1 ${BREAKDOWN_BAR[accent]}
      `}
    >
      <p className="text-xs font-medium text-muted-foreground">{title}</p>
      <div className="mt-2 flex items-baseline gap-1">
        <p className={`text-3xl font-bold tracking-tight ${BREAKDOWN_VALUE[accent]}`}>
          {total.toLocaleString()}
        </p>
        <span className="text-sm text-muted-foreground">건</span>
      </div>
      {items.length > 0 && (
        <div
          className={`mt-3 grid gap-x-3 gap-y-0.5 text-xs text-muted-foreground ${
            itemCols === 2 ? "grid-cols-2" : "grid-cols-1"
          }`}
        >
          {items.map((it) => (
            <div key={it.label} className="flex items-center justify-between">
              <span>{it.label}</span>
              <strong className="text-slate-700">{it.value}</strong>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
