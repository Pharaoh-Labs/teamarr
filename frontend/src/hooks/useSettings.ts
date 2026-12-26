import { useMutation, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query"
import {
  getSettings,
  updateDispatcharrSettings,
  adoptDispatcharrApiKey,
  testDispatcharrConnection,
  getDispatcharrStatus,
  getDispatcharrEPGSources,
  updateLifecycleSettings,
  getSchedulerSettings,
  updateSchedulerSettings,
  getSchedulerStatus,
  getEPGSettings,
  updateEPGSettings,
  getDurationSettings,
  updateDurationSettings,
  getDisplaySettings,
  getReconciliationSettings,
  updateDisplaySettings,
  updateReconciliationSettings,
  getTeamFilterSettings,
  updateTeamFilterSettings,
  getExceptionKeywords,
  createExceptionKeyword,
  deleteExceptionKeyword,
  getChannelNumberingSettings,
  updateChannelNumberingSettings,
  getStreamOrderingSettings,
  updateStreamOrderingSettings,
  applyStreamOrdering,
  getStreamOrderingScopes,
  getStreamOrderingScope,
  createStreamOrderingScope,
  updateStreamOrderingScope,
  deleteStreamOrderingScope,
  getManagedTeamStreamOrderingScope,
  updateManagedTeamStreamOrderingScope,
  getUpdateCheckSettings,
  updateUpdateCheckSettings,
  checkForUpdates,
  getFeedSeparationSettings,
  updateFeedSeparationSettings,
  getLeagueConfigs,
  getLeagueDivisions,
  upsertLeagueConfig,
  deleteLeagueConfig,
  getEmbySettings,
  updateEmbySettings,
  testEmbyConnection,
  getJellyfinSettings,
  updateJellyfinSettings,
  testJellyfinConnection,
  getChannelsDVRSettings,
  updateChannelsDVRSettings,
  testChannelsDVRConnection,
  getChannelsDVRSources,
  getChannelsDVRLineups,
  getPlexSettings,
  updatePlexSettings,
  testPlexConnection,
  getPlexDvrs,
  getSiloSettings,
  updateSiloSettings,
  testSiloConnection,
  getProxyProviders,
  getProxySettings,
  updateProxySettings,
  getManagedTeamChannelSettings,
  updateManagedTeamChannelSettings,
} from "@/api/settings"

// ---------------------------------------------------------------------------
// Factories
//
// Every settings group gets a query hook keyed ["settings", <scope>] and a
// mutation hook with SCOPED invalidation: the all-settings query (exact) plus
// the group's own scoped query and any listed dependents — not the whole
// ["settings"] prefix tree, so saving one group no longer refetches them all.
// ---------------------------------------------------------------------------

const SETTINGS_ROOT: QueryKey = ["settings"]

function settingsQueryHook<T>(scope: string, queryFn: () => Promise<T>) {
  return function useSettingsGroupQuery() {
    return useQuery({ queryKey: ["settings", scope], queryFn })
  }
}

function settingsMutationHook<TData, TVariables>(
  mutationFn: (variables: TVariables) => Promise<TData>,
  invalidates: QueryKey[] = [],
) {
  return function useSettingsGroupMutation() {
    const queryClient = useQueryClient()
    return useMutation({
      mutationFn,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: SETTINGS_ROOT, exact: true })
        for (const key of invalidates) {
          queryClient.invalidateQueries({ queryKey: key })
        }
      },
    })
  }
}

// ---------------------------------------------------------------------------
// All settings
// ---------------------------------------------------------------------------

export function useSettings() {
  return useQuery({
    queryKey: SETTINGS_ROOT,
    queryFn: getSettings,
  })
}

// ---------------------------------------------------------------------------
// Settings groups (query + mutation pairs)
// ---------------------------------------------------------------------------

export const useUpdateDispatcharrSettings = settingsMutationHook(updateDispatcharrSettings)
// Saves the adopted key server-side, so the settings query must refetch (#817)
export const useAdoptDispatcharrApiKey = settingsMutationHook(adoptDispatcharrApiKey)

// Lifecycle range changes can arm a channel re-grid (force_channel_relayout_pending)
export const useUpdateLifecycleSettings = settingsMutationHook(updateLifecycleSettings, [
  ["settings", "channel-numbering"],
])

export const useManagedTeamChannelSettings = settingsQueryHook(
  "managed-team-channels",
  getManagedTeamChannelSettings,
)
export const useUpdateManagedTeamChannelSettings = settingsMutationHook(
  updateManagedTeamChannelSettings,
  [["settings", "managed-team-channels"]],
)

export const useManagedTeamStreamOrderingScope = settingsQueryHook(
  "stream-ordering-managed-team-scope",
  getManagedTeamStreamOrderingScope,
)
export const useUpdateManagedTeamStreamOrderingScope = settingsMutationHook(
  updateManagedTeamStreamOrderingScope,
  [["settings", "stream-ordering-managed-team-scope"]],
)

export const useSchedulerSettings = settingsQueryHook("scheduler", getSchedulerSettings)
export const useUpdateSchedulerSettings = settingsMutationHook(updateSchedulerSettings, [
  ["settings", "scheduler"],
  ["scheduler"],
])

export const useEPGSettings = settingsQueryHook("epg", getEPGSettings)
// Also refetches the sources list: saving the Dispatcharr-as-a-Stream-Source
// selection creates or disables source rows on the server (#986).
export const useUpdateEPGSettings = settingsMutationHook(updateEPGSettings, [
  ["settings", "epg"],
  ["groups"],
])

export const useDurationSettings = settingsQueryHook("durations", getDurationSettings)
export const useUpdateDurationSettings = settingsMutationHook(updateDurationSettings, [
  ["settings", "durations"],
])

export const useReconciliationSettings = settingsQueryHook(
  "reconciliation",
  getReconciliationSettings,
)
export const useUpdateReconciliationSettings = settingsMutationHook(
  updateReconciliationSettings,
  [["settings", "reconciliation"]],
)

export const useDisplaySettings = settingsQueryHook("display", getDisplaySettings)
export const useUpdateDisplaySettings = settingsMutationHook(updateDisplaySettings, [
  ["settings", "display"],
  ["sports"], // sport naming (#691) changes every sport label
])

export const useTeamFilterSettings = settingsQueryHook("team-filter", getTeamFilterSettings)
export const useUpdateTeamFilterSettings = settingsMutationHook(updateTeamFilterSettings, [
  ["settings", "team-filter"],
])

export const useChannelNumberingSettings = settingsQueryHook(
  "channel-numbering",
  getChannelNumberingSettings,
)
export const useUpdateChannelNumberingSettings = settingsMutationHook(
  updateChannelNumberingSettings,
  [["settings", "channel-numbering"]],
)

export const useStreamOrderingSettings = settingsQueryHook(
  "stream-ordering",
  getStreamOrderingSettings,
)
export const useUpdateStreamOrderingSettings = settingsMutationHook(updateStreamOrderingSettings, [
  ["settings", "stream-ordering"],
])

/** Reorder-only pass (#576): no query to invalidate — it changes Dispatcharr, not settings. */
export function useApplyStreamOrdering() {
  return useMutation({ mutationFn: applyStreamOrdering })
}

export const useStreamOrderingScopes = settingsQueryHook(
  "stream-ordering-scopes",
  getStreamOrderingScopes,
)

export function useStreamOrderingScope(id: number | null) {
  return useQuery({
    queryKey: ["settings", "stream-ordering-scopes", id],
    queryFn: () => getStreamOrderingScope(id!),
    enabled: id !== null,
  })
}

function streamOrderingScopeMutationHook<TData, TVariables>(
  mutationFn: (variables: TVariables) => Promise<TData>,
) {
  return function useStreamOrderingScopeMutation() {
    const queryClient = useQueryClient()
    return useMutation({
      mutationFn,
      onSuccess: () => {
        queryClient.invalidateQueries({ queryKey: ["settings", "stream-ordering-scopes"] })
      },
    })
  }
}

export const useCreateStreamOrderingScope = streamOrderingScopeMutationHook(createStreamOrderingScope)
export const useUpdateStreamOrderingScope = streamOrderingScopeMutationHook(
  ({ id, data }: { id: number; data: Parameters<typeof updateStreamOrderingScope>[1] }) =>
    updateStreamOrderingScope(id, data),
)
export const useDeleteStreamOrderingScope = streamOrderingScopeMutationHook(deleteStreamOrderingScope)

export const useUpdateCheckSettings = settingsQueryHook("update-check", getUpdateCheckSettings)
export const useUpdateUpdateCheckSettings = settingsMutationHook(updateUpdateCheckSettings, [
  ["settings", "update-check"],
])

export const useFeedSeparationSettings = settingsQueryHook(
  "feed-separation",
  getFeedSeparationSettings,
)
export const useUpdateFeedSeparationSettings = settingsMutationHook(updateFeedSeparationSettings, [
  ["settings", "feed-separation"],
])

export const useEmbySettings = settingsQueryHook("emby", getEmbySettings)
export const useUpdateEmbySettings = settingsMutationHook(updateEmbySettings, [
  ["settings", "emby"],
])

export const useJellyfinSettings = settingsQueryHook("jellyfin", getJellyfinSettings)
export const useUpdateJellyfinSettings = settingsMutationHook(updateJellyfinSettings, [
  ["settings", "jellyfin"],
])

export const useChannelsDVRSettings = settingsQueryHook("channelsdvr", getChannelsDVRSettings)
export const useUpdateChannelsDVRSettings = settingsMutationHook(updateChannelsDVRSettings, [
  ["settings", "channelsdvr"],
  ["channelsdvr", "sources"],
  ["channelsdvr", "lineups"],
])

export const usePlexSettings = settingsQueryHook("plex", getPlexSettings)
export const useUpdatePlexSettings = settingsMutationHook(updatePlexSettings, [
  ["settings", "plex"],
  ["plex", "dvrs"],
])

export const useSiloSettings = settingsQueryHook("silo", getSiloSettings)
export const useUpdateSiloSettings = settingsMutationHook(updateSiloSettings, [
  ["settings", "silo"],
])

export const useProxySettings = settingsQueryHook("proxy", getProxySettings)
export const useUpdateProxySettings = settingsMutationHook(updateProxySettings, [
  ["settings", "proxy"],
])
export const useProxyProviders = settingsQueryHook("proxy-providers", getProxyProviders)

// ---------------------------------------------------------------------------
// Connection tests (no cache interaction)
// ---------------------------------------------------------------------------

export function useTestDispatcharrConnection() {
  return useMutation({ mutationFn: testDispatcharrConnection })
}

export function useTestEmbyConnection() {
  return useMutation({ mutationFn: testEmbyConnection })
}

export function useTestJellyfinConnection() {
  return useMutation({ mutationFn: testJellyfinConnection })
}

export function useTestChannelsDVRConnection() {
  return useMutation({ mutationFn: testChannelsDVRConnection })
}

export function useTestPlexConnection() {
  return useMutation({ mutationFn: testPlexConnection })
}

export function useTestSiloConnection() {
  return useMutation({ mutationFn: testSiloConnection })
}

// ---------------------------------------------------------------------------
// Status / discovery queries
// ---------------------------------------------------------------------------

export function useDispatcharrStatus() {
  return useQuery({
    queryKey: ["dispatcharr", "status"],
    queryFn: getDispatcharrStatus,
    refetchInterval: 30000, // Refresh every 30 seconds
  })
}

export function useDispatcharrEPGSources(enabled: boolean = true) {
  return useQuery({
    queryKey: ["dispatcharr", "epg-sources"],
    queryFn: getDispatcharrEPGSources,
    enabled, // Only fetch when Dispatcharr is configured
    staleTime: 60000, // 1 minute
  })
}

export function useSchedulerStatus() {
  return useQuery({
    queryKey: ["scheduler", "status"],
    queryFn: getSchedulerStatus,
    refetchInterval: 10000, // Refresh every 10 seconds
  })
}

export function useChannelsDVRSources(url: string | null | undefined) {
  return useQuery({
    queryKey: ["channelsdvr", "sources", url ?? ""],
    queryFn: () => getChannelsDVRSources(url ?? undefined),
    enabled: !!url,
    retry: false,
    staleTime: 30_000,
  })
}

export function useChannelsDVRLineups(url: string | null | undefined) {
  return useQuery({
    queryKey: ["channelsdvr", "lineups", url ?? ""],
    queryFn: () => getChannelsDVRLineups(url ?? undefined),
    enabled: !!url,
    retry: false,
    staleTime: 30_000,
  })
}

export function usePlexDvrs(url: string | null | undefined, token: string | null | undefined) {
  return useQuery({
    queryKey: ["plex", "dvrs", url ?? "", token ?? ""],
    queryFn: () => getPlexDvrs(url ?? undefined, token ?? undefined),
    enabled: !!url && !!token,
    retry: false,
    staleTime: 30_000,
  })
}

// ---------------------------------------------------------------------------
// Update checks
// ---------------------------------------------------------------------------

export function useCheckForUpdates(enabled: boolean = true) {
  return useQuery({
    queryKey: ["updates", "check"],
    queryFn: () => checkForUpdates(false),
    enabled,
    staleTime: 1000 * 60 * 60, // 1 hour (matches backend cache)
    refetchInterval: 1000 * 60 * 60, // Refetch every hour
    refetchOnWindowFocus: false, // Don't spam GitHub API
  })
}

export function useForceCheckForUpdates() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: () => checkForUpdates(true),
    onSuccess: (data) => {
      queryClient.setQueryData(["updates", "check"], data)
    },
  })
}

// ---------------------------------------------------------------------------
// Exception keywords
// ---------------------------------------------------------------------------

export function useExceptionKeywords(includeDisabled: boolean = false) {
  return useQuery({
    queryKey: ["keywords", { includeDisabled }],
    queryFn: () => getExceptionKeywords(includeDisabled),
  })
}

export function useCreateExceptionKeyword() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (data: Parameters<typeof createExceptionKeyword>[0]) =>
      createExceptionKeyword(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["keywords"] })
    },
  })
}

export function useDeleteExceptionKeyword() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (id: number) => deleteExceptionKeyword(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["keywords"] })
    },
  })
}

// ---------------------------------------------------------------------------
// Per-league channel configs
// ---------------------------------------------------------------------------

export function useLeagueConfigs() {
  return useQuery({
    queryKey: ["league-configs"],
    queryFn: getLeagueConfigs,
  })
}

export function useLeagueDivisions() {
  return useQuery({
    queryKey: ["league-divisions"],
    queryFn: getLeagueDivisions,
    staleTime: Infinity, // a static catalog compiled into the backend
  })
}

export function useUpsertLeagueConfig() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ leagueCode, data }: {
      leagueCode: string
      data: {
        channel_profile_ids?: (number | string)[] | null
        channel_group_id?: number | null
        channel_group_mode?: string | null
        matchup_order?: string | null
        included_divisions?: string[] | null
      }
    }) => upsertLeagueConfig(leagueCode, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["league-configs"] })
    },
  })
}

export function useDeleteLeagueConfig() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (leagueCode: string) => deleteLeagueConfig(leagueCode),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["league-configs"] })
    },
  })
}
