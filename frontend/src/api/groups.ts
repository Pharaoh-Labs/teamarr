import { api } from "./client"
import type {
  BulkGroupUpdateRequest,
  BulkGroupUpdateResponse,
  EventGroup,
  EventGroupCreate,
  EventGroupListResponse,
  EventGroupUpdate,
  PreviewGroupResponse,
} from "./types"

export async function listGroups(
  includeDisabled = false,
  includeStats = true
): Promise<EventGroupListResponse> {
  const params = new URLSearchParams()
  if (includeDisabled) params.set("include_disabled", "true")
  if (includeStats) params.set("include_stats", "true")
  return api.get(`/groups?${params}`)
}

export async function getGroup(groupId: number): Promise<EventGroup> {
  return api.get(`/groups/${groupId}`)
}

/** A group whose Dispatcharr M3U source channel-group no longer exists (lylt). */
export interface StaleGroup {
  id: number
  name: string
  display_name: string | null
  m3u_group_id: number | null
  m3u_group_name: string | null
  m3u_account_id: number | null
  m3u_account_name: string | null
  source_last_seen: string | null
  total_stream_count: number
}

export async function getStaleGroups(): Promise<StaleGroup[]> {
  return api.get("/groups/stale")
}

/** An M3U account gone from Dispatcharr, with its sources that read nothing (#1405). */
export interface MissingAccount {
  account_id: number
  account_name: string | null
  absent_runs: number
  first_absent_at: string | null
  /** The user chose to keep the sources: listed, but no longer asked about. */
  dismissed: boolean
  sources: {
    id: number
    name: string
    m3u_group_name: string | null
    enabled: boolean
    managed: boolean
  }[]
}

export async function getMissingAccounts(): Promise<MissingAccount[]> {
  return api.get("/groups/missing-accounts")
}

export async function keepMissingAccount(accountId: number): Promise<{ success: boolean }> {
  return api.post(`/groups/missing-accounts/${accountId}/keep`, {})
}

export async function removeMissingAccount(
  accountId: number
): Promise<{ success: boolean; sources_removed: number; candidates_removed: number }> {
  return api.delete(`/groups/missing-accounts/${accountId}`)
}

export async function createGroup(data: EventGroupCreate): Promise<EventGroup> {
  return api.post("/groups", data)
}

/** Live resolution of a group-name pattern against Dispatcharr M3U groups (exception-keyword sources). */
export interface GroupPatternPreview {
  valid: boolean
  total: number
  matches: { id: number; name: string }[]
}

export async function previewGroupPattern(
  pattern: string
): Promise<GroupPatternPreview> {
  return api.post("/groups/dispatcharr/group-pattern-preview", { pattern })
}

export async function updateGroup(
  groupId: number,
  data: EventGroupUpdate
): Promise<EventGroup> {
  return api.put(`/groups/${groupId}`, data)
}

export async function deleteGroup(
  groupId: number
): Promise<{ success: boolean; message: string; channels_deleted: number }> {
  return api.delete(`/groups/${groupId}`)
}

export async function enableGroup(
  groupId: number
): Promise<{ success: boolean; message: string }> {
  return api.post(`/groups/${groupId}/enable`)
}

export async function disableGroup(
  groupId: number
): Promise<{ success: boolean; message: string }> {
  return api.post(`/groups/${groupId}/disable`)
}

export async function previewGroup(
  groupId: number
): Promise<PreviewGroupResponse> {
  return api.get(`/groups/${groupId}/preview`)
}

export interface RawStream {
  stream_id: number
  stream_name: string
  /** Reason stream would be filtered by builtin filters (null if passes) */
  builtin_filtered: string | null
}

export interface RawStreamsResponse {
  group_id: number
  group_name: string
  total: number
  streams: RawStream[]
}

export async function getRawStreams(
  groupId: number
): Promise<RawStreamsResponse> {
  return api.get(`/groups/${groupId}/streams/raw`)
}

// Pipeline-truth extraction tester (#458) — runs the REAL Python extraction
// functions server-side; the client-side JS highlighting is only approximate.

export interface ExtractionPatterns {
  teams_pattern?: string | null
  teams_enabled?: boolean
  date_pattern?: string | null
  date_enabled?: boolean
  month_pattern?: string | null
  month_enabled?: boolean
  day_pattern?: string | null
  day_enabled?: boolean
  time_pattern?: string | null
  time_enabled?: boolean
  league_pattern?: string | null
  league_enabled?: boolean
  fighters_pattern?: string | null
  fighters_enabled?: boolean
  event_name_pattern?: string | null
  event_name_enabled?: boolean
}

export interface ExtractionFieldResult {
  matched: boolean
  values: string[]
}

export interface StreamExtractionResult {
  stream_name: string
  teams: ExtractionFieldResult | null
  fighters: ExtractionFieldResult | null
  event_name: ExtractionFieldResult | null
  date: ExtractionFieldResult | null
  time: ExtractionFieldResult | null
  league: ExtractionFieldResult | null
}

export interface TestExtractionResponse {
  results: StreamExtractionResult[]
  pattern_errors: Record<string, string>
  warnings: string[]
  /** Format learned from the streams for blob date patterns (#474), e.g. "%d/%m/%Y" */
  learned_date_format: string | null
}

export async function testExtraction(
  streamNames: string[],
  patterns: ExtractionPatterns
): Promise<TestExtractionResponse> {
  return api.post("/groups/test-extraction", {
    stream_names: streamNames,
    patterns,
  })
}

export async function bulkUpdateGroups(
  data: BulkGroupUpdateRequest
): Promise<BulkGroupUpdateResponse> {
  return api.put("/groups/bulk", data)
}

export interface ClearCacheResponse {
  success: boolean
  group_id?: number
  group_name?: string
  entries_cleared?: number
  total_cleared?: number
  by_group?: { group_id: number; cleared: number }[]
}

export async function clearGroupMatchCache(
  groupId: number
): Promise<ClearCacheResponse> {
  return api.post(`/groups/${groupId}/cache/clear`)
}

export async function clearGroupsMatchCache(
  groupIds: number[]
): Promise<ClearCacheResponse> {
  return api.post("/groups/cache/clear", { group_ids: groupIds })
}

export async function clearAllMatchCache(): Promise<ClearCacheResponse> {
  return api.post("/groups/cache/clear-all")
}

export interface MatchCacheStats {
  total_entries: number
}

export async function getMatchCacheStats(): Promise<MatchCacheStats> {
  return api.get("/groups/cache/stats")
}

