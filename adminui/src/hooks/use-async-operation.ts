import { useEffect, useRef } from "react"
import { useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query"

import { api } from "@/api/api.ts"

export interface AsyncOperationJob {
  id: number
  account_id: number
  actor_id: number | null
  kind: string
  target_type: string
  target_id: number | null
  status: string
  result?: Record<string, unknown> | null
  error_code?: string | null
  error_message?: string | null
  request_payload?: Record<string, unknown> | null
  idempotency_key?: string | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  updated_at?: string
}

export interface Page<T> {
  items: T[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

export const OPERATION_ACTIVE_STATUSES = new Set(["pending", "processing"])

export function isOperationActive(status?: string | null): boolean {
  return Boolean(status && OPERATION_ACTIVE_STATUSES.has(status))
}

export const OPERATION_STATUS_VARIANT: Record<
  string,
  "default" | "outline" | "destructive" | "secondary"
> = {
  pending: "secondary",
  processing: "secondary",
  succeeded: "default",
  failed: "destructive",
  cancelled: "outline",
  review: "destructive",
}

/**
 * Polls one async operation until terminal and invalidates dependent queries.
 * SSE/polling is a hint: the GET endpoint remains the source of truth.
 */
export function useAsyncOperation(
  operationId: number | null,
  invalidateKeys: QueryKey[] = [],
) {
  const qc = useQueryClient()
  const query = useQuery<AsyncOperationJob>({
    queryKey: ["admin-operation-job", operationId],
    queryFn: async () =>
      (await api.get<AsyncOperationJob>(`/v1/admin/operations/jobs/${operationId}`))
        .data,
    enabled: operationId != null,
    refetchInterval: (q) => {
      const status = q.state.data?.status
      return isOperationActive(status) ? 1000 : false
    },
  })

  const data = query.data
  const lastInvalidated = useRef<string | null>(null)
  useEffect(() => {
    if (!data || isOperationActive(data.status)) return
    const marker = `${data.id}:${data.status}`
    if (lastInvalidated.current === marker) return
    lastInvalidated.current = marker
    for (const key of invalidateKeys) {
      void qc.invalidateQueries({ queryKey: key })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data?.id, data?.status, qc])

  return query
}
