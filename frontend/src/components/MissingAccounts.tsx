import { useState } from "react"
import { toast } from "sonner"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { CircleAlert, Trash2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { useDateFormat } from "@/hooks/useDateFormat"
import { useMissingAccounts } from "@/hooks/useMissingAccounts"
import {
  keepMissingAccount,
  removeMissingAccount,
  type MissingAccount,
} from "@/api/groups"

/**
 * M3U accounts that are gone from Dispatcharr (#1405).
 *
 * Dispatcharr keeps a removed account's groups as empty groups, so its
 * sources used to look present while reading nothing. The Sources page asks
 * once whether to remove them (`MissingAccountPrompt`); "Keep" only hides the
 * question, and the same sources stay listed with the remove action under
 * Automation → Remove (`MissingAccountList`). Nothing is removed without a
 * click here.
 */

function accountLabel(account: MissingAccount) {
  return account.account_name ? `“${account.account_name}”` : `#${account.account_id}`
}

function sourceCount(n: number) {
  return `${n} source${n === 1 ? "" : "s"}`
}

function useMissingAccountActions() {
  const queryClient = useQueryClient()
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["groups"] })
    queryClient.invalidateQueries({ queryKey: ["source-discovery", "candidates"] })
  }
  const remove = useMutation({
    mutationFn: (account: MissingAccount) => removeMissingAccount(account.account_id),
    onSuccess: (result) => {
      toast.success(`Removed ${sourceCount(result.sources_removed)}`)
      refresh()
    },
    onError: (err) =>
      toast.error(err instanceof Error ? err.message : "Failed to remove the sources"),
  })
  const keep = useMutation({
    mutationFn: (account: MissingAccount) => keepMissingAccount(account.account_id),
    onSuccess: refresh,
    onError: (err) => toast.error(err instanceof Error ? err.message : "Failed to save"),
  })
  return { remove, keep }
}

function RemoveConfirm({
  account,
  onClose,
  isPending,
  onConfirm,
}: {
  account: MissingAccount | null
  onClose: () => void
  isPending: boolean
  onConfirm: () => void
}) {
  const n = account?.sources.length ?? 0
  return (
    <ConfirmDialog
      open={account !== null}
      onOpenChange={(open) => !open && onClose()}
      title={`Remove ${sourceCount(n)}`}
      description={
        <>
          M3U account {account ? accountLabel(account) : ""} is no longer in Dispatcharr and these
          sources read nothing. Removing them also discards the account&rsquo;s suggestions, so it
          starts fresh if you add it again. Channels left without streams are retired at the next
          run. This cannot be undone.
        </>
      }
      confirmLabel={`Remove ${sourceCount(n)}`}
      isPending={isPending}
      onConfirm={onConfirm}
    />
  )
}

/** The question, shown at the top of the Sources page until answered. */
export function MissingAccountPrompt() {
  const { data: accounts = [] } = useMissingAccounts()
  const { remove, keep } = useMissingAccountActions()
  const [confirming, setConfirming] = useState<MissingAccount | null>(null)
  const open = accounts.filter((a) => !a.dismissed)
  if (open.length === 0) return null

  return (
    <div className="space-y-2">
      {open.map((account) => (
        <div
          key={account.account_id}
          className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-3 text-sm"
        >
          <CircleAlert className="h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400" />
          <span className="min-w-0 flex-1">
            M3U account <span className="font-medium">{accountLabel(account)}</span> is no longer
            in Dispatcharr. Its {sourceCount(account.sources.length)} read nothing. Remove{" "}
            {account.sources.length === 1 ? "it" : "them"}?
          </span>
          <Button variant="destructive" size="sm" onClick={() => setConfirming(account)}>
            <Trash2 className="h-4 w-4 mr-1" />
            Remove
          </Button>
          <Button
            variant="outline"
            size="sm"
            disabled={keep.isPending}
            title="Hides this question. The sources stay listed under Automation → Remove."
            onClick={() => keep.mutate(account)}
          >
            Keep
          </Button>
        </div>
      ))}
      <RemoveConfirm
        account={confirming}
        onClose={() => setConfirming(null)}
        isPending={remove.isPending}
        onConfirm={() =>
          confirming && remove.mutate(confirming, { onSettled: () => setConfirming(null) })
        }
      />
    </div>
  )
}

/** Every absent account and its sources, kept ones included, with the remove action. */
export function MissingAccountList() {
  const { data: accounts = [] } = useMissingAccounts()
  const { remove } = useMissingAccountActions()
  const { formatRelativeTime } = useDateFormat()
  const [confirming, setConfirming] = useState<MissingAccount | null>(null)
  if (accounts.length === 0) return null

  return (
    <>
      {accounts.map((account) => (
        <div
          key={account.account_id}
          className="space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-3"
        >
          <div className="flex items-center gap-2 text-sm font-medium">
            <CircleAlert className="h-4 w-4 text-amber-600 dark:text-amber-400" />
            M3U account {accountLabel(account)} is no longer in Dispatcharr
            {account.first_absent_at && (
              <span className="text-xs font-normal text-muted-foreground">
                · since {formatRelativeTime(account.first_absent_at)}
              </span>
            )}
            {account.dismissed && (
              <span className="text-xs font-normal text-muted-foreground">· kept by you</span>
            )}
          </div>
          <ul className="space-y-1.5 text-sm">
            {account.sources.map((s) => (
              <li key={s.id} className="flex flex-wrap items-baseline gap-x-2">
                <span className="font-medium">{s.name}</span>
                {s.m3u_group_name && s.m3u_group_name !== s.name && (
                  <span className="text-xs text-muted-foreground">
                    group &ldquo;{s.m3u_group_name}&rdquo;
                  </span>
                )}
                {!s.enabled && <span className="text-xs text-muted-foreground">· switched off</span>}
              </li>
            ))}
          </ul>
          <Button variant="destructive" size="sm" onClick={() => setConfirming(account)}>
            <Trash2 className="h-4 w-4 mr-1" />
            Remove {sourceCount(account.sources.length)}
          </Button>
        </div>
      ))}
      <RemoveConfirm
        account={confirming}
        onClose={() => setConfirming(null)}
        isPending={remove.isPending}
        onConfirm={() =>
          confirming && remove.mutate(confirming, { onSettled: () => setConfirming(null) })
        }
      />
    </>
  )
}
