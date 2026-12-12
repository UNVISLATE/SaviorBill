import { useMemo, useState } from "react"
import { useNavigate } from "react-router-dom"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { CheckCircle2, ExternalLink, RefreshCw, Undo2, XCircle } from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { useProfileDialog } from "@/hooks/use-profile-dialog"
import { useDataTableQuery } from "@/hooks/use-data-table"
import { DataTable, type DataTableColumn } from "@/components/data-table/DataTable"
import { Badge } from "@/components/shadsnui/badge"
import { Button } from "@/components/shadsnui/button"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/shadsnui/dialog"
import { Input } from "@/components/shadsnui/input"
import { Textarea } from "@/components/shadsnui/textarea"
import { toastError, toastSuccess } from "@/lib/toast"

interface AdminTask {
  id: number
  created_at: string
  updated_at: string
  task_type: string
  status: string
  severity: string
  ref_type: string | null
  ref_id: number | null
  payload: Record<string, unknown>
  required_perm: string | null
  last_error: string | null
  notes: string | null
  account_id: number | null
  account_login: string | null
  service_id: number | null
  service_name: string | null
  order_id: number | null
  payment_id: number | null
  payment_status: string | null
  payment_amount: string | null
  payment_currency: string | null
  order_status: string | null
  order_price: string | null
}

interface OperationsPageData {
  items: AdminTask[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

interface OperationsSummary {
  visible: number
  open: number
  in_progress: number
  critical: number
}

const TYPE_LABEL: Record<string, string> = {
  payment_review: "Платёж: нужно решение",
  payment_refund_required: "Платёж: возврат",
  payment_fulfillment_error: "Платёж: ошибка выдачи",
  payment_refunding: "Платёж: возврат в процессе",
  delivery_review: "Выдача: нужно решение",
  delivery_refund_required: "Выдача: возврат",
  plugin_migration_failed: "Плагин: миграции",
}

const SEVERITY_VARIANT: Record<string, "default" | "destructive" | "secondary" | "outline"> = {
  critical: "destructive",
  error: "destructive",
  warning: "secondary",
  info: "outline",
}

const STATUS_VARIANT: Record<string, "default" | "destructive" | "secondary" | "outline"> = {
  open: "secondary",
  in_progress: "default",
  review: "destructive",
  refunding: "secondary",
  failed: "destructive",
  paid: "default",
}

function fmtDate(value: string): string {
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString("ru-RU")
}

function reasonOf(task: AdminTask): string {
  const reason = task.payload?.reason
  if (typeof reason === "string" && reason) return reason
  if (task.last_error) return task.last_error
  return "—"
}

function money(task: AdminTask): string {
  if (task.payment_amount) {
    return `${task.payment_amount} ${task.payment_currency ?? ""}`.trim()
  }
  if (task.order_price) return task.order_price
  return "—"
}

export function OperationsPage() {
  const { can } = useAuth()
  const { openUserProfile } = useProfileDialog()
  const navigate = useNavigate()
  const qc = useQueryClient()
  const table = useDataTableQuery()
  const [selected, setSelected] = useState<AdminTask | null>(null)
  const [notes, setNotes] = useState("")
  const [resolution, setResolution] = useState("resolved")
  const canResolve = can("operations.resolve")
  const canRecheck = can("purchases.recheck")
  const canRefund = can("purchases.refund")

  const { data, isLoading, isError } = useQuery<OperationsPageData>({
    queryKey: ["admin-operations", table.limit, table.offset, table.sort, table.search],
    queryFn: async () =>
      (
        await api.get("/v1/admin/operations", {
          params: {
            limit: table.limit,
            offset: table.offset,
            sort: table.sort ?? undefined,
            q: table.search || undefined,
          },
        })
      ).data,
    refetchInterval: 15_000,
    placeholderData: (prev) => prev,
  })

  const { data: summary } = useQuery<OperationsSummary>({
    queryKey: ["admin-operations-summary"],
    queryFn: async () => (await api.get("/v1/admin/operations/summary")).data,
    refetchInterval: 30_000,
  })

  const invalidate = () => {
    void qc.invalidateQueries({ queryKey: ["admin-operations"] })
    void qc.invalidateQueries({ queryKey: ["admin-operations-summary"] })
    void qc.invalidateQueries({ queryKey: ["admin-payments"] })
  }

  const refreshSelected = async (taskId: number) => {
    try {
      const { data: fresh } = await api.get<AdminTask>(`/v1/admin/operations/${taskId}`)
      setSelected(fresh)
    } catch {
      // Задача могла закрыться параллельно — список обновится по invalidate.
    }
  }

  const resolve = useMutation({
    mutationFn: async (task: AdminTask) =>
      api.post(`/v1/admin/operations/${task.id}/resolve`, {
        resolution: resolution.trim() || "resolved",
        notes: notes.trim() || null,
      }),
    onSuccess: () => {
      toastSuccess("Задача закрыта")
      setSelected(null)
      setNotes("")
      invalidate()
    },
    onError: (e: unknown) => toastError("Не удалось закрыть задачу", getErrorDetail(e)),
  })

  const ignore = useMutation({
    mutationFn: async (task: AdminTask) =>
      api.post(`/v1/admin/operations/${task.id}/ignore`, {
        notes: notes.trim() || null,
      }),
    onSuccess: () => {
      toastSuccess("Задача проигнорирована")
      setSelected(null)
      setNotes("")
      invalidate()
    },
    onError: (e: unknown) => toastError("Не удалось проигнорировать задачу", getErrorDetail(e)),
  })

  const recheck = useMutation({
    mutationFn: async (paymentId: number) =>
      api.post(`/v1/admin/purchases/${paymentId}/recheck`),
    onSuccess: async () => {
      toastSuccess("Платёж перепроверен")
      invalidate()
      if (selected) await refreshSelected(selected.id)
    },
    onError: (e: unknown) => toastError("Не удалось проверить платёж", getErrorDetail(e)),
  })

  const refund = useMutation({
    mutationFn: async (paymentId: number) =>
      api.post(`/v1/admin/purchases/${paymentId}/refund`),
    onSuccess: async () => {
      toastSuccess("Возврат инициирован")
      invalidate()
      if (selected) await refreshSelected(selected.id)
    },
    onError: (e: unknown) => toastError("Не удалось оформить возврат", getErrorDetail(e)),
  })

  const columns: DataTableColumn<AdminTask>[] = useMemo(
    () => [
      {
        key: "task_type",
        header: "Задача",
        render: (task) => (
          <div className="space-y-1">
            <div className="text-sm font-medium">
              {TYPE_LABEL[task.task_type] ?? task.task_type}
            </div>
            <div className="flex items-center gap-1.5">
              <Badge variant={SEVERITY_VARIANT[task.severity] ?? "outline"}>
                {task.severity}
              </Badge>
              <Badge variant="outline">{task.status}</Badge>
            </div>
          </div>
        ),
      },
      {
        header: "Клиент",
        render: (task) =>
          task.account_id ? (
            <button
              type="button"
              onClick={(e) => {
                e.stopPropagation()
                openUserProfile(task.account_id as number)
              }}
              className="font-mono text-xs text-primary hover:underline"
            >
              {task.account_login ?? `#${task.account_id}`}
            </button>
          ) : (
            <span className="text-xs text-muted-foreground">—</span>
          ),
      },
      {
        header: "Услуга",
        render: (task) =>
          task.service_id ? (
            <div className="text-xs">
              <div className="font-medium">{task.service_name ?? "—"}</div>
              <div className="font-mono text-muted-foreground">#{task.service_id}</div>
            </div>
          ) : (
            <span className="text-xs text-muted-foreground">—</span>
          ),
      },
      {
        header: "Сумма / статус",
        render: (task) => (
          <div className="space-y-1 text-xs">
            <div className="font-mono tabular-nums">{money(task)}</div>
            {(task.payment_status || task.order_status) && (
              <Badge
                variant={
                  STATUS_VARIANT[task.payment_status ?? task.order_status ?? ""] ?? "outline"
                }
              >
                {task.payment_status ?? task.order_status}
              </Badge>
            )}
          </div>
        ),
      },
      {
        header: "Причина",
        render: (task) => (
          <div className="max-w-56 truncate text-xs" title={reasonOf(task)}>
            {reasonOf(task)}
          </div>
        ),
      },
      {
        key: "created_at",
        header: "Создана",
        render: (task) => (
          <span className="whitespace-nowrap text-xs text-muted-foreground">
            {fmtDate(task.created_at)}
          </span>
        ),
      },
    ],
    [openUserProfile],
  )

  const openTask = (task: AdminTask) => {
    setSelected(task)
    setNotes(task.notes ?? "")
    setResolution("resolved")
  }

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold">Операции</h1>
        <p className="text-xs text-muted-foreground">
          Платежи, возвраты и выдача, которые требуют решения. Обновляется автоматически.
        </p>
      </div>

      <div className="grid gap-3 sm:grid-cols-4">
        <div className="rounded-lg border bg-card px-4 py-3">
          <p className="text-xs text-muted-foreground">Всего</p>
          <p className="text-xl font-semibold tabular-nums">{summary?.visible ?? 0}</p>
        </div>
        <div className="rounded-lg border bg-card px-4 py-3">
          <p className="text-xs text-muted-foreground">Открыто</p>
          <p className="text-xl font-semibold tabular-nums">{summary?.open ?? 0}</p>
        </div>
        <div className="rounded-lg border bg-card px-4 py-3">
          <p className="text-xs text-muted-foreground">В работе</p>
          <p className="text-xl font-semibold tabular-nums">{summary?.in_progress ?? 0}</p>
        </div>
        <div className="rounded-lg border bg-card px-4 py-3">
          <p className="text-xs text-muted-foreground">Критичные</p>
          <p className="text-xl font-semibold tabular-nums text-destructive">
            {summary?.critical ?? 0}
          </p>
        </div>
      </div>

      <DataTable
        columns={columns}
        data={data?.items ?? []}
        total={data?.total ?? 0}
        isLoading={isLoading}
        isError={isError}
        getRowId={(task) => task.id}
        onRowClick={openTask}
        sort={table.sort}
        onToggleSort={table.toggleSort}
        searchValue={table.searchInput}
        onSearchChange={table.setSearchInput}
        searchPlaceholder="Тип, клиент, услуга, причина…"
        emptyMessage="Очередь пуста"
        emptyHint="Все платежи и выдачи обработаны автоматически."
        limit={table.limit}
        offset={table.offset}
        hasMore={data?.has_more ?? false}
        onLimitChange={table.changeLimit}
        onOffsetChange={table.setOffset}
      />

      <Dialog open={selected !== null} onOpenChange={(v) => !v && setSelected(null)}>
        <DialogContent className="sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>
              {selected ? TYPE_LABEL[selected.task_type] ?? selected.task_type : "Задача"}
            </DialogTitle>
          </DialogHeader>
          {selected && (
            <div className="space-y-4">
              <div className="grid gap-3 rounded-lg border bg-muted/20 p-3 text-sm sm:grid-cols-3">
                <div>
                  <p className="text-xs text-muted-foreground">Клиент</p>
                  {selected.account_id ? (
                    <button
                      type="button"
                      onClick={() => openUserProfile(selected.account_id as number)}
                      className="font-mono text-primary hover:underline"
                    >
                      {selected.account_login ?? `#${selected.account_id}`}
                    </button>
                  ) : (
                    <p>—</p>
                  )}
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Услуга</p>
                  <p>{selected.service_name ?? "—"}</p>
                  {selected.service_id && (
                    <p className="font-mono text-xs text-muted-foreground">
                      #{selected.service_id}
                    </p>
                  )}
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Сумма</p>
                  <p className="font-mono tabular-nums">{money(selected)}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Платёж</p>
                  <p className="font-mono text-xs">
                    {selected.payment_id ? `#${selected.payment_id}` : "—"}
                  </p>
                  {selected.payment_status && (
                    <Badge
                      variant={STATUS_VARIANT[selected.payment_status] ?? "outline"}
                    >
                      {selected.payment_status}
                    </Badge>
                  )}
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Заказ</p>
                  <p className="font-mono text-xs">
                    {selected.order_id ? `#${selected.order_id}` : "—"}
                  </p>
                  {selected.order_status && (
                    <Badge variant={STATUS_VARIANT[selected.order_status] ?? "outline"}>
                      {selected.order_status}
                    </Badge>
                  )}
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Причина</p>
                  <p className="text-xs">{reasonOf(selected)}</p>
                </div>
              </div>

              <div>
                <p className="mb-1 text-xs text-muted-foreground">Payload</p>
                <pre className="max-h-44 overflow-auto rounded-md border bg-muted/40 p-3 text-[11px]">
                  {JSON.stringify(selected.payload ?? {}, null, 2)}
                </pre>
              </div>

              <div className="flex flex-wrap gap-2">
                {selected.order_id != null && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => navigate(`/orders?id=${selected.order_id}`)}
                  >
                    <ExternalLink className="size-3.5" />
                    Открыть заказ
                  </Button>
                )}
                {selected.payment_id != null && canRecheck && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => recheck.mutate(selected.payment_id as number)}
                    disabled={recheck.isPending}
                  >
                    <RefreshCw
                      className={recheck.isPending ? "size-3.5 animate-spin" : "size-3.5"}
                    />
                    Проверить платёж
                  </Button>
                )}
                {selected.payment_id != null && canRefund && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => refund.mutate(selected.payment_id as number)}
                    disabled={refund.isPending}
                  >
                    <Undo2 className="size-3.5" />
                    Вернуть деньги
                  </Button>
                )}
              </div>

              <div className="space-y-2">
                <label className="text-xs text-muted-foreground" htmlFor="op-notes">
                  Заметка
                </label>
                <Textarea
                  id="op-notes"
                  value={notes}
                  onChange={(e) => setNotes(e.target.value)}
                  placeholder="Что сделано / почему"
                  rows={3}
                />
              </div>

              {canResolve && (
                <div className="space-y-2">
                  <label className="text-xs text-muted-foreground" htmlFor="op-resolution">
                    Результат
                  </label>
                  <Input
                    id="op-resolution"
                    value={resolution}
                    onChange={(e) => setResolution(e.target.value)}
                    placeholder="resolved"
                  />
                </div>
              )}
            </div>
          )}
          <DialogFooter className="gap-2">
            <Button
              variant="outline"
              onClick={() => selected && ignore.mutate(selected)}
              disabled={!canResolve || ignore.isPending || selected === null}
            >
              <XCircle className="size-3.5" />
              Игнорировать
            </Button>
            <Button
              onClick={() => selected && resolve.mutate(selected)}
              disabled={!canResolve || resolve.isPending || selected === null}
            >
              <CheckCircle2 className="size-3.5" />
              Закрыть задачу
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
