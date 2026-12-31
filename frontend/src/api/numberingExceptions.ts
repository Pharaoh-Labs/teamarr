import { api } from "./client"

// Pinned channel-number blocks (#333). A block numbers a team / league / sport
// from a fixed start; a start belongs to one block, and rows may share a start
// only under the same group name. Everything unmatched numbers from the global
// channel range.

export type NumberingScope = "team" | "league" | "sport"

// Season condition on a block (#950): null = any season.
export type NumberingSeason = "preseason" | "regular" | "postseason"

// Keyword condition on a block (#1018): null = any channel. "main" = no keyword,
// "any" = any keyword channel, "driver" / "variant" = a race feed of that kind,
// "feed:<feed_key>" = one race feed, "label:<label>" = one exception keyword.
export type NumberingKeyword = string

// Channel kind condition on a block (#1224): null = all channels, "event" =
// event (game) channels only, "team" = managed team channels only.
export type NumberingChannelKind = "team" | "event"

export interface NumberingException {
  id: number
  scope: NumberingScope
  sport: string
  league_code: string | null
  team_name: string | null
  provider: string | null
  provider_team_id: string | null
  start: number
  end: number | null
  label: string | null
  sort_order: number
  enabled: boolean
  season_type: string | null
  segments: string[] | null
  keyword: NumberingKeyword | null
  channel_kind: NumberingChannelKind | null
  channel_group_id: number | null
  channel_group_mode: string | null
  display_name: string | null
  channel_count: number
}

export interface NumberingExceptionCreate {
  scope: NumberingScope
  start: number
  end?: number | null
  label?: string | null
  sport?: string | null
  league_code?: string | null
  provider?: string | null
  team_id?: string | null
  team_league?: string | null
  season_type?: string | null
  segments?: string[] | null
  keyword?: NumberingKeyword | null
  channel_kind?: NumberingChannelKind | null
  channel_group_mode?: string | null
}

export interface NumberingExceptionUpdate {
  start?: number
  end?: number | null
  clear_end?: boolean
  label?: string | null
  clear_label?: boolean
  enabled?: boolean
  // Replaced only when the matching set_* flag is true (null clears).
  season_type?: string | null
  set_season_type?: boolean
  segments?: string[] | null
  set_segments?: boolean
  keyword?: NumberingKeyword | null
  set_keyword?: boolean
  channel_kind?: NumberingChannelKind | null
  set_channel_kind?: boolean
  channel_group_id?: number | null
  channel_group_mode?: string | null
  set_channel_group?: boolean
}

export interface LanePreview {
  id: number | null // null = default range
  label: string
  start: number
  end: number | null
  channel_count: number
  first_number: number | null
  last_number: number | null
  spills_into_next: boolean
}

export async function getNumberingExceptions(): Promise<NumberingException[]> {
  return api.get("/numbering-exceptions")
}

export async function createNumberingException(
  data: NumberingExceptionCreate
): Promise<NumberingException> {
  return api.post("/numbering-exceptions", data)
}

export async function updateNumberingException(
  id: number,
  data: NumberingExceptionUpdate
): Promise<NumberingException> {
  return api.put(`/numbering-exceptions/${id}`, data)
}

export async function deleteNumberingException(id: number): Promise<{ success: boolean }> {
  return api.delete(`/numbering-exceptions/${id}`)
}

export async function getNumberingPreview(): Promise<LanePreview[]> {
  return api.get("/numbering-exceptions/preview")
}

// Postseason sub-choices (#1412): the leagues whose postseason is wider than
// the playoff, with what the two choices are called there, and general names
// for a team or sport block in such a league's sport.
export interface PostseasonChoiceNames {
  all: string
  playoff: string
}
export interface PostseasonChoices {
  leagues: Record<string, PostseasonChoiceNames>
  sports: Record<string, PostseasonChoiceNames>
}

export async function getPostseasonChoices(): Promise<PostseasonChoices> {
  return api.get("/numbering-exceptions/postseason-choices")
}

// Known segment codes by sport, e.g. { racing: ["fp1", ...], mma: [...] }.
export type SegmentCodes = Record<string, string[]>

export async function getSegmentCodes(): Promise<SegmentCodes> {
  return api.get("/numbering-exceptions/segment-codes")
}
