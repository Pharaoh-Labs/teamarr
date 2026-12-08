import { Fragment, useState } from "react"
import { toast } from "sonner"
import {
  Check,
  X,
  Pencil,
  Trash2,
  LoaderCircle,
  Plus,
  SlidersHorizontal,
  ChevronUp,
  ChevronDown,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Select } from "@/components/ui/select"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Table,
  TableHeader,
  TableBody,
  TableRow,
  TableHead,
  TableCell,
} from "@/components/ui/table"
import {
  useExceptionKeywords,
  useCreateExceptionKeyword,
  useDeleteExceptionKeyword,
  useChannelNumberingSettings,
  useSettings,
} from "@/hooks/useSettings"
import {
  updateExceptionKeyword,
  reorderExceptionKeywords,
  type KeywordMatchSources,
} from "@/api/settings"
import { KeywordSourcesEditor } from "@/components/KeywordSourcesEditor"
import { EMPTY_SOURCES, countSources } from "@/lib/keyword-sources"

// What each Team Channels choice does (#1347), shown as the select's hover text.
const TEAM_BEHAVIOR_HELP: Record<string, string> = {
  same: "Team channels do what this keyword's Behavior says.",
  channel: "The stream goes to a keyword channel for the team, such as \"Detroit Lions (Spanish)\".",
  main: "The stream stays on the team's main channel.",
  ignore: "The stream is not attached to any team channel.",
}

/**
 * Exception Keywords management — streams matching these terms get special
 * handling during consolidation. Lifted out of Settings into the Matching home
 * (v2.7.0 IA); self-contained via its own hooks. Only relevant (and shown) when
 * global consolidation is enabled, mirroring the original Settings gate.
 */
export function ExceptionKeywordsCard() {
  // include_disabled=true (#522): a keyword disabled via the API used to
  // vanish from this card entirely, leaving no way to re-enable it from the UI.
  const keywordsQuery = useExceptionKeywords(true)
  const createKeyword = useCreateExceptionKeyword()
  const deleteKeyword = useDeleteExceptionKeyword()
  const { data: channelNumbering } = useChannelNumberingSettings()
  // The team column (#1347) means something only while the list applies to
  // team channels at all (Dispatcharr Output → Managed Team Channel Output).
  const { data: settings } = useSettings()
  const teamColumn = !!settings?.dispatcharr.managed_team_channel_exception_keywords
  const columnCount = teamColumn ? 7 : 6

  const [newKeyword, setNewKeyword] = useState({ label: "", match_terms: "", behavior: "consolidate" })
  const [editingKeyword, setEditingKeyword] = useState<{ id: number; label: string; match_terms: string } | null>(null)
  // Which keyword's match-sources editor is open; "new" = the add row (#893)
  const [sourcesFor, setSourcesFor] = useState<number | "new" | null>(null)
  const [savingSources, setSavingSources] = useState(false)
  const [reordering, setReordering] = useState(false)

  // Precedence (#931): when several keywords match one stream, the one higher
  // in this list wins — except that an Ignore keyword always wins.
  const handleMove = async (index: number, delta: -1 | 1) => {
    const keywords = keywordsQuery.data?.keywords ?? []
    const target = index + delta
    if (target < 0 || target >= keywords.length) return
    const ids = keywords.map((k) => k.id)
    ;[ids[index], ids[target]] = [ids[target], ids[index]]
    setReordering(true)
    try {
      await reorderExceptionKeywords(ids)
      await keywordsQuery.refetch()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to reorder keywords")
    } finally {
      setReordering(false)
    }
  }

  const createNewKeyword = async (sources?: KeywordMatchSources) => {
    try {
      await createKeyword.mutateAsync({ ...newKeyword, ...sources })
      setNewKeyword({ label: "", match_terms: "", behavior: "consolidate" })
      setSourcesFor(null)
      toast.success("Keyword added")
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to add keyword")
    }
  }

  const handleAddKeyword = async () => {
    if (!newKeyword.label.trim()) {
      toast.error("Please enter a label")
      return
    }
    if (!newKeyword.match_terms.trim()) {
      // No terms: the keyword needs another match source before it can exist.
      setSourcesFor("new")
      return
    }
    await createNewKeyword()
  }

  const handleSaveSources = async (sources: KeywordMatchSources) => {
    setSavingSources(true)
    try {
      if (sourcesFor === "new") {
        await createNewKeyword(sources)
      } else if (sourcesFor !== null) {
        await updateExceptionKeyword(sourcesFor, sources)
        await keywordsQuery.refetch()
        setSourcesFor(null)
        toast.success("Match sources saved")
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save match sources")
    } finally {
      setSavingSources(false)
    }
  }

  const handleDeleteKeyword = async (id: number) => {
    try {
      await deleteKeyword.mutateAsync(id)
      toast.success("Keyword deleted")
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to delete keyword")
    }
  }

  const handleToggleEnabled = async (id: number, enabled: boolean) => {
    try {
      await updateExceptionKeyword(id, { enabled })
      keywordsQuery.refetch()
      toast.success(enabled ? "Keyword enabled" : "Keyword disabled")
    } catch {
      toast.error("Failed to update keyword")
    }
  }

  const handleSaveKeywordEdit = async () => {
    if (!editingKeyword || !editingKeyword.label.trim()) {
      toast.error("Label cannot be empty")
      return
    }
    const current = keywordsQuery.data?.keywords.find((k) => k.id === editingKeyword.id)
    if (!editingKeyword.match_terms.trim() && !(current && countSources(current) > 0)) {
      toast.error("Match terms cannot be empty unless the keyword has other match sources")
      return
    }
    try {
      await fetch(`/api/v1/keywords/${editingKeyword.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: editingKeyword.label, match_terms: editingKeyword.match_terms }),
      })
      keywordsQuery.refetch()
      setEditingKeyword(null)
      toast.success("Keyword updated")
    } catch {
      toast.error("Failed to update keyword")
    }
  }

  // Only relevant when global consolidation is on (mirrors the original gate).
  if (channelNumbering?.global_consolidation_mode !== "consolidate") return null

  return (
    <Card>
      <CardHeader>
        <CardTitle>Exception Keywords</CardTitle>
        <CardDescription>
          Streams matching these terms, or coming from the M3U groups, event groups or pinned streams set under
          {" "}<SlidersHorizontal className="inline h-3 w-3" /> Match sources, get special handling during consolidation.
          The label is used for channel naming, the {"{exception_keyword}"} template variable and group patterns.
          When several keywords match one stream, an Ignore keyword always wins; otherwise the one higher in
          this list does.
          {teamColumn && (
            <>
              {" "}Team Channels sets what a keyword does on a managed team channel when that should differ
              from its event channels.
            </>
          )}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="border rounded-md">
          <Table>
            <TableHeader className="bg-muted">
              <TableRow>
                <TableHead className="w-16">Order</TableHead>
                <TableHead className="w-12">On</TableHead>
                <TableHead className="w-32">Label</TableHead>
                <TableHead>Match Terms (comma-separated)</TableHead>
                <TableHead className="w-40">Behavior</TableHead>
                {teamColumn && <TableHead className="w-44">Team Channels</TableHead>}
                <TableHead className="w-20"></TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {keywordsQuery.data?.keywords.map((kw, index, all) => (
                <Fragment key={kw.id}>
                <TableRow className={kw.enabled === false ? "opacity-50" : undefined}>
                  <TableCell>
                    <div className="flex">
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-7 w-7 p-0"
                        onClick={() => handleMove(index, -1)}
                        disabled={reordering || index === 0}
                        title="Move up (higher precedence)"
                        aria-label={`Move ${kw.label} up`}
                      >
                        <ChevronUp className="h-4 w-4 text-muted-foreground" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-7 w-7 p-0"
                        onClick={() => handleMove(index, 1)}
                        disabled={reordering || index === all.length - 1}
                        title="Move down (lower precedence)"
                        aria-label={`Move ${kw.label} down`}
                      >
                        <ChevronDown className="h-4 w-4 text-muted-foreground" />
                      </Button>
                    </div>
                  </TableCell>
                  <TableCell>
                    <Checkbox
                      checked={kw.enabled !== false}
                      onCheckedChange={(checked) => handleToggleEnabled(kw.id, !!checked)}
                      aria-label={kw.enabled === false ? "Enable keyword" : "Disable keyword"}
                    />
                  </TableCell>
                  <TableCell>
                    {editingKeyword?.id === kw.id ? (
                      <Input
                        value={editingKeyword.label}
                        onChange={(e) => setEditingKeyword({ ...editingKeyword, label: e.target.value })}
                        className="h-8"
                        autoFocus
                        placeholder="Label"
                        onKeyDown={(e) => {
                          if (e.key === "Enter") handleSaveKeywordEdit()
                          if (e.key === "Escape") setEditingKeyword(null)
                        }}
                      />
                    ) : (
                      <span className="font-medium">{kw.label}</span>
                    )}
                  </TableCell>
                  <TableCell>
                    {editingKeyword?.id === kw.id ? (
                      <Input
                        value={editingKeyword.match_terms}
                        onChange={(e) => setEditingKeyword({ ...editingKeyword, match_terms: e.target.value })}
                        className="h-8"
                        placeholder="Terms to match"
                        onKeyDown={(e) => {
                          if (e.key === "Enter") handleSaveKeywordEdit()
                          if (e.key === "Escape") setEditingKeyword(null)
                        }}
                      />
                    ) : (
                      <span className="text-muted-foreground">{kw.match_terms || "—"}</span>
                    )}
                    {countSources(kw) > 0 && (
                      <span className="ml-2 text-xs text-muted-foreground">
                        + {countSources(kw)} source{countSources(kw) === 1 ? "" : "s"}
                      </span>
                    )}
                  </TableCell>
                  <TableCell>
                    <Select
                      value={kw.behavior}
                      onChange={async (e) => {
                        const newBehavior = e.target.value
                        try {
                          await fetch(`/api/v1/keywords/${kw.id}`, {
                            method: "PUT",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ behavior: newBehavior }),
                          })
                          keywordsQuery.refetch()
                          toast.success(`Updated behavior to "${newBehavior}"`)
                        } catch {
                          toast.error("Failed to update keyword behavior")
                        }
                      }}
                      className="w-40 h-8"
                      disabled={editingKeyword?.id === kw.id}
                    >
                      <option value="consolidate">Sub-Consolidate</option>
                      <option value="separate">Separate</option>
                      <option value="ignore">Ignore</option>
                    </Select>
                  </TableCell>
                  {teamColumn && (
                    <TableCell>
                      <Select
                        value={kw.team_behavior ?? "same"}
                        onChange={async (e) => {
                          try {
                            await updateExceptionKeyword(kw.id, { team_behavior: e.target.value })
                            keywordsQuery.refetch()
                            toast.success("Updated team channel behavior")
                          } catch (err) {
                            toast.error(
                              err instanceof Error ? err.message : "Failed to update team channel behavior"
                            )
                          }
                        }}
                        className="w-44 h-8"
                        disabled={editingKeyword?.id === kw.id}
                        aria-label={`What ${kw.label} does on team channels`}
                        title={TEAM_BEHAVIOR_HELP[kw.team_behavior ?? "same"]}
                      >
                        <option value="same">Same as events</option>
                        <option value="channel">Keyword channel</option>
                        <option value="main">Main channel</option>
                        <option value="ignore">Ignore</option>
                      </Select>
                    </TableCell>
                  )}
                  <TableCell>
                    <div className="flex gap-1">
                      {editingKeyword?.id === kw.id ? (
                        <>
                          <Button variant="ghost" size="sm" onClick={handleSaveKeywordEdit} title="Save">
                            <Check className="h-4 w-4 text-green-600" />
                          </Button>
                          <Button variant="ghost" size="sm" onClick={() => setEditingKeyword(null)} title="Cancel">
                            <X className="h-4 w-4 text-muted-foreground" />
                          </Button>
                        </>
                      ) : (
                        <>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => setEditingKeyword({ id: kw.id, label: kw.label, match_terms: kw.match_terms })}
                            title="Edit"
                          >
                            <Pencil className="h-4 w-4 text-muted-foreground" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => setSourcesFor(sourcesFor === kw.id ? null : kw.id)}
                            title="Match sources"
                          >
                            <SlidersHorizontal className="h-4 w-4 text-muted-foreground" />
                          </Button>
                          <Button
                            variant="ghost"
                            size="sm"
                            onClick={() => handleDeleteKeyword(kw.id)}
                            disabled={deleteKeyword.isPending}
                            title="Delete"
                          >
                            <Trash2 className="h-4 w-4 text-destructive" />
                          </Button>
                        </>
                      )}
                    </div>
                  </TableCell>
                </TableRow>
                {sourcesFor === kw.id && (
                  <TableRow>
                    <TableCell colSpan={columnCount}>
                      <KeywordSourcesEditor
                        initial={{
                          m3u_group_pattern: kw.m3u_group_pattern,
                          m3u_groups: kw.m3u_groups,
                          stream_pattern: kw.stream_pattern,
                          streams: kw.streams,
                          event_group_ids: kw.event_group_ids,
                        }}
                        saving={savingSources}
                        onSave={handleSaveSources}
                        onCancel={() => setSourcesFor(null)}
                      />
                    </TableCell>
                  </TableRow>
                )}
                </Fragment>
              ))}
              {(!keywordsQuery.data?.keywords || keywordsQuery.data.keywords.length === 0) && (
                <TableRow>
                  <TableCell colSpan={columnCount} className="py-4 text-center text-muted-foreground">
                    No exception keywords defined
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </div>

        <div className="flex flex-col sm:flex-row gap-2">
          <Input
            placeholder="Label (e.g., Spanish)"
            value={newKeyword.label}
            onChange={(e) => setNewKeyword({ ...newKeyword, label: e.target.value })}
            className="w-full sm:w-32"
          />
          <Input
            placeholder="Match terms (e.g., Spanish, En Español, ESP), or leave empty to match by source"
            value={newKeyword.match_terms}
            onChange={(e) => setNewKeyword({ ...newKeyword, match_terms: e.target.value })}
            className="w-full sm:flex-1"
          />
          <Select
            value={newKeyword.behavior}
            onChange={(e) => setNewKeyword({ ...newKeyword, behavior: e.target.value })}
            className="w-full sm:w-40"
          >
            <option value="consolidate">Sub-Consolidate</option>
            <option value="separate">Separate</option>
            <option value="ignore">Ignore</option>
          </Select>
          <Button onClick={handleAddKeyword} disabled={createKeyword.isPending} className="w-full sm:w-auto">
            {createKeyword.isPending ? (
              <LoaderCircle className="h-4 w-4 animate-spin" />
            ) : (
              <Plus className="h-4 w-4" />
            )}
          </Button>
        </div>
        {sourcesFor === "new" && (
          <KeywordSourcesEditor
            initial={EMPTY_SOURCES}
            saving={savingSources || createKeyword.isPending}
            onSave={handleSaveSources}
            onCancel={() => setSourcesFor(null)}
          />
        )}
      </CardContent>
    </Card>
  )
}
