import { api } from "./client"

export interface ManagedChannel {
  id: number
  channel_type: "event" | "team"
  team_id: number | null
  // A team's keyword channel (#1289): the keyword label
  exception_keyword?: string | null
  event_epg_group_id: number | null // Source group (provenance, not ownership)
  event_id: string
  event_provider: string
  tvg_id: string
  channel_name: string
  channel_number: string | null
  logo_url: string | null
  dispatcharr_channel_id: number | null
  dispatcharr_uuid: string | null
  home_team: string | null
  home_team_abbrev: string | null
  away_team: string | null
  away_team_abbrev: string | null
  event_date: string | null
  event_name: string | null
  league: string | null
  sport: string | null
  scheduled_delete_at: string | null
  sync_status: string
  created_at: string | null
  updated_at: string | null
  deleted_at: string | null
}

export interface ManagedChannelListResponse {
  channels: ManagedChannel[]
  total: number
}

export interface ReconciliationIssue {
  issue_type: string
  severity: string
  managed_channel_id: number | null
  dispatcharr_channel_id: number | null
  channel_name: string | null
  event_id: string | null
  details: Record<string, unknown>
  suggested_action: string | null
  auto_fixable: boolean
}

export interface ReconciliationSummary {
  orphan_teamarr: number
  orphan_dispatcharr: number
  duplicate: number
  drift: number
  total: number
  fixed: number
  skipped: number
  errors: number
}

export interface ReconciliationResponse {
  started_at: string | null
  completed_at: string | null
  summary: ReconciliationSummary
  issues_found: ReconciliationIssue[]
  issues_fixed: Record<string, unknown>[]
  issues_skipped: Record<string, unknown>[]
  errors: string[]
}

export interface SyncResponse {
  created_count: number
  existing_count: number
  skipped_count: number
  deleted_count: number
  error_count: number
  created: Record<string, unknown>[]
  errors: Record<string, unknown>[]
}

export interface DeleteResponse {
  success: boolean
  message: string
}

export interface PendingDeletionsResponse {
  count: number
  channels: Array<{
    id: number
    channel_name: string
    tvg_id: string
    scheduled_delete_at: string | null
    dispatcharr_channel_id: number | null
  }>
}

export async function listManagedChannels(
  groupId?: number,
  includeDeleted = false,
  sport?: string,
  league?: string,
): Promise<ManagedChannelListResponse> {
  const params = new URLSearchParams()
  if (groupId !== undefined) params.set("group_id", groupId.toString())
  if (sport) params.set("sport", sport)
  if (league) params.set("league", league)
  if (includeDeleted) params.set("include_deleted", "true")
  const query = params.toString()
  return api.get(`/channels/managed${query ? `?${query}` : ""}`)
}

export async function deleteManagedChannel(channelId: number): Promise<DeleteResponse> {
  return api.delete(`/channels/managed/${channelId}`)
}

export async function syncLifecycle(): Promise<SyncResponse> {
  return api.post("/channels/sync", {})
}

export async function getReconciliationStatus(): Promise<ReconciliationResponse> {
  return api.get("/channels/reconciliation/status")
}

export async function runReconciliation(
  autoFix: boolean,
): Promise<ReconciliationResponse> {
  return api.post("/channels/reconciliation/fix", {
    auto_fix: autoFix,
  })
}

export async function getPendingDeletions(): Promise<PendingDeletionsResponse> {
  return api.get("/channels/pending-deletions")
}

// Delete an orphan channel directly from Dispatcharr (not tracked in Teamarr)
export async function deleteDispatcharrChannel(channelId: number): Promise<DeleteResponse> {
  return api.delete(`/channels/dispatcharr/${channelId}`)
}

// Reset All - preview and delete all Teamarr channels from Dispatcharr
export interface ResetChannelInfo {
  dispatcharr_channel_id: number
  uuid: string | null
  tvg_id: string
  channel_name: string
  channel_number: string | null
  stream_count: number
}

export interface ResetPreviewResponse {
  success: boolean
  channel_count: number
  channels: ResetChannelInfo[]
}

export interface ResetExecuteResponse {
  success: boolean
  deleted_count: number
  error_count: number
  errors: string[]
}

export async function previewResetChannels(): Promise<ResetPreviewResponse> {
  return api.get("/channels/reset")
}

export async function executeResetChannels(): Promise<ResetExecuteResponse> {
  return api.post("/channels/reset", {})
}

export interface StreamRuleMatch {
  type: string
  value: string
  priority: number
  is_winner: boolean          // the priority-mode rule that set the band
  mode: "priority" | "score"  // 'priority' (band) or 'score' (additive contributor)
  points: number              // signed contribution for score-mode rules
  condition?: string  // the rule's "Only when" game condition (#539); "" = always
}

export interface ChannelStreamEntry {
  dispatcharr_stream_id: number
  stream_name: string | null
  source_group: string | null
  m3u_account_name: string | null
  match_method: string | null
  match_type: string | null
  exception_keyword: string | null
  /** #1170: active, but held off the channel by the stream limit. */
  over_limit?: boolean
  priority: number            // stored sort key from the last generation run
  expected_priority: number   // recomputed under current rules (for staleness)
  feed_side?: string | null   // 'home' | 'away' | null = unknown (#533); null is a real answer
  stream_stats: Record<string, unknown> | null
  stream_stats_updated_at: string | null
  matched_rules: StreamRuleMatch[]
  sorting_scope: string
  matched_event: string | null
  matched_league: string | null
  cache_match_method: string | null
  cache_created_at: string | null
  match_aliases: StreamNameMatch[]
  match_patterns: StreamNameMatch[]
  user_corrected: boolean
  corrected_at: string | null
}

export interface StreamNameMatch {
  text: string
  team: string
}

// A stream the user removed from this channel (#1173). Undo restores it.
export interface RemovedStreamEntry {
  dispatcharr_stream_id: number
  stream_name: string | null
  source_group: string | null
  m3u_account_name: string | null
  removed_at: string | null
}

export interface ChannelStreamsResponse {
  streams: ChannelStreamEntry[]
  removed_streams?: RemovedStreamEntry[]
  stats_refreshed: boolean
  current_event: {
    title: string | null
    sub_title: string | null
    is_attached: boolean
    is_live: boolean
    start: string | null
    stop: string | null
    attach_at?: string | null
    detach_at?: string | null
  } | null
}

export async function getChannelStreams(channelId: number): Promise<ChannelStreamsResponse> {
  return api.get(`/channels/managed/${channelId}/streams`)
}

// Take one stream off one channel; later runs do not add it back (#1173).
export async function removeChannelStream(
  channelId: number,
  streamId: number,
): Promise<{ success: boolean; message: string }> {
  return api.delete(`/channels/managed/${channelId}/streams/${streamId}`)
}

export async function restoreChannelStream(
  channelId: number,
  streamId: number,
): Promise<{ success: boolean; message: string }> {
  return api.post(`/channels/managed/${channelId}/streams/${streamId}/restore`)
}
