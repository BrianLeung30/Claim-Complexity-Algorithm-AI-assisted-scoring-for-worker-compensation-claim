import { formatFraction } from "../lib/format";

/** Known extra outputs, in display order. Other keys a cost model adds are listed generically. */
const OUTCOMES: { key: string; label: string; help: string }[] = [
  { key: "p_zero", label: "Closes at $0", help: "Chance the claim closes with no cost" },
  { key: "p_medical_only", label: "Medical only", help: "Chance the claim has medical costs but no wage replacement" },
  { key: "p_time_loss", label: "Time loss", help: "Chance the worker misses work and wage replacement (indemnity) is paid" },
];

/** The chance of each outcome, from a cost model's extra outputs (``cost.details``). */
export function OutcomeChances({ details }: { details: Record<string, number> | null | undefined }) {
  if (!details) return null;
  const known = OUTCOMES.filter((o) => typeof details[o.key] === "number");
  const other = Object.entries(details).filter(([k, v]) => !OUTCOMES.some((o) => o.key === k) && typeof v === "number");
  if (!known.length && !other.length) return null;
  return (
    <div data-testid="outcome-chances">
      <p className="mb-1.5 text-xs font-medium text-slate-500">Likely outcome</p>
      <ul className="space-y-1.5" aria-label="Chance of each outcome">
        {known.map((o) => {
          const v = details[o.key]!;
          return (
            <li key={o.key} className="grid grid-cols-[7.5rem_1fr_3rem] items-center gap-2 text-sm" title={o.help}>
              <span className="text-charcoal">{o.label}</span>
              <span className="h-2 rounded-full bg-slate-100" aria-hidden="true">
                <span className="block h-2 rounded-full bg-navy-500" style={{ width: `${Math.round(v * 100)}%` }} />
              </span>
              <span className="text-right tabular-nums text-charcoal">{formatFraction(v)}</span>
            </li>
          );
        })}
      </ul>
      {other.length > 0 && (
        <dl className="mt-2 grid grid-cols-[1fr_auto] gap-x-4 text-xs text-slate-600" aria-label="Other model outputs">
          {other.map(([k, v]) => (
            <div key={k} className="contents"><dt>{k}</dt><dd className="text-right tabular-nums">{v}</dd></div>
          ))}
        </dl>
      )}
    </div>
  );
}
