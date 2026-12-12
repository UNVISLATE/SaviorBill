import { useEffect } from "react"
import { useQuery, useQueryClient } from "@tanstack/react-query"

import { api } from "@/api/api.ts"

export interface OperationsSummary {
  visible: number
  open: number
  in_progress: number
  critical: number
}

interface OperationsEvent extends OperationsSummary {
  type: "operations"
  action: "snapshot" | "opened" | "updated" | "resolved" | "ignored"
  task_id?: number
  task_type?: string
  status?: string
  severity?: string
}

/**
 * Один WS на всю админку: обновляет счётчик и список операций.
 * REST-запрос остаётся fallback'ом, если WS переподключается.
 */
export function useAdminOperationsFeed(enabled: boolean) {
  const qc = useQueryClient()

  const summary = useQuery<OperationsSummary>({
    queryKey: ["admin-operations-summary"],
    queryFn: async () => (await api.get("/v1/admin/operations/summary")).data,
    enabled,
    refetchInterval: 30_000,
    staleTime: 10_000,
  })

  useEffect(() => {
    if (!enabled) return
    let closed = false
    let retry = 0
    let timer: ReturnType<typeof setTimeout> | undefined
    let ws: WebSocket | null = null

    const invalidate = () => {
      void qc.invalidateQueries({ queryKey: ["admin-operations"] })
      void qc.invalidateQueries({ queryKey: ["admin-operations-summary"] })
    }

    const connect = () => {
      if (closed) return
      const proto = location.protocol === "https:" ? "wss" : "ws"
      ws = new WebSocket(`${proto}://${location.host}/api/ws/v1/events`)
      ws.onopen = () => {
        retry = 0
        ws?.send("{}")
      }
      ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data) as OperationsEvent
          if (data.type !== "operations") return
          if (data.action === "snapshot") {
            qc.setQueryData<OperationsSummary>(
              ["admin-operations-summary"],
              {
                visible: data.visible,
                open: data.open,
                in_progress: data.in_progress,
                critical: data.critical,
              },
            )
            invalidate()
            return
          }
          invalidate()
        } catch {
          // Ignore malformed frames; the REST fallback still refreshes.
        }
      }
      ws.onclose = () => {
        if (closed) return
        timer = setTimeout(connect, Math.min(30_000, 1_000 * 2 ** retry++))
      }
    }

    connect()
    return () => {
      closed = true
      if (timer) clearTimeout(timer)
      ws?.close()
    }
  }, [enabled, qc])

  return summary.data
}
