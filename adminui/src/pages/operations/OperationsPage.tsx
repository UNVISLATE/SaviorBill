import { useMemo, useState } from "react"
import { useNavigate } from "react-router-dom"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { AlertTriangle, CheckCircle2, ExternalLink, Inbox, RefreshCw, Undo2, XCircle } from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { Badge } from "@/components/shadsnui/badge"
import { Button } from "@/components/shadsnui/button"
import { Card, CardContent } from "@/components/shadsnui/card"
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

function fmtDate(value: string): string {
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString("ru-RU")
}

function taskReason(task: AdminTask): string {
  const reason = task.payload?.reason
  if (typeof reason === "string" && reason) return reason
  if (task.last_error) return task.last_error
  return "—"
}

export function OperationsPage() {
  const { can } = useAuth()
  const navigate = useNavigate()
  const qc = useQueryClient()
  const [selected, setSelected] = useState<AdminTask | null>(null)
  const [notes, setNotes] = useState("")
  const [resolution, setResolution] = useState("resolved")
  const canResolve = can("operations.resolve")

  const { data: tasks = [], isLoading, refetch, isFetching } = useQuery<AdminTask[]>({
    queryKey: ["admin-operations"],
    queryFn: async () => (await api.get("/v1/admin/operations")).data,
    refetchInterval: 30_000,
  })

  const stats = useMemo(() => {
    const open = tasks.filter((t) => t.status === "open").length
    const inProgress = tasks.filter((t) => t.status === "in_progress").length
    const critical = tasks.filter(
      (t) => t.severity === "critical" || t.severity === "error",
    ).length
    return { open, inProgress, critical }
  }, [tasks])

  const invalidate = () => {
    void qc.invalidateQueries({ queryKey: ["admin-operations"] })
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
    onSuccess: () => {
      toastSuccess("Платёж перепроверен")
      invalidate()
    },
    onError: (e: unknown) => toastError("Не удалось проверить платёж", getErrorDetail(e)),
  })

  const refund = useMutation({
    mutationFn: async (paymentId: number) =>
      api.post(`/v1/admin/purchases/${paymentId}/refund`),
    onSuccess: () => {
      toastSuccess("Возврат инициирован")
      invalidate()
    },
    onError: (e: unknown) => toastError("Не удалось оформить возврат", getErrorDetail(e)),
  })

  const openTask = (task: AdminTask) => {
    setSelected(task)
    setNotes(task.notes ?? "")
    setResolution("resolved")
  }

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold">Операции</h1>
          <p className="text-xs text-muted-foreground">
            Платежи, возвраты и выдача, которые требуют решения администратора.
          </p>
        </div>
        <Button
          variant="outline"
          size="sm"
          onClick={() => void refetch()}
          disabled={isFetching}
        >
          <RefreshCw className={isFetching ? "size-3.5 animate-spin" : "size-3.5"} />
          Обновить
        </Button>
      </div>

      <div className="grid gap-3 sm:grid-cols-3">
        <Card>
          <CardContent className="flex items-center justify-between py-3">
            <div>
              <p className="text-xs text-muted-foreground">Открыто</p>
              <p className="text-xl font-semibold tabular-nums">{stats.open}</p>
            </div>
            <Inbox className="size-5 text-muted-foreground" />
          </CardContent>
        </Card>
        <Card>
          <CardContent className="flex items-center justify-between py-3">
            <div>
              <p className="text-xs text-muted-foreground">В работе</p>
              <p className="text-xl font-semibold tabular-nums">{stats.inProgress}</p>
            </div>
            <CheckCircle2 className="size-5 text-muted-foreground" />
          </CardContent>
        </Card>
        <Card>
          <CardContent className="flex items-center justify-between py-3">
            <div>
              <p className="text-xs text-muted-foreground">Критичные</p>
              <p className="text-xl font-semibold tabular-nums">{stats.critical}</p>
            </div>
            <AlertTriangle className="size-5 text-destructive" />
          </CardContent>
        </Card>
      </div>

      {isLoading ? (
        <Card>
          <CardContent className="py-10 text-center text-xs text-muted-foreground">
            Загрузка очереди…
          </CardContent>
        </Card>
      ) : tasks.length === 0 ? (
        <Card>
          <CardContent className="flex flex-col items-center gap-2 py-12 text-center">
            <CheckCircle2 className="size-8 text-emerald-500" />
            <p className="text-sm font-medium">Очередь пуста</p>
            <p className="text-xs text-muted-foreground">
              Все платежи и выдачи обработаны автоматически.
            </p>
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-2">
          {tasks.map((task) => (
            <Card key={task.id} className="transition-colors hover:border-primary/40">
              <CardContent className="flex flex-wrap items-center gap-3 py-3">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium">
                      {TYPE_LABEL[task.task_type] ?? task.task_type}
                    </span>
                    <Badge variant={SEVERITY_VARIANT[task.severity] ?? "outline"}>
                      {task.severity}
                    </Badge>
                    <Badge variant="outline">{task.status}</Badge>
                  </div>
                  <p className="mt-1 truncate text-xs text-muted-foreground">
                    {task.ref_type ? `${task.ref_type} #${task.ref_id ?? "—"}` : "—"} ·{" "}
                    {taskReason(task)} · {fmtDate(task.created_at)}
                  </p>
                </div>
                <Button variant="outline" size="sm" onClick={() => openTask(task)}>
                  Открыть
                </Button>
              </CardContent>
            </Card>
          ))}
        </div>
      )}

      <Dialog open={selected !== null} onOpenChange={(v) => !v && setSelected(null)}>
        <DialogContent className="sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>
              {selected ? TYPE_LABEL[selected.task_type] ?? selected.task_type : "Задача"}
            </DialogTitle>
          </DialogHeader>
          {selected && (
            <div className="space-y-4">
              <div className="grid grid-cols-2 gap-3 text-sm">
                <div>
                  <p className="text-xs text-muted-foreground">Ссылка</p>
                  <p className="font-mono">
                    {selected.ref_type ?? "—"} #{selected.ref_id ?? "—"}
                  </p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Создана</p>
                  <p>{fmtDate(selected.created_at)}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Право</p>
                  <p className="font-mono text-xs">{selected.required_perm ?? "—"}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Причина</p>
                  <p className="text-xs">{taskReason(selected)}</p>
                </div>
              </div>

              <div>
                <p className="mb-1 text-xs text-muted-foreground">Payload</p>
                <pre className="max-h-48 overflow-auto rounded-md border bg-muted/40 p-3 text-[11px]">
                  {JSON.stringify(selected.payload ?? {}, null, 2)}
                </pre>
              </div>

              {selected.ref_type === "user_service" && selected.ref_id != null && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => navigate(`/orders?id=${selected.ref_id}`)}
                >
                  <ExternalLink className="size-3.5" />
                  Открыть заказ
                </Button>
              )}

              {selected.ref_type === "payment" && selected.ref_id != null && (
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => recheck.mutate(selected.ref_id as number)}
                    disabled={recheck.isPending}
                  >
                    <RefreshCw className={recheck.isPending ? "size-3.5 animate-spin" : "size-3.5"} />
                    Проверить платёж
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => refund.mutate(selected.ref_id as number)}
                    disabled={refund.isPending}
                  >
                    <Undo2 className="size-3.5" />
                    Вернуть деньги
                  </Button>
                </div>
              )}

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
