import { useState } from "react"
import { toast } from "sonner"
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card"
import { SaveButton as SaveButtonBase } from "@/components/ui/save-button"
import { Label } from "@/components/ui/label"
import { Input } from "@/components/ui/input"
import { Switch } from "@/components/ui/switch"
import { Select } from "@/components/ui/select"
import { ChannelProfileSelector } from "@/components/ChannelProfileSelector"
import { profileIdsToApi, apiToProfileIds } from "@/lib/channel-profile-ids"
import { StreamProfileSelector } from "@/components/StreamProfileSelector"
import {
  useSettings,
  useDispatcharrStatus,
  useUpdateDispatcharrSettings,
} from "@/hooks/useSettings"
import type { DispatcharrSettings } from "@/api/settings"
import { useChannelProfiles, useChannelGroups } from "@/hooks/useDispatcharr"
import type { ChannelGroup } from "@/api/dispatcharr"

/**
 * Dispatcharr Output — default channel profiles, stream profile, and channel
 * group (+ mode). Lifted out of the Settings Dispatcharr tab into the Channels
 * home (v2.7.0 IA); connection/credentials, EPG source, and logo cleanup (a
 * housekeeping behavior, not channel routing) stay in Settings → Dispatcharr.
 * Self-contained via its own hooks. cleanup_unused_logos is still round-tripped
 * in the save below so writing channel-output settings never resets it.
 *
 * SAFETY: the save replicates Settings' handleSaveDispatcharr exactly — it sends
 * the FULL Dispatcharr blob (url/username/epg_id loaded fresh from settings +
 * the profile/group/logo fields edited here) and only includes the password when
 * the user actually changed it. The PUT route maps an omitted profile/group field
 * to NULL, so the full-blob send is what prevents this card from wiping either the
 * credentials or the profile/group config. Do not narrow it to a partial payload.
 */
export function DispatcharrOutputSettings() {
  const { data: settings } = useSettings()
  const dispatcharrStatus = useDispatcharrStatus()
  const updateDispatcharr = useUpdateDispatcharrSettings()

  // Fetch channel profiles for conversion helpers
  const channelProfilesQuery = useChannelProfiles(
    dispatcharrStatus.data?.connected ?? false
  )

  // Always fetch the full group list (with from_m3u flag) so a saved M3U-sourced
  // group always has a matching <option> to bind to (teamarr-t6d). The
  // includeM3uGroups toggle filters the displayed list; the selected group is
  // always kept visible.
  const [includeM3uGroups, setIncludeM3uGroups] = useState(false)
  const channelGroupsQuery = useChannelGroups(
    false,
    dispatcharrStatus.data?.connected ?? false
  )

  const visibleChannelGroups = (
    all: ChannelGroup[],
    selectedId: number | null | undefined,
  ) => {
    if (includeM3uGroups) return all
    return all.filter((g) => !g.from_m3u || g.id === selectedId)
  }

  // Local form state — initialized from the FULL dispatcharr blob so the save
  // can round-trip every field (password intentionally blank: never edited here).
  const [dispatcharr, setDispatcharr] = useState<Partial<DispatcharrSettings>>({})
  const [selectedProfileIds, setSelectedProfileIds] = useState<(number | string)[]>([])
  const [managedTeamProfileIds, setManagedTeamProfileIds] = useState<(number | string)[]>([])

  // Sync the form from the server blob during render (React's "adjusting
  // state when a prop changes" pattern) — re-seeds on every settings refetch,
  // exactly like the previous effect, without the extra effect render pass.
  const [syncedSettings, setSyncedSettings] = useState<typeof settings>(undefined)
  if (settings && settings !== syncedSettings) {
    setSyncedSettings(settings)
    setDispatcharr({
      enabled: settings.dispatcharr.enabled,
      url: settings.dispatcharr.url,
      username: settings.dispatcharr.username,
      password: "", // Don't show masked password
      epg_id: settings.dispatcharr.epg_id,
      default_channel_profile_ids: settings.dispatcharr.default_channel_profile_ids,
      default_stream_profile_id: settings.dispatcharr.default_stream_profile_id,
      default_channel_group_id: settings.dispatcharr.default_channel_group_id,
      default_channel_group_mode: settings.dispatcharr.default_channel_group_mode,
      untagged_keyword_label: settings.dispatcharr.untagged_keyword_label,
      managed_team_channel_profile_ids: settings.dispatcharr.managed_team_channel_profile_ids,
      managed_team_channel_group_id: settings.dispatcharr.managed_team_channel_group_id,
      managed_team_channel_league_groups: settings.dispatcharr.managed_team_channel_league_groups,
      managed_team_channel_exception_keywords:
        settings.dispatcharr.managed_team_channel_exception_keywords,
      managed_team_channel_replaces_event_channel:
        settings.dispatcharr.managed_team_channel_replaces_event_channel,
      cleanup_unused_logos: settings.dispatcharr.cleanup_unused_logos,
    })
  }

  // Convert API profile IDs to display IDs when profiles are loaded
  const profilesData = channelProfilesQuery.data
  const [syncedProfiles, setSyncedProfiles] = useState<{
    profiles: typeof profilesData
    settings: typeof settings
  } | null>(null)
  if (
    profilesData &&
    settings &&
    (syncedProfiles?.profiles !== profilesData || syncedProfiles?.settings !== settings)
  ) {
    setSyncedProfiles({ profiles: profilesData, settings })
    const allProfileIds = profilesData.map((p) => p.id)
    setSelectedProfileIds(
      apiToProfileIds(settings.dispatcharr.default_channel_profile_ids, allProfileIds)
    )
    setManagedTeamProfileIds(
      apiToProfileIds(settings.dispatcharr.managed_team_channel_profile_ids, allProfileIds)
    )
  }

  const handleSave = async () => {
    try {
      // Convert selected profile IDs to API format
      // All selected → null (backend sends [0] sentinel to Dispatcharr)
      // None selected → [] (no profiles)
      // Some selected → those specific IDs
      const allProfileIds = channelProfilesQuery.data?.map((p) => p.id) ?? []
      const profileIdsToSave = profileIdsToApi(selectedProfileIds, allProfileIds)

      // Full-blob save (see component docstring). Only send password if changed.
      const data: Partial<DispatcharrSettings> = {
        enabled: dispatcharr.enabled,
        url: dispatcharr.url,
        username: dispatcharr.username,
        epg_id: dispatcharr.epg_id,
        default_channel_profile_ids: profileIdsToSave,
        default_stream_profile_id: dispatcharr.default_stream_profile_id,
        default_channel_group_id: dispatcharr.default_channel_group_id,
        default_channel_group_mode: dispatcharr.default_channel_group_mode,
        untagged_keyword_label: dispatcharr.untagged_keyword_label?.trim() || null,
        managed_team_channel_profile_ids: profileIdsToApi(managedTeamProfileIds, allProfileIds),
        managed_team_channel_group_id: dispatcharr.managed_team_channel_group_id,
        managed_team_channel_league_groups: dispatcharr.managed_team_channel_league_groups,
        managed_team_channel_exception_keywords:
          dispatcharr.managed_team_channel_exception_keywords,
        managed_team_channel_replaces_event_channel:
          dispatcharr.managed_team_channel_replaces_event_channel,
        cleanup_unused_logos: dispatcharr.cleanup_unused_logos,
      }
      if (dispatcharr.password) {
        data.password = dispatcharr.password
      }
      await updateDispatcharr.mutateAsync(data)
      toast.success("Dispatcharr output settings saved")
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save")
    }
  }

  const saveButton = (
    <SaveButtonBase onClick={handleSave} pending={updateDispatcharr.isPending} />
  )

  return (
    <div className="space-y-3">
      {/* Default Channel Profiles */}
      <Card>
        <CardHeader>
          <CardTitle>Default Channel Profiles</CardTitle>
          <CardDescription>Profiles assigned to new channels</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="space-y-2">
            <ChannelProfileSelector
              selectedIds={selectedProfileIds}
              onChange={setSelectedProfileIds}
              disabled={!dispatcharrStatus.data?.connected}
              allowKeywordWildcard
            />
            <p className="text-xs text-muted-foreground">
              These defaults apply to all groups unless overridden in individual group settings.
              Profile assignment is enforced on every EPG generation run.
            </p>
          </div>
          <div className="space-y-2">
            <Label className="text-sm font-medium">Event channels for these teams' games</Label>
            <Select
              value={dispatcharr.managed_team_channel_replaces_event_channel ? "skip" : "create"}
              onChange={(e) => setDispatcharr({
                ...dispatcharr,
                managed_team_channel_replaces_event_channel: e.target.value === "skip",
              })}
              className="w-64"
            >
              <option value="create">Create as usual</option>
              <option value="skip">Do not create</option>
            </Select>
            <p className="text-xs text-muted-foreground">
              {dispatcharr.managed_team_channel_replaces_event_channel
                ? "A game is on its team's channel only: no event channel is created when either team has a managed team channel, and an existing one is removed on the next run. The game's keyword channels go with it, so turn on exception keywords for team channels above to keep them."
                : "A game of a team with a managed team channel is on both the team channel and its league's event channel."}
            </p>
          </div>
          {saveButton}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Managed Team Channel Output</CardTitle>
          <CardDescription>Dedicated group and profiles for persistent Team EPG channels</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="space-y-2">
            <Label className="text-sm font-medium">Channel Profiles</Label>
            <ChannelProfileSelector
              selectedIds={managedTeamProfileIds}
              onChange={setManagedTeamProfileIds}
              disabled={!dispatcharrStatus.data?.connected}
            />
            <p className="text-xs text-muted-foreground">
              Separate from event channels. All profiles are used when no selection is made.
            </p>
          </div>
          <div className="space-y-2">
            <Label className="text-sm font-medium">Channel Group</Label>
            <Select
              value={dispatcharr.managed_team_channel_group_id?.toString() ?? ""}
              onChange={(e) => setDispatcharr({
                ...dispatcharr,
                managed_team_channel_group_id: e.target.value ? parseInt(e.target.value) : null,
              })}
              disabled={!dispatcharrStatus.data?.connected}
              className="w-64"
            >
              <option value="">None</option>
              {visibleChannelGroups(
                channelGroupsQuery.data ?? [],
                dispatcharr.managed_team_channel_group_id,
              ).map((g) => (
                <option key={g.id} value={g.id.toString()}>{g.name}</option>
              ))}
            </Select>
            <p className="text-xs text-muted-foreground">
              Managed team channels do not inherit the global event-channel group settings.
            </p>
          </div>
          <div className="space-y-2">
            <Label className="text-sm font-medium">Grouping</Label>
            <Select
              value={dispatcharr.managed_team_channel_league_groups ? "league" : "own"}
              onChange={(e) => setDispatcharr({
                ...dispatcharr,
                managed_team_channel_league_groups: e.target.value === "league",
              })}
              className="w-64"
            >
              <option value="own">Own group</option>
              <option value="league">Group with league</option>
            </Select>
            <p className="text-xs text-muted-foreground">
              {dispatcharr.managed_team_channel_league_groups
                ? "A team channel uses its league's channel group from Per-League Channel Config below, and the group above when that league has none."
                : "Every team channel goes in the group above. Per-league channel groups apply to event channels only."}
            </p>
          </div>
          <div className="space-y-2">
            <Label className="text-sm font-medium">Exception keywords</Label>
            <Select
              value={dispatcharr.managed_team_channel_exception_keywords ? "apply" : "off"}
              onChange={(e) => setDispatcharr({
                ...dispatcharr,
                managed_team_channel_exception_keywords: e.target.value === "apply",
              })}
              className="w-64"
            >
              <option value="off">Do not apply</option>
              <option value="apply">Apply to team channels</option>
            </Select>
            <p className="text-xs text-muted-foreground">
              {dispatcharr.managed_team_channel_exception_keywords
                ? "The Exception Keywords list applies to team channels. Ignore: the stream is not attached. Sub-Consolidate or Separate: it goes to a keyword channel for that team, such as \"Detroit Lions (Spanish)\", which exists while a keyword stream is attached for a game and keeps its number for the next one. A keyword can do something else on team channels: set Team Channels on its row in the Exception Keywords list. Recordings stay on the team's main channel."
                : "Every stream matched to a team's game is attached to its one channel, including streams an Ignore keyword drops from event channels."}
            </p>
          </div>
          {saveButton}
        </CardContent>
      </Card>

      {/* Default Stream Profile */}
      <Card>
        <CardHeader>
          <CardTitle>Default Stream Profile</CardTitle>
          <CardDescription>Processing profile for channel streams</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="space-y-2">
            <StreamProfileSelector
              value={dispatcharr.default_stream_profile_id ?? null}
              onChange={(id) => setDispatcharr({ ...dispatcharr, default_stream_profile_id: id })}
              disabled={!dispatcharrStatus.data?.connected}
              isGlobalDefault
            />
            <p className="text-xs text-muted-foreground">
              Stream profile defines how streams are processed (ffmpeg, VLC, proxy, etc).
              This default applies to all groups unless overridden.
            </p>
          </div>
          {saveButton}
        </CardContent>
      </Card>

      {/* Default Channel Group */}
      <Card>
        <CardHeader>
          <CardTitle>Default Channel Group</CardTitle>
          <CardDescription>Default group and mode for event channels</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="space-y-2">
            <Label className="text-sm font-medium">Channel Group</Label>
            <Select
              value={dispatcharr.default_channel_group_id?.toString() ?? ""}
              onChange={(e) => {
                const v = e.target.value
                setDispatcharr({
                  ...dispatcharr,
                  default_channel_group_id: v ? parseInt(v) : null,
                })
              }}
              disabled={!dispatcharrStatus.data?.connected}
              className="w-64"
            >
              <option value="">None</option>
              {visibleChannelGroups(
                channelGroupsQuery.data ?? [],
                dispatcharr.default_channel_group_id,
              ).map((g) => (
                <option key={g.id} value={g.id.toString()}>
                  {g.name}
                </option>
              ))}
            </Select>
            <p className="text-xs text-muted-foreground">
              Static group used when mode is "Static". Per-league overrides take priority.
            </p>
            <div className="flex items-center gap-2 pt-1">
              <Switch
                id="include-m3u-groups"
                checked={includeM3uGroups}
                onCheckedChange={setIncludeM3uGroups}
                disabled={!dispatcharrStatus.data?.connected}
              />
              <Label htmlFor="include-m3u-groups" className="text-xs font-normal cursor-pointer">
                Show M3U-sourced channel groups
              </Label>
            </div>
            <p className="text-xs text-muted-foreground">
              Off by default. Enable to assign groups that originated from an M3U
              account (e.g., a group you manually curated that's also tagged with an M3U source).
            </p>
          </div>

          <div className="space-y-2">
            <Label className="text-sm font-medium">Group Mode</Label>
            <Select
              value={
                dispatcharr.default_channel_group_mode &&
                !["static", "sport", "league"].includes(dispatcharr.default_channel_group_mode)
                  ? "custom"
                  : dispatcharr.default_channel_group_mode ?? "static"
              }
              onChange={(e) => {
                const v = e.target.value
                if (v === "custom") {
                  setDispatcharr({ ...dispatcharr, default_channel_group_mode: "{sport} | {league}" })
                } else {
                  setDispatcharr({ ...dispatcharr, default_channel_group_mode: v || "static" })
                }
              }}
              className="w-64"
            >
              <option value="static">Static (use selected group)</option>
              <option value="sport">Dynamic by Sport</option>
              <option value="league">Dynamic by League</option>
              <option value="custom">Custom pattern</option>
            </Select>
            <p className="text-xs text-muted-foreground">
              Static uses the group above. Dynamic modes auto-create groups named by sport or league.
              Custom lets you define a pattern with {"{sport}"}, {"{league}"}, {"{league_abbrev}"},{" "}
              {"{league_id}"}, {"{exception_keyword}"}, and for NCAA leagues {"{conference}"},{" "}
              {"{conference_abbrev}"} and {"{division}"} placeholders.
            </p>
          </div>

          {dispatcharr.default_channel_group_mode &&
            !["static", "sport", "league"].includes(dispatcharr.default_channel_group_mode) && (
            <div className="space-y-2">
              <Label className="text-sm font-medium">Custom Pattern</Label>
              <Input
                value={dispatcharr.default_channel_group_mode}
                onChange={(e) =>
                  setDispatcharr({ ...dispatcharr, default_channel_group_mode: e.target.value })
                }
                placeholder="{sport} | {league}"
                className="w-64"
              />
              <p className="text-xs text-muted-foreground">
                Use {"{sport}"}, {"{league}"}, {"{league_abbrev}"}, {"{league_id}"}, {"{conference}"},{" "}
                {"{conference_abbrev}"}, and{" "}
                {"{division}"} (the last three NCAA only) as placeholders. Example:{" "}
                "{"{sport}"} | {"{league}"}" creates groups like "Hockey | NHL";{" "}
                "{"{league}"} | {"{conference_abbrev}"}" buckets college football by "NCAAF | SEC"
                instead of the full conference name. {"{league_abbrev}"} is the league's short
                code in capitals ("NCAA Hockey" → "NCAAH") and {"{league_id}"} the same code as
                stored ("ncaah"). {"{exception_keyword}"} is the matched
                exception keyword ("Spanish: Rugby"). Add |upper, |lower or |title to any
                placeholder to change its case: "{"{sport|upper}"} | {"{league}"}" gives
                "HOCKEY | NHL" and "BASEBALL | MLB" instead of mixing "Hockey" with "NHL".
              </p>
            </div>
          )}

          <div className="space-y-2">
            <Label className="text-sm font-medium">Untagged label</Label>
            <Input
              value={dispatcharr.untagged_keyword_label ?? ""}
              onChange={(e) =>
                setDispatcharr({ ...dispatcharr, untagged_keyword_label: e.target.value })
              }
              placeholder="e.g. EN"
              className="w-64"
            />
            <p className="text-xs text-muted-foreground">
              What {"{exception_keyword}"} becomes on channels no exception keyword matched, in
              group and profile patterns and in channel name and logo templates. Leave empty for
              none: channels then fall back to the static group, and templates render it blank.
            </p>
          </div>

          {saveButton}
        </CardContent>
      </Card>
    </div>
  )
}
