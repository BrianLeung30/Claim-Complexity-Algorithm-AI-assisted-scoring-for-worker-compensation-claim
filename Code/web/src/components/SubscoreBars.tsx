import { ProgressBar } from "./tremor";
import { RISK_FACTOR, RISK_HELP, subscoreLabels } from "../lib/complexityModel";
import { formatFraction, formatScore } from "../lib/format";
import type { Subscores } from "../types/api";

const ORDER = ["duration", "medical_intensity", "time_loss", "legal"] as const;

/** Sub-scores 0-100. For the trained risk model each bar also shows the chance behind it. */
export function SubscoreBars({ subscores, model, details }: {
  subscores: Subscores;
  model?: string | null;
  details?: Record<string, number | boolean> | null;
}) {
  const labels = subscoreLabels(model);
  const risk = model === "risk_factors" && details;
  return (
    <ul className="space-y-3" aria-label="Contributing sub-scores">
      {ORDER.map((key) => {
        const v = subscores[key];
        const factor = RISK_FACTOR[key];
        const p = risk ? details[`p_${factor}`] : undefined;
        const known = risk ? details[`known_${factor}`] === true : false;
        return (
          <li key={key} title={risk ? RISK_HELP[key] : undefined}>
            <div className="flex items-baseline justify-between text-sm">
              <span className="text-charcoal">{labels[key]}</span>
              <span className="tabular-nums font-medium text-charcoal" data-testid={`subscore-${key}`}>
                {formatScore(v)}
              </span>
            </div>
            <ProgressBar
              value={v ?? 0}
              className="mt-1"
              aria-label={`${labels[key]} sub-score`}
              aria-valuenow={v ?? undefined}
              aria-valuemin={0}
              aria-valuemax={100}
              role="progressbar"
            />
            {typeof p === "number" && (
              <p className="mt-0.5 text-xs text-slate-500" data-testid={`chance-${key}`}>
                {known ? (p >= 0.5 ? "Already happened" : "Ruled out so far") : `${formatFraction(p)} chance`}
              </p>
            )}
          </li>
        );
      })}
    </ul>
  );
}
