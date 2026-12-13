import { useEffect, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Coins, Save } from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { Button } from "@/components/shadsnui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/shadsnui/card"
import { Input } from "@/components/shadsnui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from "@/components/shadsnui/select"
import { toastError, toastSuccess } from "@/lib/toast"

interface BillingPolicy {
  missing_service_policy: "balance" | "review" | "refund"
  refund_fallback: "balance" | "review"
  delivery_failure_policy: "balance" | "review" | "refund"
  delivery_max_attempts: number
  delivery_retry_backoff_sec: number
  key_reservation_mode: "none" | "ttl"
  key_reservation_ttl_sec: number
  key_shortage_policy: "balance" | "review" | "refund"
  pay_recheck_after_sec: number
  pay_recheck_interval_sec: number
  pay_recheck_max_attempts: number
}

const POLICY_LABEL: Record<string, string> = {
  balance: "Зачислить на баланс",
  review: "Отправить в очередь",
  refund: "Вернуть через провайдера",
}

function PolicySelect({
  value,
  onChange,
  disabled,
  allowRefund = true,
}: {
  value: string
  onChange: (value: string) => void
  disabled: boolean
  allowRefund?: boolean
}) {
  return (
    <Select value={value} onValueChange={(v) => onChange(String(v))} disabled={disabled}>
      <SelectTrigger>
        <span>{POLICY_LABEL[value] ?? value}</span>
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="balance">{POLICY_LABEL.balance}</SelectItem>
        <SelectItem value="review">{POLICY_LABEL.review}</SelectItem>
        {allowRefund && <SelectItem value="refund">{POLICY_LABEL.refund}</SelectItem>}
      </SelectContent>
    </Select>
  )
}

export function BillingSettings() {
  const { can } = useAuth()
  const qc = useQueryClient()
  const canEdit = can("settings.billing.edit")
  const [draft, setDraft] = useState<BillingPolicy | null>(null)

  const { data } = useQuery<BillingPolicy>({
    queryKey: ["admin-billing-policy"],
    queryFn: async () => (await api.get("/v1/admin/settings/billing")).data,
  })

  useEffect(() => {
    if (data) setDraft(data)
  }, [data])

  const save = useMutation({
    mutationFn: async (body: BillingPolicy) =>
      api.put("/v1/admin/settings/billing", body),
    onSuccess: () => {
      toastSuccess("Политики биллинга сохранены")
      void qc.invalidateQueries({ queryKey: ["admin-billing-policy"] })
    },
    onError: (e: unknown) => toastError("Не удалось сохранить политики", getErrorDetail(e)),
  })

  const set = <K extends keyof BillingPolicy>(key: K, value: BillingPolicy[K]) => {
    setDraft((prev) => (prev ? { ...prev, [key]: value } : prev))
  }

  if (!draft) {
    return <div className="text-xs text-muted-foreground">Загрузка политик…</div>
  }

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="flex items-center gap-2 text-base font-semibold">
            <Coins className="size-4" /> Политики биллинга
          </h2>
          <p className="text-xs text-muted-foreground">
            Что делать при сбоях оплаты, выдачи и нехватке ключей.
          </p>
        </div>
        <Button
          onClick={() => save.mutate(draft)}
          disabled={!canEdit || save.isPending}
        >
          <Save className="size-3.5" /> Сохранить
        </Button>
      </div>

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">Оплата без услуги</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Основная политика</p>
            <PolicySelect
              value={draft.missing_service_policy}
              onChange={(v) => set("missing_service_policy", v as BillingPolicy["missing_service_policy"])}
              disabled={!canEdit}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Если refund недоступен</p>
            <PolicySelect
              value={draft.refund_fallback}
              onChange={(v) => set("refund_fallback", v as BillingPolicy["refund_fallback"])}
              disabled={!canEdit || draft.missing_service_policy !== "refund"}
              allowRefund={false}
            />
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">Повтор выдачи</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-3 sm:grid-cols-3">
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">После исчерпания попыток</p>
            <PolicySelect
              value={draft.delivery_failure_policy}
              onChange={(v) => set("delivery_failure_policy", v as BillingPolicy["delivery_failure_policy"])}
              disabled={!canEdit}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Максимум попыток</p>
            <Input
              type="number"
              min={1}
              max={20}
              value={draft.delivery_max_attempts}
              onChange={(e) => set("delivery_max_attempts", Number(e.target.value))}
              disabled={!canEdit}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Пауза, сек</p>
            <Input
              type="number"
              min={0}
              max={86400}
              value={draft.delivery_retry_backoff_sec}
              onChange={(e) => set("delivery_retry_backoff_sec", Number(e.target.value))}
              disabled={!canEdit}
            />
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">Цифровые ключи</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-3 sm:grid-cols-3">
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Резерв под pending</p>
            <Select
              value={draft.key_reservation_mode}
              onValueChange={(v) => set("key_reservation_mode", String(v) as BillingPolicy["key_reservation_mode"])}
              disabled={!canEdit}
            >
              <SelectTrigger>
                <span>
                  {draft.key_reservation_mode === "ttl"
                    ? "Резерв с TTL"
                    : "Без резерва"}
                </span>
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="none">Без резерва</SelectItem>
                <SelectItem value="ttl">Резерв с TTL</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">TTL резерва, сек</p>
            <Input
              type="number"
              min={60}
              max={604800}
              value={draft.key_reservation_ttl_sec}
              onChange={(e) => set("key_reservation_ttl_sec", Number(e.target.value))}
              disabled={!canEdit || draft.key_reservation_mode !== "ttl"}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Если ключей нет</p>
            <PolicySelect
              value={draft.key_shortage_policy}
              onChange={(v) => set("key_shortage_policy", v as BillingPolicy["key_shortage_policy"])}
              disabled={!canEdit}
            />
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-sm">Перепроверки платежей</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-3 sm:grid-cols-3">
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Пауза до первой сверки, сек</p>
            <Input
              type="number"
              min={1}
              max={86400}
              value={draft.pay_recheck_after_sec}
              onChange={(e) => set("pay_recheck_after_sec", Number(e.target.value))}
              disabled={!canEdit}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Пауза между сверками, сек</p>
            <Input
              type="number"
              min={1}
              max={86400}
              value={draft.pay_recheck_interval_sec}
              onChange={(e) => set("pay_recheck_interval_sec", Number(e.target.value))}
              disabled={!canEdit}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">Максимум сверок</p>
            <Input
              type="number"
              min={1}
              max={50}
              value={draft.pay_recheck_max_attempts}
              onChange={(e) => set("pay_recheck_max_attempts", Number(e.target.value))}
              disabled={!canEdit}
            />
          </div>
        </CardContent>
      </Card>
    </div>
  )
}
