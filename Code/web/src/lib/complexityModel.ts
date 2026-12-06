// Which complexity model the backend uses (GET /complexity-model) and the labels that depend on it.
// The four sub-score slots are fixed (duration, medical_intensity, time_loss, legal); what each
// slot measures depends on the model. Unknown or missing model: the lookup-table wording.
import { api } from "../services/api";
import type { ComplexityModelInfo, WeightKey } from "../types/api";
import { SUBSCORE_LABELS, WEIGHT_LABELS } from "./config";
import { useApi } from "./useApi";

export function useComplexityModel(): ComplexityModelInfo | null {
  const { data, error } = useApi((s) => api.getComplexityModel(s), "complexity-model");
  return error ? null : data;
}

export const isLookupComplexity = (name: string | null | undefined) => !name || name === "lookup";

/** Factor names of the trained risk model, by slot. */
const RISK_LABELS: Record<WeightKey, string> = {
  duration: "Long duration", medical_intensity: "Heavy medical", time_loss: "Time loss", legal: "Escalation",
};
/** The factor behind each slot in the trained model's details (``p_<factor>``, ``known_<factor>``). */
export const RISK_FACTOR: Record<WeightKey, string> = {
  duration: "long_duration", medical_intensity: "heavy_medical", time_loss: "time_loss", legal: "escalation",
};
/** What each factor means, for tooltips. */
export const RISK_HELP: Record<WeightKey, string> = {
  duration: "Chance the claim stays open more than a year",
  medical_intensity: "Chance medical costs end above the heavy-medical threshold ($5,000, placeholder)",
  time_loss: "Chance the worker misses work and wage replacement is paid",
  legal: "Chance of escalation: legal involvement, vocational rehab, permanent impairment or an independent medical exam",
};

/** Sub-score labels for estimates from the named model. */
export function subscoreLabels(name: string | null | undefined, info?: ComplexityModelInfo | null): Record<WeightKey, string> {
  if (isLookupComplexity(name)) return SUBSCORE_LABELS;
  if (name === "risk_factors") return RISK_LABELS;
  return { ...SUBSCORE_LABELS, ...(info?.slot_labels ?? {}) };
}

/** Weight labels for the model in use. */
export function weightLabels(info: ComplexityModelInfo | null): Record<WeightKey, string> {
  return info && !isLookupComplexity(info.name) ? subscoreLabels(info.name, info) : WEIGHT_LABELS;
}
