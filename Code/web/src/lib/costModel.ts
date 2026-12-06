// Which cost model the backend uses (GET /cost-model), and the wording that depends on it.
// The cost model is swappable on the backend; the dashboard only adapts its labels.
// If the backend does not report a model, the original lookup-table wording is used.
import { api } from "../services/api";
import type { CostModelInfo } from "../types/api";
import { useApi } from "./useApi";

export function useCostModel(): CostModelInfo | null {
  const { data, error } = useApi((s) => api.getCostModel(s), "cost-model");
  return error ? null : data;
}

/** True for the original lookup tables (or when the model is unknown). */
export const isLookup = (m: CostModelInfo | null) => !m || m.name === "lookup";

export const modelLabel = (name: string | null | undefined) =>
  !name || name === "lookup" ? "lookup tables" : name === "payout_mixture" ? "trained payout model" : name;

/** Snapshot-day wording for one estimate. */
export function snapshotText(day: number | null | undefined, closed: boolean): string {
  if (day === null || day === undefined) return "";
  if (closed && day === 0) return "as known at intake (out of sample: the model never saw this claim)";
  return day === 0 ? "as known at intake" : `as known ${day} days after injury`;
}
