import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { ExternalLink, RefreshCw, Undo2, Wallet } from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { useDataTableQuery } from "@/hooks/use-data-table"
import {
  OPERATION_STATUS_VARIANT,
  useAsyncOperation,
  type AsyncOperationJob,
} from "@/hooks/use-async-operation"
import { DataTable, type DataTableColumn } from "@/components/data-table/DataTable"
import { Badge } from "@/components/shadsnui/badge"
import { Button, buttonVariants } from "@/components/shadsnui/button"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/shadsnui/dialog"
import { toastError, toastSuccess } from "@/lib/toast"
import { FxHealthBanner } from "@/components/fx/FxHealthBanner"

interface Payment {
  id: number
  account_id: number
  provider: string
  amount: string
  currency: string
  base_amount: string | null
  base_currency: string | null
  fx_rate: string | null
  status: string
  target: string
  external_id: string | null
  public_data: Record<string, unknown>
  private_data: Record<string, unknown>
  payment_url: string | null
  check_available: boolean
  operation_id?: number | null
  created_at: string
}

function isConvertedPayment(p: Payment): boolean {
  return Boolean(
    p.base_amount != null &&
      p.base_currency &&
      p.base_currency.toUpperCase() !== p.currency.toUpperCase(),
  )
}

function formatFxRate(rate: string | null): string {
  if (!rate) return "—"
  const num = Number(rate)
  if (!Number.isFinite(num) || num <= 0) return rate
  return num.toFixed(6).replace(/\.?0+$/, "")
}

interface Page<T> {
  items: T[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

const STATUS_VARIANT: Record<string, "default" | "outline" | "destructive" | "secondary"> = {
  pending: "secondary",
  paid: "default",
  review: "destructive",
  refunding: "secondary",
  failed: "destructive",
  refunded: "outline",
  cancelled: "outline",
}

function PaymentDetailDialog({
  payment: initialPayment,
  onOpenChange,
}: {
  payment: Payment
  onOpenChange: (v: boolean) => void
}) {
  const { can } = useAuth()
  const qc = useQueryClient()
  const canRecheck = can("purchases.recheck")
  const canRefund = can("purchases.refund")
  const [opId, setOpId] = useState<number | null>(null)

  const { data: livePayment } = useQuery<Payment>({
    queryKey: ["admin-payment", initialPayment.id],
    queryFn: async () =>
      (await api.get<Payment>(`/v1/admin/purchases/${initialPayment.id}`)).data,
    initialData: initialPayment,
    refetchInterval: (q) => {
      const status = q.state.data?.status
      return status === "pending" || status === "refunding" ? 2000 : false
    },
  })
  const payment = livePayment ?? initialPayment
  const op = useAsyncOperation(opId, [
    ["admin-payments"],
    ["admin-payment", initialPayment.id],
    ["admin-operation-jobs"],
  ])

  const recheck = useMutation({
    mutationFn: async () =>
      (await api.post<AsyncOperationJob>(`/v1/admin/purchases/${payment.id}/recheck`)).data,
    onSuccess: (result) => {
      setOpId(result.id)
      toastSuccess("Проверка платежа поставлена в очередь")
      void qc.invalidateQueries({ queryKey: ["admin-payments"] })
      void qc.invalidateQueries({ queryKey: ["admin-payment", initialPayment.id] })
    },
    onError: (e: unknown) => toastError("Не удалось проверить платёж", getErrorDetail(e)),
  })

  const refund = useMutation({
    mutationFn: async () =>
      (await api.post<AsyncOperationJob>(`/v1/admin/purchases/${payment.id}/refund`)).data,
    onSuccess: (result) => {
      setOpId(result.id)
      toastSuccess("Возврат через провайдера поставлен в очередь")
      void qc.invalidateQueries({ queryKey: ["admin-payments"] })
      void qc.invalidateQueries({ queryKey: ["admin-payment", initialPayment.id] })
    },
    onError: (e: unknown) => toastError("Не удалось оформить возврат", getErrorDetail(e)),
  })

  const refundToBalance = useMutation({
    mutationFn: async () =>
      (
        await api.post<AsyncOperationJob>(
          `/v1/admin/purchases/${payment.id}/refund-to-balance`,
        )
      ).data,
    onSuccess: (result) => {
      setOpId(result.id)
      toastSuccess("Возврат на баланс поставлен в очередь")
      void qc.invalidateQueries({ queryKey: ["admin-payments"] })
      void qc.invalidateQueries({ queryKey: ["admin-payment", initialPayment.id] })
    },
    onError: (e: unknown) =>
      toastError("Не удалось вернуть на баланс", getErrorDetail(e)),
  })

  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Платёж #{payment.id}</DialogTitle>
        </DialogHeader>
        <div className="space-y-3 text-sm">
          <div className="grid grid-cols-2 gap-2">
            <div>
              <p className="text-xs text-muted-foreground">Пользователь</p>
              <p className="font-mono">#{payment.account_id}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Провайдер</p>
              <p>{payment.provider}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Сумма</p>
              {isConvertedPayment(payment) ? (
                <p className="tabular-nums">
                  {payment.base_amount} {payment.base_currency}{" "}
                  <span className="text-muted-foreground text-xs">
                    ({payment.amount} {payment.currency})
                  </span>
                </p>
              ) : (
                <p className="tabular-nums">{payment.amount} {payment.currency}</p>
              )}
            </div>
            <div>
              <p className="text-xs text-muted-foreground">Статус</p>
              <Badge variant={STATUS_VARIANT[payment.status] ?? "outline"}>{payment.status}</Badge>
            </div>
            {isConvertedPayment(payment) && (
              <div>
                <p className="text-xs text-muted-foreground">Курс конвертации</p>
                <p className="font-mono text-xs tabular-nums">
                  {payment.fx_rate
                    ? `1 ${payment.currency} = ${formatFxRate(payment.fx_rate)} ${payment.base_currency}`
                    : "—"}
                </p>
              </div>
            )}
            <div>
              <p className="text-xs text-muted-foreground">Назначение</p>
              <p>{payment.target === "balance" ? "пополнение баланса" : "оплата услуги"}</p>
            </div>
            <div>
              <p className="text-xs text-muted-foreground">ID у провайдера</p>
              <p className="truncate font-mono text-xs">{payment.external_id ?? "—"}</p>
            </div>
            {payment.operation_id != null && (
              <div>
                <p className="text-xs text-muted-foreground">Операция</p>
                <p className="font-mono text-xs">#{payment.operation_id}</p>
              </div>
            )}
            {payment.payment_url && (
              <div className="col-span-2">
                <p className="text-xs text-muted-foreground">Ссылка на оплату</p>
                <a
                  href={payment.payment_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="truncate text-xs text-primary hover:underline block max-w-full font-mono"
                >
                  {payment.payment_url}
                </a>
              </div>
            )}
          </div>
          <div>
            <p className="mb-1 text-xs text-muted-foreground">Ответ провайдера (private_data)</p>
            <pre className="max-h-32 overflow-auto rounded-md bg-muted p-2 text-xs">
              {JSON.stringify(payment.private_data, null, 2)}
            </pre>
          </div>
          {opId != null && (
            <div className="flex flex-wrap items-center gap-2 rounded-md border bg-muted/30 px-3 py-2 text-xs">
              <span className="text-muted-foreground">Операция #{opId}:</span>
              <Badge variant={OPERATION_STATUS_VARIANT[op.data?.status ?? "pending"] ?? "outline"}>
                {op.data?.status ?? "pending"}
              </Badge>
              {op.data?.error_message && (
                <span className="text-destructive">{op.data.error_message}</span>
              )}
            </div>
          )}
        </div>
        <DialogFooter>
          {payment.status === "pending" && payment.payment_url && (
            <a
              href={payment.payment_url}
              target="_blank"
              rel="noopener noreferrer"
              className={buttonVariants({ variant: "default" })}
            >
              <ExternalLink className="mr-1.5 size-4" /> Перейти к оплате
            </a>
          )}
          {canRecheck && payment.status === "pending" && payment.check_available && (
            <Button variant="outline" disabled={recheck.isPending} onClick={() => recheck.mutate()}>
              <RefreshCw className="size-4" /> Проверить статус
            </Button>
          )}
          {canRefund && payment.status === "paid" && (
            <Button variant="destructive" disabled={refund.isPending} onClick={() => refund.mutate()}>
              <Undo2 className="size-4" /> Возврат
            </Button>
          )}
          {canRefund &&
            payment.target === "service" &&
            (payment.status === "paid" || payment.status === "review") && (
              <Button
                variant="outline"
                disabled={refundToBalance.isPending}
                onClick={() => refundToBalance.mutate()}
              >
                <Wallet className="size-4" /> На баланс
              </Button>
            )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/** Провайдеры настраиваются реже, чем просматриваются платежи — вынесены
 * в «Настройки → Платёжные провайдеры» (см. PaymentProvidersSettings.tsx). */
export function PurchasesPage() {
  const table = useDataTableQuery()
  const [detail, setDetail] = useState<Payment | null>(null)

  const { data, isLoading, isError } = useQuery({
    queryKey: ["admin-payments", table.limit, table.offset, table.sort, table.search],
    queryFn: async () =>
      (
        await api.get<Page<Payment>>("/v1/admin/purchases", {
          params: {
            limit: table.limit,
            offset: table.offset,
            sort: table.sort ?? undefined,
            q: table.search || undefined,
          },
        })
      ).data,
    placeholderData: (prev) => prev,
  })

  const columns: DataTableColumn<Payment>[] = [
    { key: "id", header: "ID", render: (p) => <span className="font-mono text-xs">{p.id}</span> },
    { header: "Пользователь", render: (p) => <span className="font-mono text-xs">#{p.account_id}</span> },
    { key: "provider", header: "Провайдер", render: (p) => p.provider },
    {
      key: "amount",
      header: "Сумма",
      render: (p) =>
        isConvertedPayment(p) ? (
          <span className="tabular-nums">
            {p.base_amount} {p.base_currency}{" "}
            <span className="text-xs text-muted-foreground">({p.amount} {p.currency})</span>
          </span>
        ) : (
          <span className="tabular-nums">{p.amount} {p.currency}</span>
        ),
    },
    {
      header: "Статус",
      render: (p) => (
        <div className="flex items-center gap-2">
          <Badge variant={STATUS_VARIANT[p.status] ?? "outline"}>{p.status}</Badge>
          {p.status === "pending" && p.payment_url && (
            <a
              href={p.payment_url}
              target="_blank"
              rel="noopener noreferrer"
              onClick={(e) => e.stopPropagation()}
              className={buttonVariants({ variant: "ghost", size: "xs", className: "text-primary hover:text-primary" })}
            >
              <ExternalLink className="mr-1 size-3" /> Оплатить
            </a>
          )}
        </div>
      ),
    },
    {
      key: "created_at",
      header: "Создан",
      render: (p) => (p.created_at ? new Date(p.created_at).toLocaleString() : "—"),
    },
  ]

  return (
    <div className="space-y-4">
      <h1 className="text-xl font-semibold">Платежи</h1>
      <FxHealthBanner />
      <DataTable
        columns={columns}
        data={data?.items ?? []}
        total={data?.total ?? 0}
        isLoading={isLoading}
        isError={isError}
        getRowId={(p) => p.id}
        onRowClick={(p) => setDetail(p)}
        sort={table.sort}
        onToggleSort={table.toggleSort}
        searchValue={table.searchInput}
        onSearchChange={table.setSearchInput}
        searchPlaceholder="Поиск по провайдеру/внешнему ID…"
        emptyMessage="Платежей не найдено"
        emptyHint={table.search ? "Попробуйте изменить запрос." : "Здесь появятся платежи пользователей."}
        limit={table.limit}
        offset={table.offset}
        hasMore={data?.has_more ?? false}
        onLimitChange={table.changeLimit}
        onOffsetChange={table.setOffset}
      />
      {detail && <PaymentDetailDialog payment={detail} onOpenChange={(v) => !v && setDetail(null)} />}
    </div>
  )
}
