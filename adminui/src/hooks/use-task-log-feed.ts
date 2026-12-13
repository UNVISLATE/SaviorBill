import { useEffect, useState } from "react"

import { api } from "@/api/api.ts"

export interface TaskLogEntry {
  kind: string
  op: string
  token_or_cid: string
  state: string
  detail: string | null
  owner_id: number | null
  ts: number
  meta?: Record<string, unknown> | null
}

const MAX_ITEMS = 100

function mergeBacklog(
  prev: TaskLogEntry[],
  kind: string,
  items: TaskLogEntry[],
): TaskLogEntry[] {
  return [...items, ...prev.filter((item) => item.kind !== kind)]
    .sort((a, b) => b.ts - a.ts)
    .slice(0, MAX_ITEMS * 2)
}

function mergeEvent(prev: TaskLogEntry[], item: TaskLogEntry): TaskLogEntry[] {
  const next = [
    item,
    ...prev.filter(
      (existing) => existing.kind !== item.kind || existing.ts !== item.ts,
    ),
  ]
  const sameKind = next
    .filter((entry) => entry.kind === item.kind)
    .slice(0, MAX_ITEMS)
  const otherKinds = next.filter((entry) => entry.kind !== item.kind)
  return [...sameKind, ...otherKinds].sort((a, b) => b.ts - a.ts)
}

/** Live-журнал media/lua через общий админский WS; REST — fallback при разрыве. */
export function useTaskLogFeed() {
  const [items, setItems] = useState<TaskLogEntry[]>([])
  const [connected, setConnected] = useState(false)
  const [isLoading, setIsLoading] = useState(true)
  const [isError, setIsError] = useState(false)

  useEffect(() => {
    if (connected) return
    let cancelled = false

    const load = async () => {
      try {
        const [media, lua] = await Promise.all([
          api.get<TaskLogEntry[]>("/v1/admin/tasks/media", {
            params: { limit: MAX_ITEMS },
          }),
          api.get<TaskLogEntry[]>("/v1/admin/tasks/lua", {
            params: { limit: MAX_ITEMS },
          }),
        ])
        if (cancelled) return
        setItems(
          [...media.data, ...lua.data].sort((a, b) => b.ts - a.ts),
        )
        setIsError(false)
      } catch {
        if (!cancelled) setIsError(true)
      } finally {
        if (!cancelled) setIsLoading(false)
      }
    }

    void load()
    const timer = setInterval(load, 4000)
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [connected])

  useEffect(() => {
    let closed = false
    let retry = 0
    let timer: ReturnType<typeof setTimeout> | undefined
    let ws: WebSocket | null = null

    const connect = () => {
      if (closed) return
      const proto = location.protocol === "https:" ? "wss" : "ws"
      ws = new WebSocket(
        `${proto}://${location.host}/api/ws/v1/events?channels=tasks:media,tasks:lua`,
      )
      ws.onopen = () => {
        retry = 0
        setConnected(true)
        setIsError(false)
        ws?.send("{}")
      }
      ws.onmessage = (event) => {
        try {
          const data = JSON.parse(event.data) as {
            type?: string
            channel?: string
            action?: string
            items?: TaskLogEntry[]
            item?: TaskLogEntry
          }
          if (data.type !== "tasks" || !data.channel) return
          const kind = data.channel.split(":")[1]
          if (!kind) return
          if (data.action === "backlog" && Array.isArray(data.items)) {
            setItems((prev) => mergeBacklog(prev, kind, data.items ?? []))
            setIsLoading(false)
          } else if (data.action === "event" && data.item) {
            setItems((prev) => mergeEvent(prev, data.item as TaskLogEntry))
            setIsLoading(false)
          }
        } catch {
          // Ignore malformed frames; REST fallback remains active.
        }
      }
      ws.onclose = () => {
        if (closed) return
        setConnected(false)
        timer = setTimeout(connect, Math.min(30_000, 1_000 * 2 ** retry++))
      }
    }

    connect()
    return () => {
      closed = true
      setConnected(false)
      if (timer) clearTimeout(timer)
      ws?.close()
    }
  }, [])

  return { items, connected, isLoading, isError }
}
