import { api } from "./client"

// Settings Types
export interface DispatcharrSettings {
  enabled: boolean
  url: string | null
  username: string | null
  password: string | null
  // Preferred credential (#817). Read back masked ("********") when set; on
  // update, omit to keep, send "" to remove, anything else to replace.
  api_key: string | null
  epg_id: number | null
  // null = all profiles (default), [] = no profiles, [1,2,...] = specific profiles
  // Can include wildcards: "{sport}", "{league}"
  default_channel_profile_ids: (number | string)[] | null
  // Default stream profile for event channels (overrideable per-group)
  default_stream_profile_id: number | null
  // Default channel group for event channels (overrideable per-league)
  default_channel_group_id: number | null
  // Channel group mode: 'static', 'sport', 'league', or custom pattern
  default_channel_group_mode: string | null
  // {exception_keyword} value for channels no keyword matched (null = empty)
  untagged_keyword_label: string | null
  // Dedicated output defaults for managed Team EPG channels.
  managed_team_channel_profile_ids: (number | string)[] | null
  managed_team_channel_group_id: number | null
  // false = team channels keep their own group; true = group with their league (#940)
  managed_team_channel_league_groups: boolean
  // true = exception keywords apply to managed team channels (#1289)
  managed_team_channel_exception_keywords: boolean
  // true = no event channel for a game of a team with a managed team channel (#1353)
  managed_team_channel_replaces_event_channel: boolean
  // Clean up ALL unused logos in Dispatcharr after generation
  cleanup_unused_logos: boolean
  // Refresh the Dispatcharr M3U account before a generation run and a group preview (#1120)
  refresh_m3u_before_generation: boolean
}

export interface LifecycleSettings {
  channel_create_timing: string
  channel_delete_timing: string
  channel_pre_buffer_minutes: number
  channel_post_buffer_minutes: number
  channel_create_postponed: boolean
  channel_range_start: number
  channel_range_end: number | null
}

export type ManagedTeamChannelLifecycle = "persistent" | "in_season" | "game_days"

export interface ManagedTeamChannelSettings {
  range_start: number
  range_end: number | null
  priority_ids: number[]
  lifecycle: ManagedTeamChannelLifecycle
}

export type ManagedTeamChannelSettingsUpdate = Partial<ManagedTeamChannelSettings>

export interface SchedulerSettings {
  enabled: boolean
  interval_minutes: number
  // Scheduled channel reset (for Jellyfin logo cache issues)
  channel_reset_enabled: boolean
  channel_reset_cron: string | null
  // Source discovery (#997)
  // the scan runs once a day at a fixed hour; the mode is the on/off switch (#1027)
  source_discovery_mode: "off" | "suggest"
  // (#997) a group with more streams is suggested, never added automatically
  source_discovery_auto_max_streams: number
  // (#1058) source lifecycle rules: days idle before a discovered source is
  // switched off, days gone before a switched-off one is removed, days a
  // hand-made source's group may be missing before it is deleted (0 = never)
  source_idle_days: number
  source_gone_days: number
  source_missing_delete_days: number
}

export interface SchedulerSettingsUpdate {
  enabled?: boolean
  interval_minutes?: number
  channel_reset_enabled?: boolean
  channel_reset_cron?: string | null
  source_discovery_mode?: "off" | "suggest"
  source_discovery_auto_max_streams?: number
  source_idle_days?: number
  source_gone_days?: number
  source_missing_delete_days?: number
}

export interface EPGSettings {
  team_schedule_days_ahead: number
  event_match_days_ahead: number
  epg_output_days_ahead: number
  epg_lookback_hours: number
  epg_timezone: string
  epg_output_path: string
  include_final_events: boolean
  midnight_crossover_mode: string
  cron_expression: string
  epg_xtream_fallback_enabled: boolean
  epg_xtream_cache_hours: number
  epg_channel_source_enabled: boolean
  epg_channel_source_groups: number[]
  stream_profile_overrides: StreamProfileOverride[]
  epg_stream_pre_buffer_minutes: number
  epg_stream_post_buffer_minutes: number
  tennis_majors_only: boolean
  /** Game-thumbs base URL prefixed onto relative art paths in templates (z02s). */
  art_base_url: string
}

export interface StreamProfileOverride {
  target_type: "dispatcharr_channel_group"
  target_id: number
  stream_profile_id: number
}

// Note: team_schedule_days_ahead default is 30 (for Team EPG)
// Note: event_match_days_ahead default is 3 (for Event Groups)

// Dynamic dict - sports are defined in backend DurationSettings dataclass
// No need to duplicate field definitions here
export type DurationSettings = Record<string, number>

export interface ReconciliationSettings {
  reconcile_on_epg_generation: boolean
  reconcile_on_startup: boolean
  auto_fix_orphan_teamarr: boolean
  auto_fix_orphan_dispatcharr: boolean
  auto_fix_duplicates: boolean
  default_duplicate_event_handling: string
  channel_history_retention_days: number
  run_detail_retention_days: number
  run_history_retention_days: number
}

export interface DisplaySettings {
  time_format: string
  sport_naming: "us" | "international"
  matchup_order: "auto" | "away_first" | "home_first"
  show_timezone: boolean
  channel_id_format: string
  xmltv_generator_name: string
  xmltv_generator_url: string
  tsdb_api_key: string | null  // Optional TheSportsDB premium API key
  getting_started_dismissed: boolean  // Dashboard checklist closed (#818)
}

export interface TSDBKeyValidationResult {
  valid: boolean
  message: string
}

export async function validateTSDBKey(apiKey: string): Promise<TSDBKeyValidationResult> {
  return api.post("/settings/tsdb/validate-key", { api_key: apiKey })
}

export async function getManagedTeamChannelSettings(): Promise<ManagedTeamChannelSettings> {
  return api.get("/settings/managed-team-channels")
}

export async function updateManagedTeamChannelSettings(
  data: ManagedTeamChannelSettingsUpdate,
): Promise<ManagedTeamChannelSettings> {
  return api.put("/settings/managed-team-channels", data)
}

export interface TeamFilterEntry {
  provider: string
  team_id: string
  league: string
  name?: string | null
}

export interface TeamFilterSettings {
  enabled: boolean
  include_teams: TeamFilterEntry[] | null
  exclude_teams: TeamFilterEntry[] | null
  mode: "include" | "exclude"
  bypass_filter_for_playoffs: boolean
}

export interface TeamFilterSettingsUpdate {
  enabled?: boolean
  include_teams?: TeamFilterEntry[] | null
  exclude_teams?: TeamFilterEntry[] | null
  mode?: "include" | "exclude"
  clear_include_teams?: boolean
  clear_exclude_teams?: boolean
  bypass_filter_for_playoffs?: boolean
}

export type ChannelStabilityMode = "compact" | "gap" | "strict"

export interface ChannelNumberingSettings {
  /** Always "auto" since v88 — manual mode was replaced by pinned blocks (#333). */
  global_channel_mode: "auto" | "manual"
  /** Legacy manual-mode starts; migrated to pinned blocks in v88, no longer read. */
  league_channel_starts: Record<string, number>
  global_consolidation_mode: "consolidate" | "separate"
  channel_stability_mode: ChannelStabilityMode
  channel_gap_size: number
  /** What leads the order inside a block (#934). */
  channel_order_mode: "sport_league" | "start_time"
  /** Keyword channels numbered as decimals of their main channel (#1290). */
  keyword_sub_channels_event: boolean
  keyword_sub_channels_team: boolean
  channel_daily_reset_enabled: boolean
  channel_daily_reset_time: string
  // One-shot re-grid armed for the next generation (read-only; set via relayout endpoint)
  force_channel_relayout_pending: boolean
}

export interface ChannelNumberingSettingsUpdate {
  global_channel_mode?: "auto" | "manual"
  league_channel_starts?: Record<string, number>
  global_consolidation_mode?: "consolidate" | "separate"
  channel_stability_mode?: ChannelStabilityMode
  channel_gap_size?: number
  channel_order_mode?: "sport_league" | "start_time"
  keyword_sub_channels_event?: boolean
  keyword_sub_channels_team?: boolean
  channel_daily_reset_enabled?: boolean
  channel_daily_reset_time?: string
}

export interface StreamOrderingRule {
  type: "m3u" | "group" | "regex" | "stream_type" | "team_feed" | "not_team_feed" | "epg_match" | "dispatcharr_group" | "dispatcharr_channel" | "home_feed" | "away_feed" | "stats_metric" | "catch_all"
  value: string
  priority: number  // 1-99, lower = higher priority (orders 'priority'-mode rules / sets band)
  mode: "priority" | "score"  // 'priority' = hard first-match band; 'score' = additive
  points: number  // signed; summed across matched 'score' rules (ignored for 'priority')
  // #539 "Only when": "" (always) | "no_local_broadcast" | "season:preseason|regular|postseason".
  // The rule matches only while the channel's game meets it; unknown never does.
  condition?: string
}

export interface StreamOrderingSettings {
  rules: StreamOrderingRule[]
  /** #1187: keep a live channel's #1 stream fixed against scheduled runs (#232 pin). */
  pin_top_stream_while_live: boolean
  /** #1170: most streams kept on one channel after ordering; 0 = unlimited. */
  max_streams_per_channel: number
  /** #1321: false = Teamarr keeps the order Dispatcharr holds and only adds and removes streams. */
  stream_ordering_enabled: boolean
  keep_unmanaged_streams: boolean
}

export interface StreamOrderingSettingsUpdate {
  rules: StreamOrderingRule[]
  /** Omit to leave the live-pin setting unchanged. */
  pin_top_stream_while_live?: boolean
  /** Omit to leave the stream limit unchanged; 0 = unlimited. */
  max_streams_per_channel?: number
  /** Omit to leave the ordering switch unchanged. */
  stream_ordering_enabled?: boolean
  keep_unmanaged_streams?: boolean
}

export interface StreamOrderingScope {
  id: number
  name: string
  sports: string[]
  leagues: string[]
  rules: StreamOrderingRule[]
  use_global_scoring: boolean
  use_global_priority: boolean
}

export interface StreamOrderingScopeUpdate {
  name: string
  sports: string[]
  leagues: string[]
  rules: StreamOrderingRule[]
  use_global_scoring: boolean
  use_global_priority: boolean
}

export interface ManagedTeamStreamOrderingScope {
  name: string
  rules: StreamOrderingRule[]
  use_global_scoring: boolean
  use_global_priority: boolean
  has_managed_channels: boolean
}

export interface ManagedTeamStreamOrderingScopeUpdate {
  rules: StreamOrderingRule[]
  use_global_scoring: boolean
  use_global_priority: boolean
}

export interface UpdateCheckSettings {
  enabled: boolean
  notify_stable: boolean
  notify_dev: boolean
  github_owner: string
  github_repo: string
  dev_branch: string
  auto_detect_branch: boolean
}

export interface UpdateCheckSettingsUpdate {
  enabled?: boolean
  notify_stable?: boolean
  notify_dev?: boolean
  github_owner?: string
  github_repo?: string
  dev_branch?: string
  auto_detect_branch?: boolean
}

export interface UpdateInfo {
  current_version: string
  latest_version: string | null
  update_available: boolean
  checked_at: string
  build_type: "stable" | "dev" | "unknown"
  download_url: string | null
  latest_stable: string | null
  latest_dev: string | null
  latest_date: string | null  // ISO timestamp of when latest version was released
}

/** A picked M3U group or stream; `name` is a display snapshot. */
export interface KeywordSourceRef {
  id: number
  name: string | null
}

/** Match sources beyond stream-name terms (#893). Patterns use Python regex syntax. */
export interface KeywordMatchSources {
  m3u_group_pattern: string | null
  m3u_groups: KeywordSourceRef[]
  stream_pattern: string | null
  streams: KeywordSourceRef[]
  event_group_ids: number[]
}

export interface ExceptionKeyword extends KeywordMatchSources {
  id: number
  label: string
  match_terms: string
  match_term_list: string[]
  behavior: "consolidate" | "separate" | "ignore"
  // On a managed team channel (#1347); "same" follows `behavior`
  team_behavior: "same" | "ignore" | "main" | "channel"
  enabled: boolean
  created_at: string | null
  // Precedence among keywords matching one stream (#931); null = never ordered
  sort_order: number | null
}

export interface ExceptionKeywordListResponse {
  keywords: ExceptionKeyword[]
  total: number
}

export interface FeedSeparationSettings {
  enabled: boolean
  // Sport codes the split applies to; [] = every sport (#732)
  sports: string[]
  home_terms: string[]
  away_terms: string[]
  detect_team_names: boolean
  label_style: "team_name" | "short_name" | "home_away"
  // (#828) Streams with no home/away label on a game that has separated feeds
  unlabeled_streams: "separate" | "ignore"
}

export interface FeedSeparationSettingsUpdate {
  enabled?: boolean
  sports?: string[]
  home_terms?: string[]
  away_terms?: string[]
  detect_team_names?: boolean
  label_style?: "team_name" | "short_name" | "home_away"
  unlabeled_streams?: "separate" | "ignore"
}

// One Emby/Jellyfin server target (#471). Secrets round-trip masked
// ("********") for untouched rows; the backend merges stored values back.
export interface MediaServerEntry {
  name: string
  url: string | null
  username: string | null
  password: string | null
  api_key: string | null
}

export interface EmbySettings {
  enabled: boolean
  // Full-replace on update: send the complete list
  servers: MediaServerEntry[]
}

export interface EmbyTestResponse {
  success: boolean
  server_name?: string | null
  server_version?: string | null
  error?: string | null
}

export interface JellyfinSettings {
  enabled: boolean
  servers: MediaServerEntry[]
}

export interface JellyfinTestResponse {
  success: boolean
  server_name?: string | null
  server_version?: string | null
  error?: string | null
}

export interface ChannelsDVRServer {
  name: string
  url: string | null
  source_name: string | null
  lineup_id: string | null
}

export interface ChannelsDVRSettings {
  enabled: boolean
  // Full-replace on update: send the complete list
  servers: ChannelsDVRServer[]
}

export interface ChannelsDVRTestResponse {
  success: boolean
  server_version?: string | null
  source_name?: string | null
  error?: string | null
}

export interface ProxySettings {
  enabled: boolean
  url: string | null
  user_agent: string | null
  excluded_providers: string[]
}

export interface ChannelsDVRSourcesResponse {
  success: boolean
  sources: string[]
  error?: string | null
}

export interface ChannelsDVRLineup {
  id: string
  name: string
}

export interface ChannelsDVRLineupsResponse {
  success: boolean
  lineups: ChannelsDVRLineup[]
  error?: string | null
}

// One Plex Media Server target. Token round-trips masked ("********") for
// untouched rows; the backend merges the stored value back.
export interface PlexServer {
  name: string
  url: string | null
  token: string | null
  dvr_id: string | null
  device_key: string | null
  channel_profile_id: number | string | null
}

export interface PlexSettings {
  enabled: boolean
  // Full-replace on update: send the complete list
  servers: PlexServer[]
}

export interface PlexTestResponse {
  success: boolean
  dvr_count?: number | null
  error?: string | null
}

export interface PlexDevice {
  key: string
  device_id: string | null
  uri: string | null
  profile_hint: string | null
  channel_count: number
}

export interface PlexDvr {
  key: string
  lineup_title: string | null
  devices: PlexDevice[]
}

export interface PlexDvrsResponse {
  success: boolean
  dvrs: PlexDvr[]
  error?: string | null
}

// One Silo server target (#1396). The API key round-trips masked
// ("********") for untouched rows; the backend merges the stored value back.
export interface SiloServer {
  name: string
  url: string | null
  api_key: string | null
  source_id: string | null
  guide_source_id: string | null
}

export interface SiloSettings {
  enabled: boolean
  // Full-replace on update: send the complete list
  servers: SiloServer[]
}

export interface SiloTestResponse {
  success: boolean
  // false when the key may only refresh: the two IDs could not be read
  ids_checked: boolean
  source_name?: string | null
  guide_source_name?: string | null
  error?: string | null
}

export interface AllSettings {
  dispatcharr: DispatcharrSettings
  lifecycle: LifecycleSettings
  scheduler: SchedulerSettings
  epg: EPGSettings
  durations: DurationSettings
  reconciliation: ReconciliationSettings
  display?: DisplaySettings
  team_filter?: TeamFilterSettings
  channel_numbering?: ChannelNumberingSettings
  stream_ordering?: StreamOrderingSettings
  update_check?: UpdateCheckSettings
  feed_separation?: FeedSeparationSettings
  emby?: EmbySettings
  jellyfin?: JellyfinSettings
  channelsdvr?: ChannelsDVRSettings
  plex?: PlexSettings
  silo?: SiloSettings
  proxy?: ProxySettings
  epg_generation_counter: number
  schema_version: number
  // UI timezone info (read-only, from environment or fallback to epg_timezone)
  ui_timezone: string
  ui_timezone_source: "env" | "epg"
}

export interface ConnectionTestResponse {
  success: boolean
  url: string | null
  username: string | null
  version: string | null
  account_count: number | null
  group_count: number | null
  channel_count: number | null
  error: string | null
  // "api_key" | "password": which credential the test used
  auth_method: string | null
}

export interface SchedulerStatus {
  running: boolean
  cron_expression: string | null
  last_run: string | null
  next_run: string | null
}

// Note: cron_description is handled on frontend via cronstrue library

export interface DispatcharrStatus {
  configured: boolean
  connected: boolean
  error?: string  // Present when configured but connection failed
}

export interface EPGSource {
  id: number
  name: string
  source_type: string
  status: string
}

export interface EPGSourcesResponse {
  success: boolean
  sources: EPGSource[]
  error?: string
}

// API Functions
export async function getSettings(): Promise<AllSettings> {
  return api.get("/settings")
}

export async function getDispatcharrSettings(): Promise<DispatcharrSettings> {
  return api.get("/settings/dispatcharr")
}

export async function updateDispatcharrSettings(
  data: Partial<DispatcharrSettings>
): Promise<DispatcharrSettings> {
  return api.put("/settings/dispatcharr", data)
}

export async function testDispatcharrConnection(data?: {
  url?: string
  username?: string
  password?: string
  api_key?: string
}): Promise<ConnectionTestResponse> {
  return api.post("/dispatcharr/test", data || {})
}

export interface ApiKeyAdoptResponse {
  success: boolean
  // true = a new key was generated (the account had none); false = adopted the existing one
  created: boolean
  error: string | null
}

// Switch the saved connection to an API key: adopts the account's existing
// key, generates one only when there is none (#817).
export async function adoptDispatcharrApiKey(): Promise<ApiKeyAdoptResponse> {
  return api.post("/dispatcharr/api-key/adopt", {})
}

export async function getDispatcharrStatus(): Promise<DispatcharrStatus> {
  return api.get("/dispatcharr/status")
}

export async function getDispatcharrEPGSources(): Promise<EPGSourcesResponse> {
  return api.get("/dispatcharr/epg-sources")
}

export async function getLifecycleSettings(): Promise<LifecycleSettings> {
  return api.get("/settings/lifecycle")
}

export async function updateLifecycleSettings(
  data: LifecycleSettings
): Promise<LifecycleSettings> {
  return api.put("/settings/lifecycle", data)
}

export async function getSchedulerSettings(): Promise<SchedulerSettings> {
  return api.get("/settings/scheduler")
}

export async function updateSchedulerSettings(
  data: SchedulerSettingsUpdate
): Promise<SchedulerSettings> {
  return api.put("/settings/scheduler", data)
}

export async function getSchedulerStatus(): Promise<SchedulerStatus> {
  return api.get("/scheduler/status")
}

export async function getEPGSettings(): Promise<EPGSettings> {
  return api.get("/settings/epg")
}

export async function updateEPGSettings(data: EPGSettings): Promise<EPGSettings> {
  return api.put("/settings/epg", data)
}

export async function getDurationSettings(): Promise<DurationSettings> {
  return api.get("/settings/durations")
}

export async function updateDurationSettings(
  data: DurationSettings
): Promise<DurationSettings> {
  return api.put("/settings/durations", data)
}

export async function getReconciliationSettings(): Promise<ReconciliationSettings> {
  return api.get("/settings/reconciliation")
}

export async function updateReconciliationSettings(
  data: ReconciliationSettings
): Promise<ReconciliationSettings> {
  return api.put("/settings/reconciliation", data)
}

export async function getDisplaySettings(): Promise<DisplaySettings> {
  return api.get("/settings/display")
}

export async function updateDisplaySettings(
  data: DisplaySettings
): Promise<DisplaySettings> {
  return api.put("/settings/display", data)
}

// Team Filter Settings API
export async function getTeamFilterSettings(): Promise<TeamFilterSettings> {
  return api.get("/settings/team-filter")
}

export async function updateTeamFilterSettings(
  data: TeamFilterSettingsUpdate
): Promise<TeamFilterSettings> {
  return api.put("/settings/team-filter", data)
}

// Exception Keywords API
export async function getExceptionKeywords(
  includeDisabled: boolean = false
): Promise<ExceptionKeywordListResponse> {
  return api.get(`/keywords?include_disabled=${includeDisabled}`)
}

export async function createExceptionKeyword(data: {
  label: string
  match_terms: string
  behavior: string
  enabled?: boolean
} & Partial<KeywordMatchSources>): Promise<ExceptionKeyword> {
  return api.post("/keywords", data)
}

export async function updateExceptionKeyword(
  id: number,
  data: Partial<{
    label: string
    match_terms: string
    behavior: string
    team_behavior: string
    enabled: boolean
  } & KeywordMatchSources>
): Promise<ExceptionKeyword> {
  return api.put(`/keywords/${id}`, data)
}

export async function deleteExceptionKeyword(id: number): Promise<void> {
  return api.delete(`/keywords/${id}`)
}

/** Set keyword precedence: the first id wins when several match one stream (#931). */
export async function reorderExceptionKeywords(
  keywordIds: number[]
): Promise<ExceptionKeywordListResponse> {
  return api.put("/keywords/order", { keyword_ids: keywordIds })
}

// Channel Numbering Settings API
export async function getChannelNumberingSettings(): Promise<ChannelNumberingSettings> {
  return api.get("/settings/channel-numbering")
}

export async function updateChannelNumberingSettings(
  data: ChannelNumberingSettingsUpdate
): Promise<ChannelNumberingSettings> {
  return api.put("/settings/channel-numbering", data)
}

// Arm a one-shot full re-grid for the next generation (gap/strict modes only).
export async function requestChannelRelayout(): Promise<ChannelNumberingSettings> {
  return api.post("/settings/channel-numbering/relayout", {})
}

// Stream Ordering Settings API
export async function getStreamOrderingSettings(): Promise<StreamOrderingSettings> {
  return api.get("/settings/stream-ordering")
}

export async function updateStreamOrderingSettings(
  data: StreamOrderingSettingsUpdate
): Promise<StreamOrderingSettings> {
  return api.put("/settings/stream-ordering", data)
}

export interface ApplyStreamOrderingResult {
  channels_reordered: number
  streams_reordered: number
  windows_synced: number
  order_drift_synced: number
  stats_refreshed: number
}

/** Re-sort every managed channel's streams now, without a generation run (#576). */
export async function applyStreamOrdering(): Promise<ApplyStreamOrderingResult> {
  return api.post("/settings/stream-ordering/apply", {})
}

export async function getStreamOrderingScopes(): Promise<StreamOrderingScope[]> {
  return api.get("/settings/stream-ordering/scopes")
}

export async function getStreamOrderingScope(id: number): Promise<StreamOrderingScope> {
  return api.get(`/settings/stream-ordering/scopes/${id}`)
}

export async function createStreamOrderingScope(
  data: StreamOrderingScopeUpdate,
): Promise<StreamOrderingScope> {
  return api.post("/settings/stream-ordering/scopes", data)
}

export async function updateStreamOrderingScope(
  id: number,
  data: StreamOrderingScopeUpdate,
): Promise<StreamOrderingScope> {
  return api.put(`/settings/stream-ordering/scopes/${id}`, data)
}

export async function deleteStreamOrderingScope(id: number): Promise<void> {
  return api.delete(`/settings/stream-ordering/scopes/${id}`)
}

export async function getManagedTeamStreamOrderingScope(): Promise<ManagedTeamStreamOrderingScope> {
  return api.get("/settings/stream-ordering/managed-team-scope")
}

export async function updateManagedTeamStreamOrderingScope(
  data: ManagedTeamStreamOrderingScopeUpdate,
): Promise<ManagedTeamStreamOrderingScope> {
  return api.put("/settings/stream-ordering/managed-team-scope", data)
}

// Update Check Settings API
export async function getUpdateCheckSettings(): Promise<UpdateCheckSettings> {
  return api.get("/settings/update-check")
}

export async function updateUpdateCheckSettings(
  data: UpdateCheckSettingsUpdate
): Promise<UpdateCheckSettings> {
  return api.put("/settings/update-check", data)
}

// Check for updates
export async function checkForUpdates(force: boolean = false): Promise<UpdateInfo> {
  return api.get(`/updates/check?force=${force}`)
}

// Feed Separation Settings API
export async function getFeedSeparationSettings(): Promise<FeedSeparationSettings> {
  return api.get("/settings/feed-separation")
}

export async function updateFeedSeparationSettings(
  data: FeedSeparationSettingsUpdate
): Promise<FeedSeparationSettings> {
  return api.put("/settings/feed-separation", data)
}

// Per-League Subscription Config Types
export interface SubscriptionLeagueConfig {
  league_code: string
  channel_profile_ids: (number | string)[] | null
  channel_group_id: number | null
  channel_group_mode: string | null
  matchup_order: string | null // "auto" | "away_first" | "home_first"; null = global setting
  included_divisions: string[] | null // #811: null = every division ESPN files under the league
  feed_separation_enabled: boolean | null // #862: null = global setting
  // #881: true = always include this league's playoff/All-Star games,
  // false = leave them to the team filter, null = source then global setting
  bypass_filter_for_playoffs: boolean | null
  // #1416: with the bypass true, only the league's playoff tournament (CFP,
  // March Madness) skips the team filter. False where there is none.
  bypass_playoff_tournament_only: boolean
  // #851: "same_day" | "before_event"; null = global create timing. The buffer
  // is kept for "before_event" only; null there = the global pre-event buffer.
  channel_create_timing: string | null
  channel_pre_buffer_minutes: number | null
}

export interface LeagueDivision {
  key: string
  label: string
}

export interface LeagueDivisionsResponse {
  divisions: Record<string, LeagueDivision[]>
}

export interface LeagueConfigListResponse {
  configs: SubscriptionLeagueConfig[]
  total: number
}

// Per-League Subscription Config API
export async function getLeagueConfigs(): Promise<LeagueConfigListResponse> {
  return api.get("/league-configs")
}

export async function upsertLeagueConfig(
  leagueCode: string,
  data: {
    channel_profile_ids?: (number | string)[] | null
    channel_group_id?: number | null
    channel_group_mode?: string | null
    matchup_order?: string | null
    included_divisions?: string[] | null
    feed_separation_enabled?: boolean | null
    bypass_filter_for_playoffs?: boolean | null
    bypass_playoff_tournament_only?: boolean
    channel_create_timing?: string | null
    channel_pre_buffer_minutes?: number | null
  }
): Promise<SubscriptionLeagueConfig> {
  return api.put(`/league-configs/${encodeURIComponent(leagueCode)}`, data)
}

// Leagues whose ingest can be narrowed by division, and their divisions (#811)
export async function getLeagueDivisions(): Promise<LeagueDivisionsResponse> {
  return api.get("/league-divisions")
}

export async function deleteLeagueConfig(leagueCode: string): Promise<void> {
  return api.delete(`/league-configs/${encodeURIComponent(leagueCode)}`)
}

// Emby Settings API
export async function getEmbySettings(): Promise<EmbySettings> {
  return api.get("/settings/emby")
}

export async function updateEmbySettings(data: Partial<EmbySettings>): Promise<EmbySettings> {
  return api.put("/settings/emby", data)
}

export async function testEmbyConnection(data?: { url?: string; username?: string; password?: string; api_key?: string }): Promise<EmbyTestResponse> {
  return api.post("/emby/test", data || {})
}

// Jellyfin Settings API
export async function getJellyfinSettings(): Promise<JellyfinSettings> {
  return api.get("/settings/jellyfin")
}

export async function updateJellyfinSettings(data: Partial<JellyfinSettings>): Promise<JellyfinSettings> {
  return api.put("/settings/jellyfin", data)
}

export async function testJellyfinConnection(data?: { url?: string; username?: string; password?: string; api_key?: string }): Promise<JellyfinTestResponse> {
  return api.post("/jellyfin/test", data || {})
}

// Channels DVR Settings API
export async function getChannelsDVRSettings(): Promise<ChannelsDVRSettings> {
  return api.get("/settings/channelsdvr")
}

export async function updateChannelsDVRSettings(data: Partial<ChannelsDVRSettings>): Promise<ChannelsDVRSettings> {
  return api.put("/settings/channelsdvr", data)
}

export async function testChannelsDVRConnection(data?: { url?: string; source_name?: string }): Promise<ChannelsDVRTestResponse> {
  return api.post("/channelsdvr/test", data || {})
}

export async function getChannelsDVRSources(url?: string): Promise<ChannelsDVRSourcesResponse> {
  const qs = url ? `?url=${encodeURIComponent(url)}` : ""
  return api.get(`/channelsdvr/sources${qs}`)
}

export async function getChannelsDVRLineups(url?: string): Promise<ChannelsDVRLineupsResponse> {
  const qs = url ? `?url=${encodeURIComponent(url)}` : ""
  return api.get(`/channelsdvr/lineups${qs}`)
}

// Plex Settings API
export async function getPlexSettings(): Promise<PlexSettings> {
  return api.get("/settings/plex")
}

export async function updatePlexSettings(data: Partial<PlexSettings>): Promise<PlexSettings> {
  return api.put("/settings/plex", data)
}

export async function testPlexConnection(data?: { url?: string; token?: string }): Promise<PlexTestResponse> {
  return api.post("/plex/test", data || {})
}

export async function getPlexDvrs(url?: string, token?: string): Promise<PlexDvrsResponse> {
  return api.post("/plex/dvrs", { url, token })
}

// Silo Settings API
export async function getSiloSettings(): Promise<SiloSettings> {
  return api.get("/settings/silo")
}

export async function updateSiloSettings(data: Partial<SiloSettings>): Promise<SiloSettings> {
  return api.put("/settings/silo", data)
}

export async function testSiloConnection(data?: {
  url?: string
  api_key?: string
  source_id?: string
  guide_source_id?: string
}): Promise<SiloTestResponse> {
  return api.post("/silo/test", data || {})
}

// Provider Proxy Settings API
export async function getProxySettings(): Promise<ProxySettings> {
  return api.get("/settings/proxy")
}

export async function updateProxySettings(data: Partial<ProxySettings>): Promise<ProxySettings> {
  return api.put("/settings/proxy", data)
}

export async function getProxyProviders(): Promise<string[]> {
  return api.get("/settings/proxy/providers")
}
