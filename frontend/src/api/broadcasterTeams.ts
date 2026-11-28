import { api } from "./client"

/** #1172: which team(s) a channel belongs to, for feed identification. */
export interface BroadcasterTeam {
  id: number
  /** Compared with a matched stream's name, tvg-id and tvg-name. */
  match_text: string
  /** Teams as "provider:league:provider_team_id". */
  team_keys: string[]
  teams: { key: string; name: string | null }[]
}

export interface BroadcasterTeamWrite {
  match_text: string
  team_keys: string[]
}

export async function getBroadcasterTeams(): Promise<{
  broadcaster_teams: BroadcasterTeam[]
  total: number
}> {
  return api.get("/broadcaster-teams")
}

export async function createBroadcasterTeam(data: BroadcasterTeamWrite): Promise<BroadcasterTeam> {
  return api.post("/broadcaster-teams", data)
}

export async function updateBroadcasterTeam(
  id: number,
  data: BroadcasterTeamWrite,
): Promise<BroadcasterTeam> {
  return api.put(`/broadcaster-teams/${id}`, data)
}

export async function deleteBroadcasterTeam(id: number): Promise<void> {
  return api.delete(`/broadcaster-teams/${id}`)
}
