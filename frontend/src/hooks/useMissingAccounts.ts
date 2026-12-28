import { useQuery } from "@tanstack/react-query"
import { getMissingAccounts } from "@/api/groups"

/** M3U accounts gone from Dispatcharr, with their sources that read nothing (#1405). */
export function useMissingAccounts() {
  return useQuery({ queryKey: ["groups", "missing-accounts"], queryFn: getMissingAccounts })
}
