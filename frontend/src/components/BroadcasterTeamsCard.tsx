import { useState } from "react"
import { toast } from "sonner"
import { Plus, Trash2 } from "lucide-react"

import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { TeamMultiSelect } from "@/components/StreamOrderingManager"
import {
  useBroadcasterTeams,
  useCreateBroadcasterTeam,
  useDeleteBroadcasterTeam,
  useUpdateBroadcasterTeam,
} from "@/hooks/useBroadcasterTeams"
import type { BroadcasterTeam } from "@/api/broadcasterTeams"

/** The server's reason when a save is refused, else a plain fallback. */
function reason(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback
}

function teamNames(row: BroadcasterTeam): string {
  return row.teams.map((team) => team.name ?? team.key).join(", ")
}

/**
 * Broadcaster teams (#1172): tell Teamarr which team a channel belongs to.
 *
 * A regional network matched to a game through the guide often gives feed
 * identification nothing to read — its name is the channel name and the
 * provider's broadcast list leaves it out. One row here settles it.
 */
export function BroadcasterTeamsCard() {
  const { data, isLoading } = useBroadcasterTeams()
  const createRow = useCreateBroadcasterTeam()
  const updateRow = useUpdateBroadcasterTeam()
  const deleteRow = useDeleteBroadcasterTeam()

  const [text, setText] = useState("")
  const [teams, setTeams] = useState<string[]>([])

  const rows = data?.broadcaster_teams ?? []

  const add = async () => {
    try {
      await createRow.mutateAsync({ match_text: text, team_keys: teams })
      setText("")
      setTeams([])
      toast.success("Broadcaster team added")
    } catch (error) {
      toast.error(reason(error, "Could not add the broadcaster team"))
    }
  }

  const changeTeams = async (row: BroadcasterTeam, team_keys: string[]) => {
    // A row with no team says nothing; removing the row is the way to clear it.
    if (team_keys.length === 0) {
      toast.error("A row needs at least one team. Use the bin to remove the row.")
      return
    }
    try {
      await updateRow.mutateAsync({ id: row.id, match_text: row.match_text, team_keys })
    } catch (error) {
      toast.error(reason(error, "Could not update the broadcaster team"))
    }
  }

  const remove = async (row: BroadcasterTeam) => {
    if (!confirm(`Remove "${row.match_text}"?`)) return
    try {
      await deleteRow.mutateAsync(row.id)
    } catch (error) {
      toast.error(reason(error, "Could not remove the broadcaster team"))
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Broadcaster Teams</CardTitle>
        <CardDescription>
          Tell Teamarr which team a channel belongs to, for a team&apos;s own network whose name
          does not say so (a regional sports network, for example). When that channel is matched
          to one of the team&apos;s games it is marked as that team&apos;s home or away feed, so
          Team Feed, Home Feed and Away Feed ordering rules and Feed Separation apply to it. A
          row never decides which game a stream goes on, and does nothing in a game its team is
          not playing.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {isLoading ? (
          <p className="text-sm text-muted-foreground">Loading…</p>
        ) : rows.length === 0 ? (
          <p className="text-sm text-muted-foreground">No broadcaster teams yet.</p>
        ) : (
          <ul className="divide-y divide-border rounded-md border border-border">
            {rows.map((row) => (
              <li key={row.id} className="flex flex-col gap-2 p-2 sm:flex-row sm:items-center">
                <div className="min-w-0 sm:w-1/3">
                  <p className="truncate text-sm font-medium" title={row.match_text}>
                    {row.match_text}
                  </p>
                  <p className="truncate text-xs text-muted-foreground" title={teamNames(row)}>
                    {teamNames(row)}
                  </p>
                </div>
                <TeamMultiSelect
                  selected={row.team_keys}
                  onChange={(keys) => changeTeams(row, keys)}
                  noSelectionLabel="No teams selected"
                />
                <Button
                  variant="ghost"
                  size="icon"
                  onClick={() => remove(row)}
                  aria-label={`Remove ${row.match_text}`}
                  className="h-8 w-8 shrink-0 text-destructive hover:text-destructive"
                >
                  <Trash2 className="h-4 w-4" />
                </Button>
              </li>
            ))}
          </ul>
        )}

        <div className="flex flex-col gap-2 border-t pt-3 sm:flex-row sm:items-center">
          <Input
            value={text}
            onChange={(e) => setText(e.target.value)}
            placeholder="Channel name or tvg-id, e.g. Detroit SportsNet"
            aria-label="Channel text"
            className="sm:w-1/3"
          />
          <TeamMultiSelect selected={teams} onChange={setTeams} noSelectionLabel="Pick the team(s)" />
          <Button
            onClick={add}
            disabled={createRow.isPending || text.trim().length < 3 || teams.length === 0}
            className="shrink-0"
          >
            <Plus className="mr-1 h-4 w-4" />
            Add
          </Button>
        </div>
        <p className="text-xs text-muted-foreground">
          The text is looked for in the stream&apos;s name, tvg-id and tvg-name, ignoring case,
          punctuation and quality tags, so one row covers every way a provider writes the
          channel. Keep it specific: a text as short as &quot;Sports&quot; would match many
          channels. Changes apply on the next EPG generation.
        </p>
      </CardContent>
    </Card>
  )
}
