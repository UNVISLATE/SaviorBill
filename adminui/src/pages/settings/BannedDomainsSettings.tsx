import { useEffect, useRef, useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { FileUp, Plus, Trash2 } from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { useDataTableQuery } from "@/hooks/use-data-table"
import { AnimatedLoader } from "@/components/animbits/AnimatedLoader"
import { DataTable, type DataTableColumn } from "@/components/data-table/DataTable"
import { Button } from "@/components/shadsnui/button"
import { Input } from "@/components/shadsnui/input"
import { Label } from "@/components/shadsnui/label"
import { Switch } from "@/components/shadsnui/switch"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/shadsnui/card"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/shadsnui/dialog"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/shadsnui/alert-dialog"
import { toastError, toastSuccess } from "@/lib/toast"

interface BannedDomain {
  domain: string
  reason: string | null
  created_at: string
}

interface Page<T> {
  items: T[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

interface ImportItem {
  line: number
  value: string
  domain: string | null
  status: "new" | "existing" | "duplicate" | "invalid"
  reason: string | null
}

interface ImportPreview {
  items: ImportItem[]
  new_count: number
  existing_count: number
  duplicate_count: number
  invalid_count: number
}

type PreviewFilter = "all" | ImportItem["status"]

const PREVIEW_ITEM_LIMIT = 100

/** Заблокированные для регистрации email-домены — попытка зарегистрироваться
 * с почтой на таком домене отклоняется на бэкенде (защита от временной
 * почты/спама). Список маленький — без пагинации, простая таблица. */
export function BannedDomainsSettings() {
  const { can } = useAuth()
  const [bulkOpen, setBulkOpen] = useState(false)
  const [bulkText, setBulkText] = useState("")
  const [bulkUrl, setBulkUrl] = useState("")
  const [sourceMode, setSourceMode] = useState<"text" | "url">("text")
  const [bulkReason, setBulkReason] = useState("")
  const [preview, setPreview] = useState<ImportPreview | null>(null)
  const [previewFilter, setPreviewFilter] = useState<PreviewFilter>("all")
  const fileInputRef = useRef<HTMLInputElement>(null)
  const canEdit = can("settings.email_domains.edit")
  const qc = useQueryClient()
  const table = useDataTableQuery()
  const [selected, setSelected] = useState<Set<string | number>>(new Set())
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false)
  const [singleDeleteDomain, setSingleDeleteDomain] = useState<string | null>(null)

  const { data: modeData } = useQuery({
    queryKey: ["admin-email-domains-mode"],
    queryFn: async () => (await api.get<{ mode: "blacklist" | "whitelist" }>("/v1/admin/settings/email-domains/mode")).data,
  })
  const mode = modeData?.mode ?? "blacklist"
  const isWhitelist = mode === "whitelist"

  const modeMutation = useMutation({
    mutationFn: async (nextMode: "blacklist" | "whitelist") =>
      (await api.put<{ mode: string }>("/v1/admin/settings/email-domains/mode", { mode: nextMode })).data,
    onSuccess: (res) => {
      toastSuccess(res.mode === "whitelist" ? "Включён режим вайтлиста" : "Включён режим блэклиста")
      setSelected(new Set())
      void qc.invalidateQueries({ queryKey: ["admin-email-domains-mode"] })
      void qc.invalidateQueries({ queryKey: ["admin-banned-domains"] })
    },
    onError: (e: unknown) => toastError("Не удалось переключить режим", getErrorDetail(e)),
  })

  const bulkDelete = useMutation({
    mutationFn: async (domains: string[]) =>
      (await api.post<{ requested: number; removed: number }>("/v1/admin/settings/email-domains/bulk/delete", { domains })).data,
    onSuccess: (res) => {
      toastSuccess(`Удалено доменов: ${res.removed}`)
      setSelected(new Set())
      setBulkDeleteOpen(false)
      void qc.invalidateQueries({ queryKey: ["admin-banned-domains"] })
    },
    onError: (e: unknown) => toastError("Не удалось удалить домены", getErrorDetail(e)),
  })

  const { data, isLoading } = useQuery({
    queryKey: ["admin-banned-domains", mode, table.limit, table.offset, table.search, table.sort],
    enabled: Boolean(modeData),
    queryFn: async () => (
      await api.get<Page<BannedDomain>>("/v1/admin/settings/email-domains", {
        params: {
          limit: table.limit,
          offset: table.offset,
          q: table.search || undefined,
          sort: table.sort || undefined,
        },
      })
    ).data,
    placeholderData: (previous) => previous,
  })

  const remove = useMutation({
    mutationFn: async (domain: string) => api.delete(`/v1/admin/settings/email-domains/${encodeURIComponent(domain)}`),
    onSuccess: () => {
      toastSuccess(isWhitelist ? "Домен убран из разрешённых" : "Домен разблокирован")
      void qc.invalidateQueries({ queryKey: ["admin-banned-domains"] })
    },
    onError: (e: unknown) => toastError("Не удалось удалить домен", getErrorDetail(e)),
  })

  const bulkPreview = useMutation({
    mutationFn: async () => (
      await api.post<ImportPreview>("/v1/admin/settings/email-domains/bulk/preview", {
        raw_text: sourceMode === "text" ? bulkText : "",
        source_url: sourceMode === "url" ? bulkUrl : null,
        reason: bulkReason || null,
      })
    ).data,
    onSuccess: (result) => {
      setPreview(result)
      setPreviewFilter("all")
    },
    onError: (e: unknown) => toastError("Не удалось проверить список", getErrorDetail(e)),
  })
  const previewMutateRef = useRef(bulkPreview.mutate)
  const previewResetRef = useRef(bulkPreview.reset)

  const bulkImport = useMutation({
    mutationFn: async () => (
      await api.post<ImportPreview>("/v1/admin/settings/email-domains/bulk", {
        raw_text: sourceMode === "text" ? bulkText : "",
        source_url: sourceMode === "url" ? bulkUrl : null,
        reason: bulkReason || null,
      })
    ).data,
    onSuccess: (result) => {
      toastSuccess(`Добавлено доменов: ${result.new_count}`)
      void qc.invalidateQueries({ queryKey: ["admin-banned-domains"] })
      closeBulk()
    },
    onError: (e: unknown) => toastError("Не удалось импортировать список", getErrorDetail(e)),
  })
  const bulkBusy = bulkPreview.isPending || bulkImport.isPending

  const closeBulk = () => {
    setBulkOpen(false)
    setBulkText("")
    setBulkUrl("")
    setSourceMode("text")
    setBulkReason("")
    setPreview(null)
    setPreviewFilter("all")
    bulkPreview.reset()
    bulkImport.reset()
  }

  useEffect(() => {
    if (!bulkOpen) return
    if (sourceMode !== "text" || !bulkText.trim()) {
      previewResetRef.current()
      return
    }
    const timer = window.setTimeout(() => previewMutateRef.current(), 350)
    return () => window.clearTimeout(timer)
  }, [bulkOpen, bulkText, sourceMode])

  async function loadFile(file: File) {
    if (!file.name.toLowerCase().endsWith(".txt") && !file.name.toLowerCase().endsWith(".csv")) {
      toastError("Неподдерживаемый файл", "Выберите файл .txt или .csv")
      return
    }
    try {
      setPreview(null)
      setBulkUrl("")
      setSourceMode("text")
      setBulkText(await file.text())
    } catch (error) {
      toastError("Не удалось прочитать файл", getErrorDetail(error))
    }
  }

  const filteredPreviewItems = preview?.items.filter(
    (item) => previewFilter === "all" || item.status === previewFilter,
  ) ?? []

  return (
    <Card>
      <CardHeader className="flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <CardTitle>{isWhitelist ? "Разрешённые почтовые домены" : "Заблокированные почтовые домены"}</CardTitle>
          <CardDescription>
            {isWhitelist
              ? "Режим вайтлиста: регистрация, смена email и гостевой чекаут разрешены только для этих доменов."
              : "Режим блэклиста: регистрация с почтой на этих доменах отклоняется."}
          </CardDescription>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-3">
          <div className="flex items-center gap-2">
            <Label htmlFor="email-domain-whitelist-mode" className="text-sm cursor-pointer">
              Режим вайтлиста
            </Label>
            <Switch
              id="email-domain-whitelist-mode"
              checked={isWhitelist}
              onCheckedChange={(checked) => modeMutation.mutate(checked ? "whitelist" : "blacklist")}
              disabled={!canEdit || modeMutation.isPending || !modeData}
            />
          </div>
          {canEdit && (
            <Button size="sm" onClick={() => setBulkOpen(true)}>
              <Plus className="size-4" /> Добавить домены
            </Button>
          )}
        </div>
      </CardHeader>
      <CardContent>
        {isLoading && <p className="text-sm text-muted-foreground">Загрузка…</p>}
        <DataTable
          columns={[
            { key: "domain", header: "Домен", render: (d) => <span className="font-mono text-xs">{d.domain}</span> },
            { key: "reason", header: "Причина", render: (d) => <span className="text-muted-foreground">{d.reason ?? "—"}</span> },
            {
              key: "created_at",
              header: "Добавлен",
              render: (d) => <span className="text-xs text-muted-foreground">{new Date(d.created_at).toLocaleDateString()}</span>,
            },
            ...(canEdit
              ? [{
                  header: <span className="block text-right">Действия</span>,
                  render: (d: BannedDomain) => (
                    <div className="text-right">
                      <Button
                        variant="ghost"
                        size="icon"
                        className="size-7 text-destructive"
                        onClick={() => setSingleDeleteDomain(d.domain)}
                      >
                        <Trash2 className="size-3.5" />
                      </Button>
                    </div>
                  ),
                } satisfies DataTableColumn<BannedDomain>]
              : []),
          ] satisfies DataTableColumn<BannedDomain>[]}
          data={data?.items ?? []}
          total={data?.total ?? 0}
          isLoading={isLoading}
          getRowId={(d) => d.domain}
          selectable={canEdit}
          selected={selected}
          onSelectedChange={setSelected}
          toolbarExtra={
            selected.size > 0 && canEdit ? (
              <Button
                variant="destructive"
                size="sm"
                onClick={() => setBulkDeleteOpen(true)}
              >
                <Trash2 className="size-4" /> Удалить выбранные ({selected.size})
              </Button>
            ) : null
          }
          sort={table.sort}
          onToggleSort={table.toggleSort}
          searchValue={table.searchInput}
          onSearchChange={table.setSearchInput}
          searchPlaceholder="Поиск по домену или причине…"
          limit={table.limit}
          offset={table.offset}
          hasMore={data?.has_more ?? false}
          onLimitChange={table.changeLimit}
          onOffsetChange={table.setOffset}
          emptyMessage={isWhitelist ? "Разрешённые домены не найдены" : "Заблокированные домены не найдены"}
          emptyHint={
            table.search
              ? "Попробуйте изменить поисковый запрос."
              : isWhitelist
                ? "Здесь появятся домены, с которых разрешена регистрация."
                : "Здесь появятся домены, регистрация с которых запрещена."
          }
        />
      </CardContent>
      <Dialog open={bulkOpen} onOpenChange={(open) => {
        if (bulkBusy) return
        if (open) setBulkOpen(true)
        else closeBulk()
      }}>
        <DialogContent
          className="!fixed !flex h-[85vh] max-h-[85vh] min-h-0 w-full max-w-[calc(100%-2rem)] flex-col overflow-hidden p-6 sm:max-w-[760px]"
          showCloseButton={!bulkBusy}
          aria-busy={bulkBusy}
        >
          {bulkBusy && (
            <div className="absolute inset-0 z-10 flex items-center justify-center rounded-xl bg-background/75 backdrop-blur-[2px]">
              <AnimatedLoader />
            </div>
          )}
          <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">
            <DialogHeader>
              <DialogTitle>Добавить заблокированные домены</DialogTitle>
            </DialogHeader>
            <p className="text-sm text-muted-foreground">
            Добавьте один домен или список: по одному домену на строку либо CSV в формате{" "}
            <code>домен,причина</code>.
            </p>
            <div className="flex gap-1 rounded-md bg-muted p-1">
            <Button
              type="button"
              size="sm"
              variant={sourceMode === "text" ? "secondary" : "ghost"}
              className="flex-1"
              disabled={bulkBusy}
              onClick={() => {
                setSourceMode("text")
                setPreview(null)
                setPreviewFilter("all")
              }}
            >
              Текст / файл
            </Button>
            <Button
              type="button"
              size="sm"
              variant={sourceMode === "url" ? "secondary" : "ghost"}
              className="flex-1"
              disabled={bulkBusy}
              onClick={() => {
                setSourceMode("url")
                setPreview(null)
                setPreviewFilter("all")
              }}
            >
              Ссылка
            </Button>
            </div>
            {sourceMode === "text" ? (
            <>
              <div className="space-y-1.5">
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".txt,.csv,text/plain,text/csv"
                  className="hidden"
                  disabled={bulkBusy}
                  onChange={(event) => {
                    const file = event.target.files?.[0]
                    if (file) void loadFile(file)
                    event.target.value = ""
                  }}
                />
                <button
                  type="button"
                  disabled={bulkBusy}
                  className="flex w-full items-center justify-center gap-2 rounded-md border border-dashed px-3 py-3 text-sm text-muted-foreground transition-colors hover:border-primary hover:bg-muted/40 hover:text-foreground"
                  onClick={() => fileInputRef.current?.click()}
                  onDragOver={(event) => event.preventDefault()}
                  onDrop={(event) => {
                    event.preventDefault()
                    const file = event.dataTransfer.files[0]
                    if (file) void loadFile(file)
                  }}
                >
                  <FileUp className="size-4" />
                  Загрузить .csv / .txt или перетащить файл
                </button>
              </div>
              <textarea
                value={bulkText}
                disabled={bulkBusy}
                onChange={(event) => {
                  setPreview(null)
                  setBulkText(event.target.value)
                }}
                placeholder={"tempmail.com\nexample.org,временная почта"}
                className="min-h-40 max-h-[300px] w-full resize-y overflow-y-auto rounded-md border bg-background px-3 py-2 font-mono text-sm outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </>
            ) : (
              <div className="space-y-2">
              <Label>Ссылка на документ GitHub</Label>
                <Input
                  className="min-w-0"
                value={bulkUrl}
                disabled={bulkBusy}
                onChange={(event) => {
                  setPreview(null)
                  setBulkUrl(event.target.value)
                }}
                placeholder="https://raw.githubusercontent.com/.../domains.txt"
                type="url"
              />
              <Button
                type="button"
                variant="outline"
                className="w-full"
                disabled={!bulkUrl.trim() || bulkBusy}
                onClick={() => bulkPreview.mutate()}
              >
                Загрузить и проверить ссылку
              </Button>
              <p className="text-xs text-muted-foreground">
                Разрешён только raw.githubusercontent.com. Запрос выполняется только по этой кнопке.
              </p>
              </div>
            )}
            <div className="space-y-1">
            <Label>Общая причина (опционально)</Label>
            <Input disabled={bulkBusy} value={bulkReason} onChange={(event) => setBulkReason(event.target.value)} placeholder="временная почта" />
            </div>
            <div className="min-h-5 text-sm">
            {bulkPreview.isPending && <span className="text-muted-foreground">Проверяем список…</span>}
            {!bulkPreview.isPending && preview && (
              <span className="text-muted-foreground">
                Готово к импорту: <strong className="text-emerald-500">{preview.new_count}</strong>
                {" · "}Дубликаты: {preview.duplicate_count + preview.existing_count}
                {" · "}Ошибки: <strong className={preview.invalid_count ? "text-destructive" : "text-emerald-500"}>{preview.invalid_count}</strong>
              </span>
            )}
            </div>
            {preview && preview.invalid_count > 0 && (
              <p className="text-xs text-amber-500">
                Некорректные строки будут пропущены и не добавятся. Остальные домены можно импортировать.
              </p>
            )}
            {preview && (
            <div className="min-h-0 w-full space-y-2 rounded-md border p-3 text-sm">
              <div className="flex flex-wrap gap-3">
                {([
                  ["new", "Новые", preview.new_count, "text-emerald-500"],
                  ["existing", "Уже есть", preview.existing_count, "text-muted-foreground"],
                  ["duplicate", "Дубли", preview.duplicate_count, "text-amber-500"],
                  ["invalid", "Ошибки", preview.invalid_count, "text-destructive"],
                ] as const).map(([filter, label, count, color]) => (
                  <button
                    key={filter}
                    type="button"
                    className={`rounded px-1 transition-colors hover:bg-muted ${color} ${previewFilter === filter ? "bg-muted ring-1 ring-ring" : ""}`}
                    aria-pressed={previewFilter === filter}
                    onClick={() => setPreviewFilter(previewFilter === filter ? "all" : filter)}
                  >
                    {label}: {count}
                  </button>
                ))}
              </div>
              <div className="max-h-[250px] w-full space-y-1 overflow-y-auto border-t pt-2">
                {filteredPreviewItems
                  .slice(0, PREVIEW_ITEM_LIMIT)
                  .map((item) => (
                  <div key={`${item.line}-${item.value}`} className="flex gap-2 font-mono text-xs">
                    <span className="w-8 text-muted-foreground">{item.line}</span>
                    <span className="min-w-0 flex-1 truncate">{item.value}</span>
                    <span className={item.status === "new" ? "text-emerald-500" : item.status === "invalid" ? "text-destructive" : "text-muted-foreground"}>
                      {item.status}
                    </span>
                  </div>
                ))}
                {filteredPreviewItems.length > PREVIEW_ITEM_LIMIT && (
                  <div className="border-t pt-2 text-xs text-muted-foreground">
                    И ещё {filteredPreviewItems.length - PREVIEW_ITEM_LIMIT} элементов…
                  </div>
                )}
                {filteredPreviewItems.length === 0 && (
                  <div className="py-4 text-center text-xs text-muted-foreground">В этой категории нет элементов.</div>
                )}
              </div>
            </div>
            )}
          </div>
          <DialogFooter className="-mx-6 -mb-6 flex-shrink-0 flex-wrap pt-4">
            <Button disabled={bulkBusy} variant="outline" className="min-w-24" onClick={closeBulk}>Отмена</Button>
            <Button
              className="min-w-32"
              disabled={!preview || preview.new_count === 0 || bulkBusy}
              onClick={() => bulkImport.mutate()}
            >
              {preview?.invalid_count ? "Импортировать валидные" : "Импортировать"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <AlertDialog open={bulkDeleteOpen} onOpenChange={setBulkDeleteOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Удалить выбранные домены?</AlertDialogTitle>
            <AlertDialogDescription>
              Будет разблокировано доменов: {selected.size}. Пользователи смогут снова регистрироваться с почтой на этих доменах.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={bulkDelete.isPending}>Отмена</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={bulkDelete.isPending}
              onClick={() => bulkDelete.mutate(Array.from(selected) as string[])}
            >
              {bulkDelete.isPending ? "Удаление…" : "Удалить"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={!!singleDeleteDomain} onOpenChange={(v) => !v && setSingleDeleteDomain(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Разблокировать домен?</AlertDialogTitle>
            <AlertDialogDescription>
              Домен <code className="rounded bg-muted px-1 py-0.5">{singleDeleteDomain}</code> будет удалён из списка заблокированных.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={remove.isPending}>Отмена</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              disabled={remove.isPending}
              onClick={() => {
                if (singleDeleteDomain) {
                  remove.mutate(singleDeleteDomain)
                  setSingleDeleteDomain(null)
                }
              }}
            >
              {remove.isPending ? "Удаление…" : "Разблокировать"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Card>
  )
}
