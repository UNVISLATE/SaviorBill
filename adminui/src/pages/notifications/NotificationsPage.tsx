import { useMemo, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Bell, Send, Trash2, XCircle } from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { Badge } from "@/components/shadsnui/badge"
import { Button } from "@/components/shadsnui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/shadsnui/card"
import { Input } from "@/components/shadsnui/input"
import { Label } from "@/components/shadsnui/label"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/shadsnui/select"
import { Switch } from "@/components/shadsnui/switch"
import { toastError, toastSuccess } from "@/lib/toast"

interface AudienceSpec {
  mode: "all" | "roles" | "accounts" | "filters"
  role_ids: number[]
  account_ids: number[]
  filters: {
    role_ids?: number[] | null
    email_verified?: boolean | null
    registered_after?: string | null
    registered_before?: string | null
    custom_public?: Record<string, unknown> | null
  }
}

interface NotificationItem {
  id: number
  title: string
  body: string
  link: string | null
  category: string
  toast: boolean
  audience: AudienceSpec
  scheduled_at: string | null
  recurrence: string
  repeat_until: string | null
  expires_at: string | null
  status: string
  created_at: string
  sent_at: string | null
  last_run_at: string | null
  delivered_count: number
  seen_count: number
  read_count: number
}

interface NotificationSettings {
  retention_days: number
  system_events: Record<string, boolean>
  available_events: string[]
}

interface Page<T> {
  items: T[]
  total: number
}

interface RoleItem {
  id: number
  name: string
  title?: string | null
}

interface PreviewOut {
  count: number
  sample_logins: string[]
}

const EVENT_LABELS: Record<string, string> = {
  "payment.updated": "Статус платежа (payment.updated)",
  "order.created": "Заказ создан (order.created)",
  "order.updated": "Статус заказа (order.updated)",
  "operation.updated": "Статус операции (operation.updated)",
}

const STATUS_LABELS: Record<string, string> = {
  scheduled: "Запланировано",
  sending: "Отправляется",
  sent: "Отправлено",
  cancelled: "Отменено",
  draft: "Черновик",
}

const CATEGORY_LABELS: Record<string, string> = {
  info: "Информация",
  promo: "Акция",
  system: "Система",
}

function toIsoOrNull(value: string): string | null {
  if (!value.trim()) return null
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return null
  return d.toISOString()
}

function formatDate(value: string | null | undefined): string {
  if (!value) return "—"
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return "—"
  return d.toLocaleString("ru-RU")
}

function audienceSummary(a: AudienceSpec | undefined): string {
  if (!a) return "Все"
  if (a.mode === "all") return "Все пользователи"
  if (a.mode === "accounts") return `Аккаунты: ${(a.account_ids || []).join(", ") || "—"}`
  if (a.mode === "roles") return `Роли: ${(a.role_ids || []).join(", ") || "—"}`
  return "Фильтр пользователей"
}

export function NotificationsPage() {
  const { can } = useAuth()
  const canManage = can("notifications.manage") || can("notifications")
  const qc = useQueryClient()

  const [retentionDraft, setRetentionDraft] = useState<string>("")
  const [eventsDraft, setEventsDraft] = useState<Record<string, boolean> | null>(null)

  const [title, setTitle] = useState("")
  const [body, setBody] = useState("")
  const [link, setLink] = useState("")
  const [category, setCategory] = useState<"info" | "promo" | "system">("info")
  const [toast, setToast] = useState(true)
  const [audienceMode, setAudienceMode] = useState<"all" | "roles" | "accounts" | "filters">("all")
  const [roleIds, setRoleIds] = useState<number[]>([])
  const [accountIdsText, setAccountIdsText] = useState("")
  const [filterEmailVerified, setFilterEmailVerified] = useState<"any" | "yes" | "no">("any")
  const [filterRegisteredAfter, setFilterRegisteredAfter] = useState("")
  const [filterRegisteredBefore, setFilterRegisteredBefore] = useState("")
  const [scheduleMode, setScheduleMode] = useState<"now" | "later">("now")
  const [scheduledAt, setScheduledAt] = useState("")
  const [recurrence, setRecurrence] = useState<"none" | "daily">("none")
  const [repeatUntil, setRepeatUntil] = useState("")
  const [expiresAt, setExpiresAt] = useState("")
  const [preview, setPreview] = useState<PreviewOut | null>(null)

  const { data: settings } = useQuery({
    queryKey: ["admin-notification-settings"],
    queryFn: async () => (await api.get<NotificationSettings>("/v1/admin/notifications/settings")).data,
  })
  const { data: list, isLoading } = useQuery({
    queryKey: ["admin-notifications"],
    queryFn: async () =>
      (await api.get<Page<NotificationItem>>("/v1/admin/notifications", { params: { limit: 50, offset: 0 } })).data,
  })
  const { data: roles = [] } = useQuery({
    queryKey: ["admin-roles-for-notifications"],
    queryFn: async () => {
      try {
        return (await api.get<RoleItem[]>("/v1/admin/roles")).data
      } catch {
        return []
      }
    },
    enabled: audienceMode === "roles" || canManage,
  })

  const effectiveRetention = retentionDraft !== "" ? retentionDraft : String(settings?.retention_days ?? 3)
  const effectiveEvents = eventsDraft ?? settings?.system_events ?? {}

  const saveSettings = useMutation({
    mutationFn: async () => {
      await api.put("/v1/admin/notifications/settings", {
        retention_days: Number(effectiveRetention),
        system_events: effectiveEvents,
      })
    },
    onSuccess: () => {
      toastSuccess("Настройки уведомлений сохранены")
      setEventsDraft(null)
      void qc.invalidateQueries({ queryKey: ["admin-notification-settings"] })
    },
    onError: (e: unknown) => toastError("Не удалось сохранить настройки", getErrorDetail(e)),
  })

  const audience = useMemo<AudienceSpec>(() => {
    if (audienceMode === "all") {
      return { mode: "all", role_ids: [], account_ids: [], filters: {} }
    }
    if (audienceMode === "roles") {
      return { mode: "roles", role_ids: roleIds, account_ids: [], filters: {} }
    }
    if (audienceMode === "accounts") {
      const ids = accountIdsText
        .split(/[\s,;]+/)
        .map((v) => Number(v.trim()))
        .filter((v) => Number.isInteger(v) && v > 0)
      return { mode: "accounts", role_ids: [], account_ids: ids, filters: {} }
    }
    return {
      mode: "filters",
      role_ids: [],
      account_ids: [],
      filters: {
        role_ids: roleIds.length ? roleIds : null,
        email_verified: filterEmailVerified === "any" ? null : filterEmailVerified === "yes",
        registered_after: toIsoOrNull(filterRegisteredAfter),
        registered_before: toIsoOrNull(filterRegisteredBefore),
      },
    }
  }, [
    audienceMode,
    roleIds,
    accountIdsText,
    filterEmailVerified,
    filterRegisteredAfter,
    filterRegisteredBefore,
  ])

  const previewAudience = useMutation({
    mutationFn: async () =>
      (await api.post<PreviewOut>("/v1/admin/notifications/audience/preview", { audience })).data,
    onSuccess: (res) => setPreview(res),
    onError: (e: unknown) => toastError("Не удалось рассчитать аудиторию", getErrorDetail(e)),
  })

  const createNotification = useMutation({
    mutationFn: async () => {
      await api.post("/v1/admin/notifications", {
        title,
        body,
        link: link.trim() || null,
        category,
        toast,
        audience,
        scheduled_at: scheduleMode === "later" ? toIsoOrNull(scheduledAt) : null,
        recurrence,
        repeat_until: recurrence === "daily" ? toIsoOrNull(repeatUntil) : null,
        expires_at: toIsoOrNull(expiresAt),
      })
    },
    onSuccess: () => {
      toastSuccess("Уведомление создано")
      setTitle("")
      setBody("")
      setLink("")
      setCategory("info")
      setToast(true)
      setPreview(null)
      setScheduleMode("now")
      setScheduledAt("")
      setRecurrence("none")
      setRepeatUntil("")
      setExpiresAt("")
      void qc.invalidateQueries({ queryKey: ["admin-notifications"] })
    },
    onError: (e: unknown) => toastError("Не удалось создать уведомление", getErrorDetail(e)),
  })

  const cancelNotification = useMutation({
    mutationFn: async (id: number) => api.post(`/v1/admin/notifications/${id}/cancel`),
    onSuccess: () => {
      toastSuccess("Уведомление отменено")
      void qc.invalidateQueries({ queryKey: ["admin-notifications"] })
    },
    onError: (e: unknown) => toastError("Не удалось отменить уведомление", getErrorDetail(e)),
  })

  const deleteNotification = useMutation({
    mutationFn: async (id: number) => api.delete(`/v1/admin/notifications/${id}`),
    onSuccess: () => {
      toastSuccess("Уведомление удалено")
      void qc.invalidateQueries({ queryKey: ["admin-notifications"] })
    },
    onError: (e: unknown) => toastError("Не удалось удалить уведомление", getErrorDetail(e)),
  })

  const toggleRole = (id: number) => {
    setRoleIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]))
  }

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold flex items-center gap-2">
          <Bell className="size-5 text-primary" /> Уведомления
        </h1>
        <p className="text-sm text-muted-foreground">
          Внутренние уведомления в кабинете клиента (без email): рассылки, личные и отложенные сообщения,
          а также выбор эфемерных системных событий.
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Настройки</CardTitle>
          <CardDescription>
            Срок хранения серверных уведомлений по умолчанию (если у уведомления не задан свой срок).
            Системные события показываются клиенту как локальные статусные уведомления и не хранятся в БД.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 gap-4 md:grid-cols-[220px_1fr]">
            <div className="space-y-1.5">
              <Label className="text-xs text-muted-foreground">Срок хранения, дней</Label>
              <Input
                type="number"
                min={1}
                max={3650}
                value={effectiveRetention}
                onChange={(e) => setRetentionDraft(e.target.value)}
                disabled={!canManage}
              />
            </div>
            <div className="space-y-2">
              <Label className="text-xs text-muted-foreground">Системные события (эфемерные)</Label>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {(settings?.available_events ?? Object.keys(EVENT_LABELS)).map((ev) => (
                  <div key={ev} className="flex items-center justify-between gap-3 rounded-md border px-3 py-2">
                    <span className="text-xs">{EVENT_LABELS[ev] ?? ev}</span>
                    <Switch
                      checked={effectiveEvents[ev] !== false}
                      onCheckedChange={(checked) =>
                        setEventsDraft({ ...effectiveEvents, [ev]: !!checked })
                      }
                      disabled={!canManage}
                    />
                  </div>
                ))}
              </div>
            </div>
          </div>
          {canManage && (
            <div className="flex justify-end border-t pt-3">
              <Button size="sm" onClick={() => saveSettings.mutate()} disabled={saveSettings.isPending}>
                Сохранить настройки
              </Button>
            </div>
          )}
        </CardContent>
      </Card>

      {canManage && (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">Создать уведомление</CardTitle>
            <CardDescription>
              Отправка сейчас, отложенная или ежедневная рассылка. Доставка выполняется фоновой задачей.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">Заголовок</Label>
                <Input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={255} />
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">Ссылка (необязательно)</Label>
                <Input
                  value={link}
                  onChange={(e) => setLink(e.target.value)}
                  placeholder="/profile/..."
                  maxLength={512}
                />
              </div>
            </div>
            <div className="space-y-1.5">
              <Label className="text-xs text-muted-foreground">Текст</Label>
              <textarea
                value={body}
                onChange={(e) => setBody(e.target.value)}
                maxLength={4000}
                className="min-h-24 w-full rounded-md border bg-background px-3 py-2 text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </div>
            <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">Категория</Label>
                <Select value={category} onValueChange={(v) => setCategory(v as typeof category)}>
                  <SelectTrigger>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="info">Информация</SelectItem>
                    <SelectItem value="promo">Акция</SelectItem>
                    <SelectItem value="system">Система</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              <div className="flex items-center justify-between gap-3 rounded-md border px-3 py-2 md:mt-5">
                <Label htmlFor="notification-toast" className="text-xs cursor-pointer">
                  Показывать тост
                </Label>
                <Switch id="notification-toast" checked={toast} onCheckedChange={(v) => setToast(!!v)} />
              </div>
              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">Срок хранения / истечения (необязательно)</Label>
                <Input
                  type="datetime-local"
                  value={expiresAt}
                  onChange={(e) => setExpiresAt(e.target.value)}
                />
              </div>
            </div>

            <div className="space-y-3 rounded-md border p-3">
              <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">Аудитория</Label>
                  <Select
                    value={audienceMode}
                    onValueChange={(v) => {
                      setAudienceMode(v as typeof audienceMode)
                      setPreview(null)
                    }}
                  >
                    <SelectTrigger>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="all">Все пользователи</SelectItem>
                      <SelectItem value="roles">Выбранные роли</SelectItem>
                      <SelectItem value="accounts">Конкретные аккаунты (ID)</SelectItem>
                      <SelectItem value="filters">Фильтр пользователей</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                {audienceMode === "accounts" && (
                  <div className="space-y-1.5">
                    <Label className="text-xs text-muted-foreground">ID аккаунтов через запятую</Label>
                    <Input
                      value={accountIdsText}
                      onChange={(e) => setAccountIdsText(e.target.value)}
                      placeholder="1, 2, 3"
                    />
                  </div>
                )}
                {audienceMode === "filters" && (
                  <div className="space-y-1.5">
                    <Label className="text-xs text-muted-foreground">Email подтверждён</Label>
                    <Select
                      value={filterEmailVerified}
                      onValueChange={(v) => setFilterEmailVerified(v as typeof filterEmailVerified)}
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="any">Не важно</SelectItem>
                        <SelectItem value="yes">Да</SelectItem>
                        <SelectItem value="no">Нет</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                )}
              </div>
              {(audienceMode === "roles" || audienceMode === "filters") && (
                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">
                    Роли {audienceMode === "roles" ? "(обязательно выберите)" : "(опционально)"}
                  </Label>
                  <div className="flex flex-wrap gap-2">
                    {roles.length === 0 && (
                      <span className="text-xs text-muted-foreground">Роли недоступны или не загружены.</span>
                    )}
                    {roles.map((role) => (
                      <button
                        key={role.id}
                        type="button"
                        onClick={() => toggleRole(role.id)}
                        className={`rounded-md border px-2.5 py-1 text-xs transition-colors ${
                          roleIds.includes(role.id)
                            ? "border-primary bg-primary/15 text-primary"
                            : "text-muted-foreground hover:text-foreground"
                        }`}
                      >
                        {role.title || role.name}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              {audienceMode === "filters" && (
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  <div className="space-y-1.5">
                    <Label className="text-xs text-muted-foreground">Регистрация после</Label>
                    <Input
                      type="datetime-local"
                      value={filterRegisteredAfter}
                      onChange={(e) => setFilterRegisteredAfter(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label className="text-xs text-muted-foreground">Регистрация до</Label>
                    <Input
                      type="datetime-local"
                      value={filterRegisteredBefore}
                      onChange={(e) => setFilterRegisteredBefore(e.target.value)}
                    />
                  </div>
                </div>
              )}
              <div className="flex flex-wrap items-center gap-3">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => previewAudience.mutate()}
                  disabled={previewAudience.isPending}
                >
                  Посчитать получателей
                </Button>
                {preview && (
                  <span className="text-xs text-muted-foreground">
                    Получателей: <strong className="text-foreground">{preview.count}</strong>
                    {preview.sample_logins.length > 0 && ` (${preview.sample_logins.join(", ")}${preview.count > 10 ? ", …" : ""})`}
                  </span>
                )}
              </div>
            </div>

            <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">Когда отправить</Label>
                <Select value={scheduleMode} onValueChange={(v) => setScheduleMode(v as typeof scheduleMode)}>
                  <SelectTrigger>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="now">Сейчас</SelectItem>
                    <SelectItem value="later">В указанное время</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              {scheduleMode === "later" && (
                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">Дата и время</Label>
                  <Input
                    type="datetime-local"
                    value={scheduledAt}
                    onChange={(e) => setScheduledAt(e.target.value)}
                  />
                </div>
              )}
              <div className="space-y-1.5">
                <Label className="text-xs text-muted-foreground">Повтор</Label>
                <Select value={recurrence} onValueChange={(v) => setRecurrence(v as typeof recurrence)}>
                  <SelectTrigger>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="none">Один раз</SelectItem>
                    <SelectItem value="daily">Ежедневно</SelectItem>
                  </SelectContent>
                </Select>
              </div>
              {recurrence === "daily" && (
                <div className="space-y-1.5">
                  <Label className="text-xs text-muted-foreground">Повторять до (необязательно)</Label>
                  <Input
                    type="datetime-local"
                    value={repeatUntil}
                    onChange={(e) => setRepeatUntil(e.target.value)}
                  />
                </div>
              )}
            </div>

            <div className="flex justify-end border-t pt-3">
              <Button
                size="sm"
                onClick={() => createNotification.mutate()}
                disabled={
                  createNotification.isPending ||
                  !title.trim() ||
                  !body.trim() ||
                  (audienceMode === "roles" && roleIds.length === 0) ||
                  (audienceMode === "accounts" && audience.account_ids.length === 0) ||
                  (scheduleMode === "later" && !scheduledAt)
                }
              >
                <Send className="size-3.5" /> Создать
              </Button>
            </div>
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Список уведомлений</CardTitle>
          <CardDescription>
            Доставленные записи хранятся по retention; статусные события оплат/заказов в БД не попадают.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          {isLoading && <p className="text-sm text-muted-foreground">Загрузка…</p>}
          {!isLoading && (list?.items.length ?? 0) === 0 && (
            <p className="text-sm text-muted-foreground">Уведомлений пока нет.</p>
          )}
          {(list?.items ?? []).map((item) => (
            <div
              key={item.id}
              className="flex flex-col gap-3 rounded-lg border p-3 sm:flex-row sm:items-start sm:justify-between"
            >
              <div className="min-w-0 space-y-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold">{item.title}</span>
                  <Badge variant="secondary">{CATEGORY_LABELS[item.category] ?? item.category}</Badge>
                  <Badge variant={item.status === "cancelled" ? "destructive" : "outline"}>
                    {STATUS_LABELS[item.status] ?? item.status}
                  </Badge>
                  {item.toast && <Badge variant="outline">тост</Badge>}
                  {item.recurrence === "daily" && <Badge variant="outline">ежедневно</Badge>}
                </div>
                <p className="text-xs text-muted-foreground break-words whitespace-pre-wrap">{item.body}</p>
                <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] font-mono text-muted-foreground">
                  <span>{audienceSummary(item.audience)}</span>
                  <span>создано: {formatDate(item.created_at)}</span>
                  {item.scheduled_at && <span>план: {formatDate(item.scheduled_at)}</span>}
                  {item.expires_at && <span>до: {formatDate(item.expires_at)}</span>}
                  <span>
                    доставлено: {item.delivered_count} · просмотрено: {item.seen_count} · прочитано: {item.read_count}
                  </span>
                </div>
              </div>
              {canManage && (
                <div className="flex shrink-0 items-center gap-1">
                  {(item.status === "scheduled" || item.status === "sending") && (
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => cancelNotification.mutate(item.id)}
                      disabled={cancelNotification.isPending}
                    >
                      <XCircle className="size-3.5" /> Отменить
                    </Button>
                  )}
                  <Button
                    size="icon"
                    variant="ghost"
                    className="size-7 text-destructive"
                    onClick={() => deleteNotification.mutate(item.id)}
                    disabled={deleteNotification.isPending}
                    title="Удалить"
                  >
                    <Trash2 className="size-3.5" />
                  </Button>
                </div>
              )}
            </div>
          ))}
        </CardContent>
      </Card>
    </div>
  )
}
