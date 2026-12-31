import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import {
  getNumberingExceptions,
  createNumberingException,
  updateNumberingException,
  deleteNumberingException,
  getNumberingPreview,
  getPostseasonChoices,
  getSegmentCodes,
} from "@/api/numberingExceptions"
import type {
  NumberingExceptionCreate,
  NumberingExceptionUpdate,
} from "@/api/numberingExceptions"

const KEY = ["numbering-exceptions"]
const PREVIEW_KEY = ["numbering-exceptions", "preview"]

function useInvalidate() {
  const qc = useQueryClient()
  return () => {
    qc.invalidateQueries({ queryKey: KEY })
    // Block edits arm a re-grid — the numbering settings blob carries that flag.
    qc.invalidateQueries({ queryKey: ["settings", "channel-numbering"] })
  }
}

export function useNumberingExceptions() {
  return useQuery({ queryKey: KEY, queryFn: getNumberingExceptions })
}

export function useNumberingPreview() {
  return useQuery({ queryKey: PREVIEW_KEY, queryFn: getNumberingPreview })
}

export function usePostseasonChoices() {
  return useQuery({
    queryKey: ["numbering-exceptions", "postseason-choices"],
    queryFn: getPostseasonChoices,
    staleTime: Infinity,
  })
}

export function useSegmentCodes() {
  return useQuery({
    queryKey: ["numbering-exceptions", "segment-codes"],
    queryFn: getSegmentCodes,
    staleTime: Infinity,
  })
}

export function useCreateNumberingException() {
  const invalidate = useInvalidate()
  return useMutation({
    mutationFn: (data: NumberingExceptionCreate) => createNumberingException(data),
    onSuccess: invalidate,
  })
}

export function useUpdateNumberingException() {
  const invalidate = useInvalidate()
  return useMutation({
    mutationFn: ({ id, data }: { id: number; data: NumberingExceptionUpdate }) =>
      updateNumberingException(id, data),
    onSuccess: invalidate,
  })
}

export function useDeleteNumberingException() {
  const invalidate = useInvalidate()
  return useMutation({
    mutationFn: (id: number) => deleteNumberingException(id),
    onSuccess: invalidate,
  })
}
