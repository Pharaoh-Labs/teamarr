import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"

import {
  createBroadcasterTeam,
  deleteBroadcasterTeam,
  getBroadcasterTeams,
  updateBroadcasterTeam,
  type BroadcasterTeamWrite,
} from "@/api/broadcasterTeams"

const KEY = ["broadcaster-teams"] as const

export function useBroadcasterTeams() {
  return useQuery({ queryKey: KEY, queryFn: getBroadcasterTeams })
}

function useInvalidate() {
  const qc = useQueryClient()
  return () => qc.invalidateQueries({ queryKey: KEY })
}

export function useCreateBroadcasterTeam() {
  const invalidate = useInvalidate()
  return useMutation({ mutationFn: createBroadcasterTeam, onSuccess: invalidate })
}

export function useUpdateBroadcasterTeam() {
  const invalidate = useInvalidate()
  return useMutation({
    mutationFn: ({ id, ...data }: BroadcasterTeamWrite & { id: number }) =>
      updateBroadcasterTeam(id, data),
    onSuccess: invalidate,
  })
}

export function useDeleteBroadcasterTeam() {
  const invalidate = useInvalidate()
  return useMutation({ mutationFn: deleteBroadcasterTeam, onSuccess: invalidate })
}
