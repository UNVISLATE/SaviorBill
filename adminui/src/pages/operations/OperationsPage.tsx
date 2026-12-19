import { useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  AlertCircle,
  Ban,
  CheckCircle2,
  ExternalLink,
  HelpCircle,
  RefreshCw,
  Undo2,
  Wallet,
  type LucideIcon,
} from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail, getErrorStatus } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { useOperationsSocketConnected } from "@/hooks/use-admin-operations-feed"
import {
  isOperationActive,
  OPERATION_STATUS_VARIANT,
  useAsyncOperation,
  type AsyncOperationJob,
} from "@/hooks/use-async-operation"
import { useProfileDialog } from "@/hooks/use-profile-dialog"
import { useDataTableQuery } from "@/hooks/use-data-table"
import { DataTable, type DataTableColumn } from "@/components/data-table/DataTable"
import { DataPropertySheet } from "@/components/common/DataPropertySheet"
import { Badge } from "@/components/shadsnui/badge"
import { Button, buttonVariants } from "@/components/shadsnui/button"
import { Checkbox } from "@/components/shadsnui/checkbox"
import { TabbedDialog } from "@/components/common/TabbedDialog"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/shadsnui/dropdown-menu"
import { Input } from "@/components/shadsnui/input"
import { Textarea } from "@/components/shadsnui/textarea"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/shadsnui/tooltip"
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
  handled_at: string | null
  handled_by: number | null
  handled_by_login: string | null
  handled_action: string | null
  account_id: number | null
  account_login: string | null
  service_id: number | null
  service_name: string | null
  order_id: number | null
  payment_id: number | null
  payment_status: string | null
  payment_amount: string | null
  payment_currency: string | null
  payment_provider: string | null
  payment_target: string | null
  payment_created_at: string | null
  payment_paid_at: string | null
  payment_base_amount: string | null
  payment_base_currency: string | null
  payment_external_id: string | null
  payment_provider_refund_available: boolean
  payment_balance_refund_available: boolean
  payment_check_available: boolean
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

interface PaymentActionVars {
  paymentId: number
}

interface ResolveActionVars {
  task: AdminTask
  resolution?: string
  notes?: string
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

const REASON_LABEL: Record<string, string> = {
  recheck_exhausted: "Автоперепроверки платежа исчерпаны",
  check_unsupported: "Провайдер не поддерживает проверку статуса",
  check_error: "Ошибка проверки статуса платежа",
  service_not_found: "Услуга не найдена",
  catalog_service_not_found: "Услуга удалена из каталога",
  renew_service_not_found: "Продление: услуга не найдена",
  renew_catalog_service_not_found: "Продление: услуга удалена из каталога",
  upgrade_service_not_found: "Апгрейд: услуга не найдена",
  upgrade_catalog_service_not_found: "Апгрейд: услуга удалена из каталога",
  user_svc_id_missing: "В платеже нет ссылки на услугу",
  currency_mismatch: "Провайдер вернул другую валюту",
  invalid_paid_amount: "Провайдер вернул некорректную сумму",
  underpayment: "Недоплата",
  key_shortage: "Не хватило цифровых ключей",
  fulfillment_error: "Ошибка выдачи после оплаты",
  refund_unconfirmed: "Провайдер не подтвердил возврат",
  promo_already_used: "Промокод уже использован",
  promo_per_user_exhausted: "Лимит промокодов пользователя исчерпан",
  promo_exhausted: "Лимит промокода исчерпан",
  delivery_retry_exhausted: "Повторы выдачи исчерпаны",
}

const PAY_TARGET_LABEL: Record<string, string> = {
  balance: "Пополнение баланса",
  service: "Покупка услуги",
  renew: "Продление услуги",
  upgrade: "Апгрейд услуги",
}

const REASON_HELP: Record<string, string> = {
  recheck_exhausted:
    "Callback от провайдера не подтвердил оплату, а автоматические сверки через API провайдера (check) не дали финального статуса. Платёж переведён в REVIEW. Сверьте оплату в кабинете провайдера и верните деньги.",
  check_unsupported:
    "В активном платёжном скрипте провайдера нет действия check. Автоматически получить статус нельзя. Сверьте оплату в кабинете провайдера и верните/зачислите средства.",
  check_error:
    "Автоматическая сверка через API провайдера падала или не отвечала. Платёж переведён в REVIEW; проверьте статус в кабинете провайдера и верните/зачислите средства.",
  service_not_found:
    "Оплата подтверждена, но заказ/услуга уже отсутствует в БД. Решение: вернуть деньги или зачислить на баланс.",
  renew_service_not_found:
    "Оплачено продление, но запись услуги уже удалена. Верните деньги или зачислите на баланс.",
  renew_catalog_service_not_found:
    "Оплачено продление, но услуга исчезла из каталога. Нужно вернуть деньги или зачислить на баланс.",
  upgrade_service_not_found:
    "Оплачен апгрейд, но запись услуги уже удалена. Верните деньги или зачислите на баланс.",
  upgrade_catalog_service_not_found:
    "Оплачен апгрейд, но услуга исчезла из каталога. Нужно вернуть деньги или зачислить на баланс.",
  user_svc_id_missing:
    "Платёж за услугу, продление или апгрейд не содержит user_svc_id. Автоматическая выдача невозможна.",
  currency_mismatch:
    "Провайдер сообщил оплату в другой валюте, чем ожидалось. Автоматическое зачисление остановлено.",
  invalid_paid_amount:
    "Провайдер вернул сумму, которую нельзя разобрать или которая <= 0. Нужна ручная сверка.",
  underpayment:
    "Фактически оплачено меньше суммы счёта. Нужно решить: доплата, возврат или зачисление.",
  key_shortage:
    "К моменту выдачи в пуле не осталось свободных ключей. Пополните пул и повторите выдачу.",
  fulfillment_error:
    "Оплата прошла, но Lua-скрипт или выдача упали. Деньги не потеряны: платёж в REVIEW.",
  refund_unconfirmed:
    "Запрос возврата отправлен, но провайдер не ответил/упал. Статус нельзя считать завершённым.",
  promo_already_used:
    "Код уже был использован этим аккаунтом; оплата прошла со скидкой, которую нельзя применить дважды.",
  promo_per_user_exhausted:
    "Пользователь исчерпал лимит разных кодов каталога. Нужно решение по оплате.",
  promo_exhausted:
    "Лимит использований кода закончился между созданием счёта и оплатой.",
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

const STATUS_LABEL: Record<string, string> = {
  open: "открыта",
  in_progress: "в работе",
  resolved: "решено",
  ignored: "игнорирована",
}

const HANDLED_ACTION_LABEL: Record<string, string> = {
  recheck: "Проверка платежа",
  refund: "Возврат через провайдера",
  refund_to_balance: "Возврат на баланс",
}

function handledActionLabel(task: AdminTask): string {
  if (!task.handled_action) return "Действие"
  return HANDLED_ACTION_LABEL[task.handled_action] ?? task.handled_action
}

function handledActor(task: AdminTask): string {
  if (task.handled_by_login) return task.handled_by_login
  return task.handled_by ? `#${task.handled_by}` : "—"
}

function isActiveTask(task: AdminTask): boolean {
  return task.status === "open" || task.status === "in_progress"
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

function reasonLabel(task: AdminTask): string {
  const reason = reasonOf(task)
  return REASON_LABEL[reason] ?? reason
}

function reasonHelp(task: AdminTask): string | undefined {
  return REASON_HELP[reasonOf(task)]
}

function ReasonInfo({
  task,
  showError = true,
}: {
  task: AdminTask
  showError?: boolean
}) {
  const inlineError =
    task.last_error && task.last_error !== reasonOf(task) ? task.last_error : null
  return (
    <div className="flex max-w-64 flex-col gap-0.5 text-xs">
      <div className="flex items-center gap-1.5">
        <span className="leading-tight">{reasonLabel(task)}</span>
        <Tooltip>
          <TooltipTrigger
            render={
              <button
                type="button"
                aria-label="Пояснение причины"
                className="shrink-0 text-muted-foreground transition-colors hover:text-foreground"
              >
                <HelpCircle className="size-3.5" />
              </button>
            }
          />
          <TooltipContent className="max-w-sm">
            <div className="space-y-1">
              <p className="font-medium">{reasonLabel(task)}</p>
              <p className="text-xs opacity-80">
                {reasonHelp(task) ??
                  "Причина не распознана; полный payload смотрите в технических данных."}
              </p>
              <p className="font-mono text-[10px] opacity-60">{reasonOf(task)}</p>
              {inlineError && (
                <p className="whitespace-pre-wrap break-all font-mono text-[10px] text-destructive">
                  {inlineError}
                </p>
              )}
            </div>
          </TooltipContent>
        </Tooltip>
      </div>
      {showError && inlineError && (
        <span
          className="line-clamp-2 font-mono text-[10px] leading-tight text-destructive"
          title={inlineError}
        >
          {inlineError}
        </span>
      )}
    </div>
  )
}

function relatedOperationError(
  task: AdminTask,
  operation?: AsyncOperationJob | null,
): string | null {
  if (!operation?.error_message) return null
  if (
    operation.target_type === "payment" &&
    task.payment_id != null &&
    operation.target_id === task.payment_id
  ) {
    return operation.error_message
  }
  if (
    operation.target_type === "user_service" &&
    task.order_id != null &&
    operation.target_id === task.order_id
  ) {
    return operation.error_message
  }
  return null
}

function HandledBadge({ task }: { task: AdminTask }) {
  if (!task.handled_at) return null
  return (
    <Tooltip>
      <TooltipTrigger
        render={
          <Badge
            variant="outline"
            className="cursor-help border-emerald-500/40 bg-emerald-500/10 text-[10px] text-emerald-400"
          >
            <CheckCircle2 className="size-3" />
            обработано
          </Badge>
        }
      />
      <TooltipContent className="max-w-xs">
        <div className="space-y-1">
          <p className="font-medium">{handledActionLabel(task)}</p>
          <p className="text-xs opacity-80">{fmtDate(task.handled_at)}</p>
          <p className="text-xs opacity-80">{handledActor(task)}</p>
        </div>
      </TooltipContent>
    </Tooltip>
  )
}

function ActionIconButton({
  label,
  icon: Icon,
  onClick,
  disabled,
  variant = "ghost",
  size = "icon-sm",
  spinning,
}: {
  label: string
  icon: LucideIcon
  onClick: () => void
  disabled?: boolean
  variant?: "ghost" | "outline" | "default" | "destructive"
  size?: "icon-xs" | "icon-sm" | "icon"
  spinning?: boolean
}) {
  return (
    <Tooltip>
      <TooltipTrigger
        render={
          <Button
            variant={variant}
            size={size}
            onClick={onClick}
            disabled={disabled}
            aria-label={label}
          >
            <Icon className={spinning ? "animate-spin" : undefined} />
          </Button>
        }
      />
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  )
}

function ActionTextButton({
  label,
  icon: Icon,
  onClick,
  disabled,
  variant = "outline",
}: {
  label: string
  icon: LucideIcon
  onClick: () => void
  disabled?: boolean
  variant?: "outline" | "default" | "destructive" | "ghost"
}) {
  return (
    <Button variant={variant} size="sm" onClick={onClick} disabled={disabled}>
      <Icon className="size-3.5" />
      {label}
    </Button>
  )
}

function RefundMenuButton({
  canProvider,
  canBalance,
  disabled,
  size = "icon-sm",
  onProvider,
  onBalance,
}: {
  canProvider: boolean
  canBalance: boolean
  disabled?: boolean
  size?: "icon-xs" | "icon-sm" | "icon"
  onProvider: () => void
  onBalance: () => void
}) {
  if (!canProvider && !canBalance) return null
  if (!canProvider || !canBalance) {
    return (
      <ActionIconButton
        label={canProvider ? "Вернуть через провайдера" : "Вернуть на баланс"}
        icon={canProvider ? Undo2 : Wallet}
        size={size}
        disabled={disabled}
        onClick={canProvider ? onProvider : onBalance}
      />
    )
  }

  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger
          render={
            <DropdownMenuTrigger
              render={
                <Button
                  variant="ghost"
                  size={size}
                  disabled={disabled}
                  aria-label="Вернуть деньги"
                >
                  <Undo2 />
                </Button>
              }
            />
          }
        />
        <TooltipContent>Вернуть деньги: провайдер или баланс</TooltipContent>
      </Tooltip>
      <DropdownMenuContent
        align="end"
        className="min-w-44"
        onClick={(e) => e.stopPropagation()}
      >
        <DropdownMenuItem className="whitespace-nowrap" onClick={onProvider}>
          <Undo2 />
          Через провайдера
        </DropdownMenuItem>
        <DropdownMenuItem className="whitespace-nowrap" onClick={onBalance}>
          <Wallet />
          На баланс
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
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
  const qc = useQueryClient()
  const table = useDataTableQuery()
  const wsConnected = useOperationsSocketConnected()
  const [selected, setSelected] = useState<AdminTask | null>(null)
  const [notes, setNotes] = useState("")
  const [resolution, setResolution] = useState("resolved")
  const [tab, setTab] = useState("general")
  const [showClosed, setShowClosed] = useState(false)
  const [activeOpId, setActiveOpId] = useState<number | null>(null)
  const activeOp = useAsyncOperation(activeOpId, [
    ["admin-operations"],
    ["admin-operations-summary"],
    ["admin-payments"],
    ["admin-operation-jobs"],
  ])
  const canResolve = can("operations.resolve")
  const canRecheck = can("purchases.recheck")
  const canRefund = can("purchases.refund")

  const { data, isLoading, isError } = useQuery<OperationsPageData>({
    queryKey: [
      "admin-operations",
      table.limit,
      table.offset,
      table.sort,
      table.search,
      showClosed,
    ],
    queryFn: async () =>
      (
        await api.get("/v1/admin/operations", {
          params: {
            limit: table.limit,
            offset: table.offset,
            sort: table.sort ?? undefined,
            q: table.search || undefined,
            status: showClosed
              ? "open,in_progress,resolved,ignored"
              : undefined,
          },
        })
      ).data,
    refetchInterval: wsConnected ? 60_000 : 15_000,
    placeholderData: (prev) => prev,
  })

  const { data: summary } = useQuery<OperationsSummary>({
    queryKey: ["admin-operations-summary"],
    queryFn: async () => (await api.get("/v1/admin/operations/summary")).data,
    refetchInterval: wsConnected ? 60_000 : 15_000,
  })

  const invalidate = () => {
    void qc.invalidateQueries({ queryKey: ["admin-operations"] })
    void qc.invalidateQueries({ queryKey: ["admin-operations-summary"] })
    void qc.invalidateQueries({ queryKey: ["admin-payments"] })
    void qc.invalidateQueries({ queryKey: ["admin-operation-jobs"] })
  }

  const refreshSelected = async (taskId: number) => {
    try {
      const { data: fresh } = await api.get<AdminTask>(`/v1/admin/operations/${taskId}`)
      setSelected(fresh)
    } catch (e: unknown) {
      // 404 — задачу закрыли параллельно; список обновится по invalidate.
      if (getErrorStatus(e) !== 404) {
        toastError("Не удалось обновить задачу", getErrorDetail(e))
      }
    }
  }

  const activeOpStatus = activeOp.data?.status
  useEffect(() => {
    if (activeOpId == null || !activeOpStatus || isOperationActive(activeOpStatus)) return
    if (selected) void refreshSelected(selected.id)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeOpId, activeOpStatus])

  const resolve = useMutation({
    mutationFn: async ({ task, resolution: res, notes: n }: ResolveActionVars) =>
      api.post(`/v1/admin/operations/${task.id}/resolve`, {
        resolution: (res ?? "resolved").trim() || "resolved",
        notes: (n ?? "").trim() || null,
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
    mutationFn: async ({ paymentId }: PaymentActionVars) =>
      (
        await api.post<AsyncOperationJob>(
          `/v1/admin/purchases/${paymentId}/recheck`,
        )
      ).data,
    onSuccess: (op) => {
      setActiveOpId(op.id)
      toastSuccess("Проверка платежа поставлена в очередь")
      invalidate()
    },
    onError: (e: unknown) => toastError("Не удалось проверить платёж", getErrorDetail(e)),
  })

  const refund = useMutation({
    mutationFn: async ({ paymentId }: PaymentActionVars) =>
      (
        await api.post<AsyncOperationJob>(
          `/v1/admin/purchases/${paymentId}/refund`,
        )
      ).data,
    onSuccess: (op) => {
      setActiveOpId(op.id)
      toastSuccess("Возврат через провайдера поставлен в очередь")
      invalidate()
    },
    onError: (e: unknown) => toastError("Не удалось оформить возврат", getErrorDetail(e)),
  })

  const refundToBalance = useMutation({
    mutationFn: async ({ paymentId }: PaymentActionVars) =>
      (
        await api.post<AsyncOperationJob>(
          `/v1/admin/purchases/${paymentId}/refund-to-balance`,
        )
      ).data,
    onSuccess: (op) => {
      setActiveOpId(op.id)
      toastSuccess("Возврат на баланс поставлен в очередь")
      invalidate()
    },
    onError: (e: unknown) =>
      toastError("Не удалось вернуть на баланс", getErrorDetail(e)),
  })

  const selectTask = (task: AdminTask) => {
    setSelected(task)
    setNotes(task.notes ?? "")
    setResolution("resolved")
    setTab("general")
  }

  const selectedErrors = useMemo(() => {
    if (!selected) return []
    const messages = [
      selected.last_error?.trim(),
      relatedOperationError(selected, activeOp.data)?.trim(),
    ].filter((value): value is string => Boolean(value))
    return [...new Set(messages)]
  }, [selected, activeOp.data])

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
              <Badge
                variant="outline"
                className={
                  task.status === "resolved"
                    ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-400"
                    : task.status === "ignored"
                      ? "text-muted-foreground"
                      : undefined
                }
              >
                {task.status === "resolved" && (
                  <CheckCircle2 className="size-3" />
                )}
                {STATUS_LABEL[task.status] ?? task.status}
              </Badge>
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
            <span className="whitespace-nowrap text-xs">
              <span className="font-medium">{task.service_name ?? "—"}</span>{" "}
              <span className="font-mono text-muted-foreground">#{task.service_id}</span>
            </span>
          ) : (
            <span className="text-xs text-muted-foreground">—</span>
          ),
      },
      {
        header: "Сумма / статус",
        render: (task) => (
          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className="font-mono tabular-nums">{money(task)}</span>
            {(task.payment_status || task.order_status) && (
              <Badge
                variant={
                  STATUS_VARIANT[task.payment_status ?? task.order_status ?? ""] ?? "outline"
                }
              >
                {task.payment_status ?? task.order_status}
              </Badge>
            )}
            {isActiveTask(task) && <HandledBadge task={task} />}
          </div>
        ),
      },
      {
        header: "Причина",
        render: (task) => <ReasonInfo task={task} />,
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
      {
        header: "",
        render: (task) => (
          <div className="flex items-center justify-end gap-1">
            {task.order_id != null && (
              <ActionIconButton
                label="Открыть заказ в новой вкладке"
                icon={ExternalLink}
                size="icon-xs"
                onClick={() =>
                  window.open(
                    `/orders?id=${task.order_id}`,
                    "_blank",
                    "noopener,noreferrer",
                  )
                }
              />
            )}
            {isActiveTask(task) &&
              task.payment_id != null &&
              task.payment_status === "pending" &&
              task.payment_check_available &&
              canRecheck && (
                <ActionIconButton
                  label="Проверить платёж"
                  icon={RefreshCw}
                  size="icon-xs"
                  spinning={recheck.isPending}
                  disabled={recheck.isPending}
                  onClick={() =>
                    recheck.mutate({
                      paymentId: task.payment_id as number,
                    })
                  }
                />
              )}
            {isActiveTask(task) &&
              task.payment_id != null &&
              canRefund &&
              (task.payment_provider_refund_available ||
                task.payment_balance_refund_available) && (
                <RefundMenuButton
                  size="icon-xs"
                  canProvider={task.payment_provider_refund_available}
                  canBalance={task.payment_balance_refund_available}
                  disabled={refund.isPending || refundToBalance.isPending}
                  onProvider={() =>
                    refund.mutate({
                      paymentId: task.payment_id as number,
                    })
                  }
                  onBalance={() =>
                    refundToBalance.mutate({
                      paymentId: task.payment_id as number,
                    })
                  }
                />
              )}
            {isActiveTask(task) && canResolve && (
              <ActionIconButton
                label="Закрыть"
                icon={CheckCircle2}
                size="icon-xs"
                onClick={() => resolve.mutate({ task })}
                disabled={resolve.isPending}
              />
            )}
          </div>
        ),
      },
    ],
    [
      openUserProfile,
      canRecheck,
      canRefund,
      canResolve,
      recheck,
      refund,
      refundToBalance,
      resolve,
    ],
  )

  return (
    <TooltipProvider delay={0}>
      <div className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="text-xl font-semibold">Очередь</h1>
            <p className="text-xs text-muted-foreground">
              Платежи, возвраты и выдача, которые требуют решения. Обновляется автоматически.
            </p>
            {activeOp.data && (
              <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                <span>Операция #{activeOp.data.id}:</span>
                <Badge variant={OPERATION_STATUS_VARIANT[activeOp.data.status] ?? "outline"}>
                  {activeOp.data.status}
                </Badge>
                {activeOp.data.error_message && (
                  <span className="text-destructive">{activeOp.data.error_message}</span>
                )}
              </div>
            )}
          </div>
          <Link
            to="/operations/jobs"
            className={buttonVariants({ variant: "outline", size: "sm" })}
          >
            Асинхронные операции
          </Link>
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
        onRowClick={selectTask}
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
        toolbarExtra={
          <label className="flex items-center gap-2 text-xs text-muted-foreground">
            <Checkbox
              checked={showClosed}
              onCheckedChange={(value) => {
                setShowClosed(value === true)
                table.setOffset(0)
              }}
            />
            Показать закрытые
          </label>
        }
      />

      <TabbedDialog
        open={selected !== null}
        onOpenChange={(v) => !v && setSelected(null)}
        title={
          selected ? (
            <span className="flex flex-wrap items-center gap-2">
              {TYPE_LABEL[selected.task_type] ?? selected.task_type}
              <Badge variant={SEVERITY_VARIANT[selected.severity] ?? "outline"}>
                {selected.severity}
              </Badge>
              {isActiveTask(selected) && <HandledBadge task={selected} />}
            </span>
          ) : (
            "Задача"
          )
        }
        description={
          selected
            ? `#${selected.id} · ${fmtDate(selected.created_at)}`
            : undefined
        }
        activeTab={tab}
        onTabChange={setTab}
        maxWidth="w-full max-w-4xl sm:max-w-4xl"
        height="h-[680px] max-h-[90vh]"
        tabs={
          selected
            ? [
                {
                  id: "general",
                  title: "Общее",
                  icon: HelpCircle,
                  content: (
                    <div className="space-y-4">
                      <div className="grid gap-3 rounded-lg border bg-muted/20 p-3 text-sm sm:grid-cols-2">
                        <div>
                          <p className="text-xs text-muted-foreground">Клиент</p>
                          {selected.account_id ? (
                            <button
                              type="button"
                              onClick={() =>
                                openUserProfile(selected.account_id as number)
                              }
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
                          <p className="flex flex-wrap items-center gap-1.5">
                            <span>{selected.service_name ?? "—"}</span>
                            {selected.service_id && (
                              <span className="font-mono text-xs text-muted-foreground">
                                #{selected.service_id}
                              </span>
                            )}
                          </p>
                        </div>
                        <div>
                          <p className="text-xs text-muted-foreground">Заказ</p>
                          <p className="flex items-center gap-1.5">
                            <span className="font-mono text-xs">
                              {selected.order_id ? `#${selected.order_id}` : "—"}
                            </span>
                            {selected.order_status && (
                              <Badge
                                variant={
                                  STATUS_VARIANT[selected.order_status] ?? "outline"
                                }
                              >
                                {selected.order_status}
                              </Badge>
                            )}
                          </p>
                        </div>
                        <div>
                          <p className="text-xs text-muted-foreground">Платёж</p>
                          <p className="flex items-center gap-1.5">
                            <span className="font-mono text-xs">
                              {selected.payment_id ? `#${selected.payment_id}` : "—"}
                            </span>
                            {selected.payment_status && (
                              <Badge
                                variant={
                                  STATUS_VARIANT[selected.payment_status] ?? "outline"
                                }
                              >
                                {selected.payment_status}
                              </Badge>
                            )}
                          </p>
                        </div>
                        <div>
                          <p className="text-xs text-muted-foreground">Сумма</p>
                          <p className="font-mono tabular-nums">{money(selected)}</p>
                        </div>
                        <div>
                          <p className="text-xs text-muted-foreground">Создана</p>
                          <p>{fmtDate(selected.created_at)}</p>
                        </div>
                        <div className="sm:col-span-2">
                          <p className="text-xs text-muted-foreground">Причина</p>
                          <div className="mt-1">
                            <ReasonInfo task={selected} showError={false} />
                          </div>
                        </div>
                        {selected.handled_at && (
                          <div className="sm:col-span-2">
                            <p className="text-xs text-muted-foreground">
                              Обработано
                            </p>
                            <p className="text-sm">
                              {handledActionLabel(selected)} ·{" "}
                              {fmtDate(selected.handled_at)} ·{" "}
                              {handledActor(selected)}
                            </p>
                          </div>
                        )}
                      </div>

                      {selectedErrors.length > 0 && (
                        <div
                          role="alert"
                          className="space-y-1.5 rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive"
                        >
                          <p className="flex items-center gap-1.5 font-medium">
                            <AlertCircle className="size-3.5" /> Ошибка
                          </p>
                          {selectedErrors.map((message) => (
                            <p
                              key={message}
                              className="whitespace-pre-wrap break-words font-mono text-[11px]"
                            >
                              {message}
                            </p>
                          ))}
                        </div>
                      )}

                      <DataPropertySheet
                        title="Технические данные (payload, только админы)"
                        data={selected.payload}
                        emptyText="Payload отсутствует"
                      />

                      <div className="space-y-2">
                        <label
                          className="text-xs text-muted-foreground"
                          htmlFor="op-notes"
                        >
                          Заметка
                        </label>
                        <Textarea
                          id="op-notes"
                          value={notes}
                          onChange={(e) => setNotes(e.target.value)}
                          placeholder="Что сделано / почему"
                          rows={3}
                          disabled={!isActiveTask(selected)}
                        />
                      </div>

                      {canResolve && isActiveTask(selected) && (
                        <div className="space-y-2">
                          <label
                            className="text-xs text-muted-foreground"
                            htmlFor="op-resolution"
                          >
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
                  ),
                },
                {
                  id: "payment",
                  title: "Платёж",
                  icon: Wallet,
                  badge: selected.payment_id ? `#${selected.payment_id}` : undefined,
                  content: (
                    <div className="space-y-4">
                      {selected.payment_id == null ? (
                        <p className="text-sm text-muted-foreground">
                          У этой задачи нет связанного платежа.
                        </p>
                      ) : (
                        <div className="grid gap-3 rounded-lg border bg-muted/20 p-3 text-sm sm:grid-cols-2">
                          <div>
                            <p className="text-xs text-muted-foreground">Платёж</p>
                            <p className="flex items-center gap-1.5">
                              <span className="font-mono">#{selected.payment_id}</span>
                              {selected.payment_status && (
                                <Badge
                                  variant={
                                    STATUS_VARIANT[selected.payment_status] ?? "outline"
                                  }
                                >
                                  {selected.payment_status}
                                </Badge>
                              )}
                            </p>
                          </div>
                          <div>
                            <p className="text-xs text-muted-foreground">Сумма</p>
                            <p className="font-mono tabular-nums">{money(selected)}</p>
                          </div>
                          <div>
                            <p className="text-xs text-muted-foreground">Провайдер</p>
                            <p className="font-mono text-xs">
                              {selected.payment_provider ?? "—"}
                            </p>
                          </div>
                          <div>
                            <p className="text-xs text-muted-foreground">Назначение</p>
                            <p>
                              {selected.payment_target
                                ? PAY_TARGET_LABEL[selected.payment_target] ??
                                  selected.payment_target
                                : "—"}
                            </p>
                          </div>
                          <div>
                            <p className="text-xs text-muted-foreground">Создан</p>
                            <p>
                              {selected.payment_created_at
                                ? fmtDate(selected.payment_created_at)
                                : "—"}
                            </p>
                          </div>
                          <div>
                            <p className="text-xs text-muted-foreground">Оплачен</p>
                            <p>
                              {selected.payment_paid_at
                                ? fmtDate(selected.payment_paid_at)
                                : "—"}
                            </p>
                          </div>
                          {selected.payment_base_amount &&
                            (selected.payment_base_amount !==
                              selected.payment_amount ||
                              selected.payment_base_currency !==
                                selected.payment_currency) && (
                              <div>
                                <p className="text-xs text-muted-foreground">
                                  Базовая сумма
                                </p>
                                <p className="font-mono tabular-nums">
                                  {selected.payment_base_amount}{" "}
                                  {selected.payment_base_currency ?? ""}
                                </p>
                              </div>
                            )}
                          {selected.payment_external_id && (
                            <div className="sm:col-span-2">
                              <p className="text-xs text-muted-foreground">
                                Внешний ID
                              </p>
                              <p className="break-all font-mono text-xs">
                                {selected.payment_external_id}
                              </p>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  ),
                },
                {
                  id: "order",
                  title: "Заказ",
                  icon: ExternalLink,
                  badge: selected.order_id ? `#${selected.order_id}` : undefined,
                  content: (
                    <div className="space-y-4">
                      {selected.order_id == null ? (
                        <p className="text-sm text-muted-foreground">
                          У этой задачи нет связанного заказа.
                        </p>
                      ) : (
                        <div className="grid gap-3 rounded-lg border bg-muted/20 p-3 text-sm sm:grid-cols-2">
                          <div>
                            <p className="text-xs text-muted-foreground">Заказ</p>
                            <p className="flex items-center gap-1.5">
                              <span className="font-mono">#{selected.order_id}</span>
                              {selected.order_status && (
                                <Badge
                                  variant={
                                    STATUS_VARIANT[selected.order_status] ?? "outline"
                                  }
                                >
                                  {selected.order_status}
                                </Badge>
                              )}
                            </p>
                          </div>
                          <div>
                            <p className="text-xs text-muted-foreground">Услуга</p>
                            <p>
                              {selected.service_name ?? "—"}{" "}
                              {selected.service_id && (
                                <span className="font-mono text-xs text-muted-foreground">
                                  #{selected.service_id}
                                </span>
                              )}
                            </p>
                          </div>
                          <div>
                            <p className="text-xs text-muted-foreground">Стоимость</p>
                            <p className="font-mono tabular-nums">
                              {selected.order_price ?? "—"}
                            </p>
                          </div>
                        </div>
                      )}
                    </div>
                  ),
                },
              ]
            : []
        }
        footer={
          selected ? (
            <div className="flex w-full items-center justify-between gap-2">
              <div className="flex items-center gap-1">
                {isActiveTask(selected) &&
                  selected.payment_id != null &&
                  selected.payment_status === "pending" &&
                  selected.payment_check_available &&
                  canRecheck && (
                    <ActionIconButton
                      label="Проверить платёж"
                      icon={RefreshCw}
                      spinning={recheck.isPending}
                      disabled={recheck.isPending}
                      onClick={() =>
                        recheck.mutate({
                          paymentId: selected.payment_id as number,
                        })
                      }
                    />
                  )}
                {isActiveTask(selected) &&
                  selected.payment_id != null &&
                  canRefund &&
                  (selected.payment_provider_refund_available ||
                    selected.payment_balance_refund_available) && (
                    <RefundMenuButton
                      canProvider={selected.payment_provider_refund_available}
                      canBalance={selected.payment_balance_refund_available}
                      disabled={refund.isPending || refundToBalance.isPending}
                      onProvider={() =>
                        refund.mutate({
                          paymentId: selected.payment_id as number,
                        })
                      }
                      onBalance={() =>
                        refundToBalance.mutate({
                          paymentId: selected.payment_id as number,
                        })
                      }
                    />
                  )}
                {selected.order_id != null && (
                  <ActionIconButton
                    label="Открыть заказ в новой вкладке"
                    icon={ExternalLink}
                    onClick={() =>
                      window.open(
                        `/orders?id=${selected.order_id}`,
                        "_blank",
                        "noopener,noreferrer",
                      )
                    }
                  />
                )}
              </div>
              {isActiveTask(selected) ? (
                <div className="flex items-center gap-2">
                  <ActionIconButton
                    label="Игнорировать"
                    icon={Ban}
                    onClick={() => ignore.mutate(selected)}
                    disabled={!canResolve || ignore.isPending}
                  />
                  <ActionTextButton
                    label="Закрыть"
                    icon={CheckCircle2}
                    variant="default"
                    onClick={() =>
                      resolve.mutate({ task: selected, resolution, notes })
                    }
                    disabled={!canResolve || resolve.isPending}
                  />
                </div>
              ) : (
                <span className="text-xs text-muted-foreground">
                  {selected.status === "resolved"
                    ? "Задача закрыта"
                    : "Задача проигнорирована"}
                </span>
              )}
            </div>
          ) : null
        }
      />
      </div>
    </TooltipProvider>
  )
}
