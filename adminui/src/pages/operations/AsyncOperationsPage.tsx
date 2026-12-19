import { useState } from "react"
import { Link } from "react-router-dom"
import { useQuery } from "@tanstack/react-query"
import { ArrowLeft, Copy, Download, FileText, RefreshCw } from "lucide-react"

import { api } from "@/api/api.ts"
import { toastSuccess } from "@/lib/toast"
import { useAsyncOperation, isOperationActive, OPERATION_STATUS_VARIANT, type AsyncOperationJob, type Page } from "@/hooks/use-async-operation"
import { DataTable, type DataTableColumn } from "@/components/data-table/DataTable"
import { DataPropertySheet } from "@/components/common/DataPropertySheet"
import { Badge } from "@/components/shadsnui/badge"
import { Button, buttonVariants } from "@/components/shadsnui/button"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/shadsnui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/shadsnui/select"

const KIND_LABEL: Record<string, string> = {
  "payment.create": "Создание платежа",
  "payment.recheck": "Проверка платежа",
  "payment.refund": "Возврат через провайдера",
  "payment.refund_to_balance": "Возврат на баланс",
  "service.create": "Выдача услуги",
  "service.action": "Действие над услугой",
  "service.renew": "Продление услуги",
  "service.upgrade": "Апгрейд услуги",
  "service.auto_renew": "Автопродление",
  "service.retry": "Повтор выдачи",
  "promo.redeem_service": "Услуга по промокоду",
}

function fmtDate(value?: string | null): string {
  return value ? new Date(value).toLocaleString() : "—"
}

function OperationLuaLogs({ cid }: { cid: string }) {
  const { data, isLoading, isError } = useQuery({
    queryKey: ["admin-lua-execution-logs", cid],
    queryFn: async () =>
      (
        await api.get<{ cid: string; logs: unknown[]; source?: string }>(
          `/v1/admin/lua/executions/${encodeURIComponent(cid)}/logs`
        )
      ).data,
    retry: false,
  })
  const logs = data?.logs ?? []
  const logsText = JSON.stringify(logs, null, 2)

  const copy = () => {
    void navigator.clipboard.writeText(logsText)
    toastSuccess("Логи скопированы в буфер обмена")
  }
  const download = () => {
    const blob = new Blob([logsText], { type: "application/json;charset=utf-8" })
    const url = URL.createObjectURL(blob)
    const a = document.createElement("a")
    a.href = url
    a.download = `operation-lua-${cid}-logs.json`
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  }

  return (
    <div>
      <div className="mb-1 flex items-center justify-between gap-2">
        <p className="flex items-center gap-1.5 text-xs font-medium">
          <FileText className="size-3.5" /> Логи Lua
          <span className="font-mono text-[10px] text-muted-foreground">cid: {cid}</span>
        </p>
        {!isLoading && !isError && logs.length > 0 && (
          <div className="flex items-center gap-1">
            <Button size="xs" variant="ghost" onClick={copy}>
              <Copy className="size-3 mr-1" /> Копировать
            </Button>
            <Button size="xs" variant="ghost" onClick={download}>
              <Download className="size-3 mr-1" /> Скачать
            </Button>
          </div>
        )}
      </div>
      <div className="max-h-56 overflow-y-auto rounded-lg bg-neutral-950 p-3 font-mono text-xs text-neutral-200 whitespace-pre-wrap break-all">
        {isLoading ? (
          <span className="text-neutral-500">Загрузка логов…</span>
        ) : isError ? (
          <span className="text-neutral-500">Логи недоступны (истёк TTL и нет архива)</span>
        ) : logs.length === 0 ? (
          <span className="text-neutral-500">Логов нет</span>
        ) : (
          logs.map((line, idx) => (
            <div key={idx} className="leading-relaxed">
              {typeof line === "object" ? JSON.stringify(line) : String(line)}
            </div>
          ))
        )}
      </div>
    </div>
  )
}

export function AsyncOperationsPage() {
  const [statusFilter, setStatusFilter] = useState("")
  const [kindFilter, setKindFilter] = useState("")
  const [limit, setLimit] = useState(25)
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<AsyncOperationJob | null>(null)

  const { data, isLoading, isError, isFetching, refetch } = useQuery<Page<AsyncOperationJob>>({
    queryKey: ["admin-operation-jobs", statusFilter, kindFilter, limit, offset],
    queryFn: async () =>
      (
        await api.get<Page<AsyncOperationJob>>("/v1/admin/operations/jobs", {
          params: {
            limit,
            offset,
            status: statusFilter || undefined,
            kind: kindFilter || undefined,
          },
        })
      ).data,
    placeholderData: (prev) => prev,
    refetchInterval: (q) =>
      q.state.data?.items.some((item) => isOperationActive(item.status))
        ? 2000
        : 15000,
  })

  const liveDetail = useAsyncOperation(selected?.id ?? null, [
    ["admin-operation-jobs"],
  ])
  const job = liveDetail.data ?? selected

  const columns: DataTableColumn<AsyncOperationJob>[] = [
    {
      key: "id",
      header: "ID",
      render: (item) => <span className="font-mono text-xs">#{item.id}</span>,
    },
    {
      key: "kind",
      header: "Операция",
      render: (item) => (
        <div className="space-y-0.5">
          <div className="text-sm font-medium">
            {KIND_LABEL[item.kind] ?? item.kind}
          </div>
          <div className="font-mono text-[11px] text-muted-foreground">
            {item.kind}
          </div>
        </div>
      ),
    },
    {
      header: "Статус",
      render: (item) => (
        <Badge variant={OPERATION_STATUS_VARIANT[item.status] ?? "outline"}>
          {item.status}
        </Badge>
      ),
    },
    {
      header: "Цель",
      render: (item) => (
        <span className="font-mono text-xs">
          {item.target_type}
          {item.target_id != null ? ` #${item.target_id}` : ""}
        </span>
      ),
    },
    {
      header: "Аккаунт / инициатор",
      render: (item) => (
        <span className="font-mono text-xs">
          #{item.account_id}
          {item.actor_id != null ? ` / #${item.actor_id}` : ""}
        </span>
      ),
    },
    {
      header: "Ошибка",
      render: (item) =>
        item.error_code || item.error_message ? (
          <span className="text-xs text-destructive">
            {item.error_code ?? ""}
            {item.error_message ? `: ${item.error_message}` : ""}
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">—</span>
        ),
    },
    {
      key: "created_at",
      header: "Создана",
      render: (item) => (
        <span className="whitespace-nowrap text-xs text-muted-foreground">
          {fmtDate(item.created_at)}
        </span>
      ),
    },
    {
      header: "Завершена",
      render: (item) => (
        <span className="whitespace-nowrap text-xs text-muted-foreground">
          {fmtDate(item.finished_at)}
        </span>
      ),
    },
  ]

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-xl font-semibold">Асинхронные операции</h1>
          <p className="text-xs text-muted-foreground">
            Durable-операции billing: платежи, возвраты, действия и выдача услуг.
            Активные операции обновляются автоматически.
          </p>
        </div>
        <Link to="/operations" className={buttonVariants({ variant: "outline", size: "sm" })}>
          <ArrowLeft className="size-4" /> К очереди задач
        </Link>
      </div>

      <DataTable
        columns={columns}
        data={data?.items ?? []}
        total={data?.total ?? 0}
        isLoading={isLoading}
        isError={isError}
        getRowId={(item) => item.id}
        onRowClick={(item) => setSelected(item)}
        sort={null}
        onToggleSort={() => {}}
        searchValue={kindFilter}
        onSearchChange={(value) => {
          setKindFilter(value)
          setOffset(0)
        }}
        searchPlaceholder="Фильтр по типу операции (kind)"
        emptyMessage="Операций нет"
        emptyHint="Асинхронные операции появятся здесь после создания платежа или запуска действия."
        limit={limit}
        offset={offset}
        hasMore={data?.has_more ?? false}
        onLimitChange={(n) => {
          setLimit(n)
          setOffset(0)
        }}
        onOffsetChange={setOffset}
        toolbarExtra={
          <div className="flex flex-wrap items-center gap-2">
            <Select
              value={statusFilter || "all"}
              onValueChange={(value) => {
                setStatusFilter(!value || value === "all" ? "" : value)
                setOffset(0)
              }}
            >
              <SelectTrigger className="w-40">
                <SelectValue placeholder="Статус" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">Все статусы</SelectItem>
                <SelectItem value="pending,processing">Активные</SelectItem>
                <SelectItem value="succeeded">succeeded</SelectItem>
                <SelectItem value="failed">failed</SelectItem>
                <SelectItem value="review">review</SelectItem>
                <SelectItem value="cancelled">cancelled</SelectItem>
              </SelectContent>
            </Select>
            <Button
              size="sm"
              variant="outline"
              onClick={() => void refetch()}
              disabled={isFetching}
            >
              <RefreshCw className={isFetching ? "size-4 animate-spin" : "size-4"} />
              Обновить
            </Button>
          </div>
        }
      />

      <Dialog open={selected !== null} onOpenChange={(open) => !open && setSelected(null)}>
        <DialogContent className="sm:max-w-2xl max-h-[85vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>
              Операция #{job?.id} — {job ? KIND_LABEL[job.kind] ?? job.kind : ""}
            </DialogTitle>
          </DialogHeader>
          {job && (
            <div className="space-y-4 text-sm">
              <div className="grid grid-cols-2 gap-3 rounded-lg border bg-muted/20 p-3">
                <div>
                  <p className="text-xs text-muted-foreground">Статус</p>
                  <Badge variant={OPERATION_STATUS_VARIANT[job.status] ?? "outline"}>
                    {job.status}
                  </Badge>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Тип / цель</p>
                  <p className="font-mono text-xs">
                    {job.kind} → {job.target_type}
                    {job.target_id != null ? ` #${job.target_id}` : ""}
                  </p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Аккаунт</p>
                  <p className="font-mono text-xs">#{job.account_id}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Инициатор</p>
                  <p className="font-mono text-xs">
                    {job.actor_id != null ? `#${job.actor_id}` : "—"}
                  </p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Создана</p>
                  <p className="text-xs">{fmtDate(job.created_at)}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Начата</p>
                  <p className="text-xs">{fmtDate(job.started_at)}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Завершена</p>
                  <p className="text-xs">{fmtDate(job.finished_at)}</p>
                </div>
                <div>
                  <p className="text-xs text-muted-foreground">Обновлена</p>
                  <p className="text-xs">{fmtDate(job.updated_at)}</p>
                </div>
                {job.idempotency_key && (
                  <div className="col-span-2">
                    <p className="text-xs text-muted-foreground">Idempotency-Key</p>
                    <p className="font-mono text-xs break-all">{job.idempotency_key}</p>
                  </div>
                )}
              </div>

              {(job.error_code || job.error_message) && (
                <div className="rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive">
                  <span className="font-semibold">{job.error_code ?? "error"}:</span>{" "}
                  {job.error_message ?? ""}
                </div>
              )}

              {typeof job.result?.lua_cid === "string" && job.result.lua_cid && (
                <OperationLuaLogs cid={job.result.lua_cid} />
              )}

              <DataPropertySheet
                title="request_payload"
                data={job.request_payload ?? {}}
                emptyText="Пустой запрос"
              />
              <DataPropertySheet
                title="result"
                data={job.result ?? {}}
                emptyText="Результата пока нет"
              />
            </div>
          )}
        </DialogContent>
      </Dialog>
    </div>
  )
}
