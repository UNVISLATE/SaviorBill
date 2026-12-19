import { useState } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { useNavigate, useParams } from "react-router-dom"
import { AlertTriangle, ArrowLeft, Code2, Download, MoreVertical, Plus, Sparkles, Trash2 } from "lucide-react"

import { api } from "@/api/api.ts"
import { getErrorDetail } from "@/lib/api-error.ts"
import { useAuth } from "@/hooks/use-auth"
import { useIsMobile } from "@/hooks/use-mobile"
import { useBreadcrumbExtra } from "@/hooks/use-breadcrumb"
import { toastError, toastSuccess } from "@/lib/toast"
import { cn } from "@/lib/utils"
import { hasScriptManifest } from "@/lib/script-manifest"
import { LuaEditor } from "@/components/lua/LuaEditor"
import { CreateLuaScriptDialog } from "@/components/lua/CreateLuaScriptDialog"
import { Badge } from "@/components/shadsnui/badge"
import { Button } from "@/components/shadsnui/button"
import { Skeleton } from "@/components/shadsnui/skeleton"
import { Input } from "@/components/shadsnui/input"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/shadsnui/dropdown-menu"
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
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/shadsnui/dialog"

interface LuaScript {
  id: number
  slug: string
  name: string | null
  kind: string
  filename: string
  sha256: string | null
  artifact_status: "ready" | "missing" | "corrupt" | "unknown"
  actions: string[]
  settings: Record<string, unknown>
  is_active: boolean
  current_version: number
  lock_version: number
}

interface LuaScriptDetail extends LuaScript {
  code: string
  version: number
}

interface LuaDiagnostic {
  id: number
  created_at: string
  script_id: number | null
  script_version: number | null
  script_sha256: string | null
  cid: string | null
  reason: string
  size_bytes: number
  peak_memory_kb: number | null
  meta: Record<string, unknown> | null
}

/**
 * Список скриптов слева, редактор с версиями справа — на десктопе оба видны
 * всегда. Открытый скрипт имеет собственный URL (`/lua/{id}`) — можно дать
 * ссылку, обновить страницу, вернуться кнопкой "Назад" браузера.
 *
 * На мобильном список и редактор — это ДВА разных экрана: список исчезает,
 * как только открыт скрипт (иначе на маленьком экране не помещается ни то,
 * ни другое), и появляется кнопка "Назад к списку".
 */
export function LuaScriptsPage() {
  const { can } = useAuth()
  const navigate = useNavigate()
  const qc = useQueryClient()
  const isMobile = useIsMobile()
  const { scriptId: scriptIdParam } = useParams<{ scriptId?: string }>()
  const selectedId = scriptIdParam ? Number(scriptIdParam) : null
  const [search, setSearch] = useState("")
  const [creating, setCreating] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<LuaScript | null>(null)
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false)

  const canRead = can("lua.read")
  const canEdit = can("lua.edit")
  const canTest = can("lua.test")
  const canCreate = can("lua.create")
  const canDelete = can("lua.delete")

  const { data: scripts, isLoading: scriptsLoading } = useQuery({
    queryKey: ["admin-lua-scripts"],
    queryFn: async () => (await api.get<LuaScript[]>("/v1/admin/lua")).data,
    enabled: canRead,
  })

  const {
    data: detail,
    isLoading: detailLoading,
    error: detailError,
  } = useQuery({
    queryKey: ["admin-lua-script", selectedId],
    queryFn: async () =>
      (await api.get<LuaScriptDetail>(`/v1/admin/lua/${selectedId}`)).data,
    enabled: canRead && selectedId !== null,
  })

  const { data: diagnostics = [], isLoading: diagnosticsLoading } = useQuery({
    queryKey: ["admin-lua-diagnostics", selectedId],
    queryFn: async () =>
      (
        await api.get<LuaDiagnostic[]>("/v1/admin/lua/diagnostics", {
          params: { script_id: selectedId, limit: 50 },
        })
      ).data,
    enabled: canRead && selectedId !== null && diagnosticsOpen,
  })

  const downloadDiagnostic = async (diag: LuaDiagnostic) => {
    try {
      const res = await api.get<Blob>(`/v1/admin/lua/diagnostics/${diag.id}/download`, {
        responseType: "blob",
      })
      const url = URL.createObjectURL(res.data)
      const a = document.createElement("a")
      a.href = url
      a.download = `lua-diagnostic-${diag.id}.json`
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
    } catch (e) {
      toastError("Не удалось скачать диагностику", getErrorDetail(e))
    }
  }

  // Хлебная крошка получает имя открытого скрипта — /lua сам по себе значит
  // "Скрипты", а конкретный id иначе никак не подписан в цепочке маршрута.
  useBreadcrumbExtra(
    detail ? detail.name ?? detail.slug : selectedId !== null ? `#${selectedId}` : null,
  )

  const remove = useMutation({
    mutationFn: async (id: number) => (await api.delete(`/v1/admin/lua/${id}`)).data,
    onSuccess: (_, deletedId) => {
      toastSuccess("Скрипт удалён")
      void qc.invalidateQueries({ queryKey: ["admin-lua-scripts"] })
      if (selectedId === deletedId) {
        navigate("/lua")
      }
    },
    onError: (e) => toastError("Не удалось удалить скрипт", getErrorDetail(e)),
  })

  const filtered = (scripts ?? []).filter(
    (s) =>
      s.slug.toLowerCase().includes(search.toLowerCase()) ||
      (s.name ?? "").toLowerCase().includes(search.toLowerCase()),
  )

  const showList = !isMobile || selectedId === null
  const showEditor = !isMobile || selectedId !== null

  const listPane = (
    <div className="flex w-full min-w-0 flex-col gap-2 md:w-64 lg:w-72 md:shrink-0">
      <div className="flex items-center gap-2">
        <Input
          placeholder="Поиск скриптов..."
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          className="h-8 text-xs"
        />
        {canCreate && (
          <Button
            size="sm"
            onClick={() => setCreating(true)}
            aria-label="Создать новый скрипт"
          >
            <Plus className="size-4" />
          </Button>
        )}
      </div>

      <div className="flex-1 space-y-1 overflow-auto rounded-md border p-1">
        {scriptsLoading && (
          <div className="space-y-2 p-2">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        )}
        {!scriptsLoading && filtered.length === 0 && (
          <p className="p-4 text-center text-xs text-muted-foreground">
            {search ? "Ничего не найдено" : "Скриптов пока нет"}
          </p>
        )}
        {filtered.map((s) => (
          <div
            key={s.id}
            onClick={() => navigate(`/lua/${s.id}`)}
            className={cn(
              "group flex cursor-pointer items-start justify-between rounded p-2 text-xs hover:bg-accent",
              selectedId === s.id && "bg-accent font-medium",
            )}
          >
            <div className="min-w-0 flex-1">
              <div className="flex items-center justify-between gap-1">
                <span className="truncate font-medium">{s.name ?? s.slug}</span>
                <div className="flex items-center gap-1 shrink-0">
                  {!s.is_active && (
                    <Badge variant="outline" className="text-[10px] px-1 py-0">
                      выкл
                    </Badge>
                  )}
                  {s.artifact_status === "missing" && (
                    <Badge variant="destructive" className="text-[10px] px-1 py-0">
                      нет файла
                    </Badge>
                  )}
                  {s.artifact_status === "corrupt" && (
                    <Badge variant="destructive" className="text-[10px] px-1 py-0">
                      битый файл
                    </Badge>
                  )}
                </div>
              </div>
              <p className="font-mono text-[10px] text-muted-foreground truncate">{s.slug}</p>
              <div className="mt-1 flex items-center gap-1 overflow-hidden">
                <Badge variant="secondary" className="text-[9px] px-1 py-0 shrink-0">
                  {s.kind}
                </Badge>
                {s.actions.slice(0, 2).map((a) => (
                  <Badge key={a} variant="outline" className="text-[9px] px-1 py-0 shrink-0">
                    {a}
                  </Badge>
                ))}
                {s.actions.length > 2 && (
                  <Badge
                    variant="outline"
                    className="text-[9px] px-1 py-0 text-muted-foreground shrink-0 cursor-default"
                    title={s.actions.slice(2).join(", ")}
                  >
                    +{s.actions.length - 2}
                  </Badge>
                )}
              </div>
            </div>

            {(() => {
              const hasManifest = hasScriptManifest(s.settings)

              return (
                <DropdownMenu>
                  <DropdownMenuTrigger
                    render={
                      <Button
                        size="icon"
                        variant="ghost"
                        className="size-7 shrink-0 text-muted-foreground"
                        aria-label={`Дополнительные действия для ${s.name ?? s.slug}`}
                        onClick={(e) => e.stopPropagation()}
                      />
                    }
                  >
                    <MoreVertical className="size-3.5" />
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end" className="w-max min-w-[200px]">
                    {hasManifest && (
                      <DropdownMenuItem
                        className="whitespace-nowrap text-emerald-500 hover:text-emerald-400 focus:text-emerald-400 focus:bg-emerald-500/10 cursor-pointer"
                        onClick={(e) => {
                          e.stopPropagation()
                          if (s.kind === "payment") {
                            navigate(`/providers/payment?create_from_script=${s.id}`)
                          } else {
                            navigate(`/services/new?from_script=${s.id}`)
                          }
                        }}
                      >
                        <Sparkles className="size-4 mr-2" />
                        Создать {s.kind === "payment" ? "шлюз" : "услугу"}
                      </DropdownMenuItem>
                    )}
                    <DropdownMenuItem
                      className="whitespace-nowrap cursor-pointer"
                      onClick={(e) => {
                        e.stopPropagation()
                        navigate(`/lua/${s.id}/manifest`)
                      }}
                    >
                      <Code2 className="size-4 mr-2" />
                      Манифест
                    </DropdownMenuItem>
                    {canDelete && (
                      <>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem
                          className="whitespace-nowrap text-red-500 hover:text-red-400 focus:text-red-400 focus:bg-red-500/10 cursor-pointer"
                          onClick={(e) => {
                            e.stopPropagation()
                            setDeleteTarget(s)
                          }}
                        >
                          <Trash2 className="size-4 mr-2" />
                          Удалить скрипт
                        </DropdownMenuItem>
                      </>
                    )}
                  </DropdownMenuContent>
                </DropdownMenu>
              )
            })()}
          </div>
        ))}
      </div>
    </div>
  )

  const editorPane = (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col rounded-md border p-3">
      {isMobile && selectedId !== null && (
        <Button
          size="sm"
          variant="ghost"
          className="mb-2"
          onClick={() => navigate("/lua")}
        >
          <ArrowLeft className="size-4" /> К списку скриптов
        </Button>
      )}
      {selectedId === null && (
        <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
          Выберите скрипт слева
        </div>
      )}
      {selectedId !== null && detailLoading && (
        <div className="h-full space-y-2">
          <Skeleton className="h-8 w-1/3" />
          <Skeleton className="h-full w-full" />
        </div>
      )}
      {selectedId !== null && detailError && (
        <div className="flex h-full items-center justify-center text-sm text-destructive">
          Не удалось прочитать файл скрипта: {getErrorDetail(detailError)}
        </div>
      )}
      {selectedId !== null && detail && (
        <div className="flex min-h-0 flex-1 flex-col">
          <div className="mb-2 flex items-center justify-end">
            <Button
              size="sm"
              variant="outline"
              className="h-7 text-xs gap-1.5"
              onClick={() => setDiagnosticsOpen(true)}
            >
              <AlertTriangle className="size-3.5" /> Диагностика
            </Button>
          </div>
          <div className="flex min-h-0 flex-1 flex-col">
            <LuaEditor
              key={detail.id}
              scriptId={detail.id}
              scriptKind={detail.kind}
              scriptName={detail.name ?? detail.slug}
              initialCode={detail.code}
              initialSettings={detail.settings}
              currentVersion={detail.current_version}
              lockVersion={detail.lock_version}
              canEdit={canEdit}
              canTest={canTest}
            />
          </div>
        </div>
      )}
    </div>
  )

  return (
    <div className="flex h-[calc(100vh-8rem)] min-h-0 flex-col gap-4">
      <div className="flex min-h-0 flex-1 gap-4">
        {showList && listPane}
        {showEditor && editorPane}
      </div>

      <CreateLuaScriptDialog open={creating} onOpenChange={setCreating} />

      <Dialog open={diagnosticsOpen} onOpenChange={setDiagnosticsOpen}>
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-3xl">
          <DialogHeader>
            <DialogTitle>Диагностика Lua — {detail?.name ?? detail?.slug}</DialogTitle>
            <DialogDescription>
              Снимки памяти и ошибок (формат A). Файлы хранятся в приватном каталоге и
              очищаются по настройке lua.diagnostics_retention_days.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-2">
            {diagnosticsLoading && (
              <div className="space-y-2">
                <Skeleton className="h-14 w-full" />
                <Skeleton className="h-14 w-full" />
              </div>
            )}
            {!diagnosticsLoading && diagnostics.length === 0 && (
              <p className="rounded-md border border-dashed p-6 text-center text-sm text-muted-foreground">
                Диагностических дампов пока нет.
              </p>
            )}
            {!diagnosticsLoading &&
              diagnostics.map((d) => (
                <div
                  key={d.id}
                  className="flex flex-col gap-2 rounded-md border p-3 text-xs sm:flex-row sm:items-center sm:justify-between"
                >
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge
                        variant={d.reason === "memory_threshold" ? "destructive" : "secondary"}
                        className="text-[10px]"
                      >
                        {d.reason === "memory_threshold" ? "Порог памяти" : "Ошибка"}
                      </Badge>
                      <span className="text-muted-foreground">
                        {new Date(d.created_at).toLocaleString()}
                      </span>
                      {d.script_version != null && (
                        <Badge variant="outline" className="font-mono text-[10px]">
                          v{d.script_version}
                        </Badge>
                      )}
                    </div>
                    <div className="flex flex-wrap gap-x-3 gap-y-0.5 font-mono text-[10px] text-muted-foreground">
                      {d.peak_memory_kb != null && (
                        <span>пик Lua: {Math.round(d.peak_memory_kb / 1024)} МБ</span>
                      )}
                      {typeof d.meta?.memory_delta_kb === "number" && (
                        <span>дельта: {Math.round(d.meta.memory_delta_kb / 1024)} МБ</span>
                      )}
                      <span>размер: {Math.max(1, Math.round(d.size_bytes / 1024))} КБ</span>
                      {d.cid && <span className="break-all">cid: {d.cid}</span>}
                    </div>
                  </div>
                  <Button
                    size="sm"
                    variant="outline"
                    className="h-8 shrink-0 gap-1.5 text-xs"
                    onClick={() => void downloadDiagnostic(d)}
                  >
                    <Download className="size-3.5" /> Скачать
                  </Button>
                </div>
              ))}
          </div>
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={deleteTarget !== null}
        onOpenChange={(v) => !v && setDeleteTarget(null)}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Удалить скрипт?</AlertDialogTitle>
            <AlertDialogDescription>
              Скрипт &laquo;{deleteTarget?.name ?? deleteTarget?.slug}&raquo; и все его
              версии будут безвозвратно удалены. Если на него завязаны услуги или
              провайдеры, они перестанут работать.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Отмена</AlertDialogCancel>
            <AlertDialogAction
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
              onClick={() => {
                if (deleteTarget) remove.mutate(deleteTarget.id)
                setDeleteTarget(null)
              }}
            >
              Удалить
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

    </div>
  )
}
