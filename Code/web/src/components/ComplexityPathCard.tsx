import { ComplexityBadge } from "./Badges";
import { RISK_FACTOR, subscoreLabels } from "../lib/complexityModel";
import { formatFraction, formatScore } from "../lib/format";
import { usePathOrJob } from "../lib/useJob";
import { api } from "../services/api";
import type { WeightKey } from "../types/api";
import { SectionCard } from "./SectionCard";
import { LoadingState } from "./StateViews";
import { Table, TableBody, TableCell, TableHead, TableHeaderCell, TableRow } from "./tremor";

const SLOTS: WeightKey[] = ["duration", "medical_intensity", "time_loss", "legal"];
const dayLabel = (d: number) => (d === 0 ? "Intake" : `Day ${d}`);

/** The complexity estimate at each snapshot day the claim has reached, as known on that day. The backend may
 *  still be calculating it (a job): the card shows a loading state until it is ready. */
export function ComplexityPathCard({ claimNumber, dataVersion }: { claimNumber: string; dataVersion: number }) {
  const { data, error, loading, calculating, jobFailed } = usePathOrJob(
    (s) => api.getComplexityPath(claimNumber, s), `${claimNumber}#${dataVersion}`);
  if (error || jobFailed || (data && (!data.supported || data.rows.length === 0))) return null;
  if (calculating) {
    return <SectionCard title="Complexity over the claim's life"><LoadingState label="Calculating complexity by day…" /></SectionCard>;
  }
  if (loading && !data) {
    return <SectionCard title="Complexity over the claim's life"><LoadingState label="Loading complexity by day…" /></SectionCard>;
  }
  if (!data) return null;
  const labels = subscoreLabels(data.model);
  const last = data.rows[data.rows.length - 1]!.day;
  const outOfSample = data.rows.some((r) => r.out_of_sample);
  const factorCell = (slot: WeightKey, sub: number | null, details: Record<string, number | boolean> | null) => {
    const f = RISK_FACTOR[slot];
    const p = details?.[`p_${f}`];
    const known = details?.[`known_${f}`] === true;
    const chance = typeof p !== "number" ? "" : known ? (p >= 0.5 ? "happened" : "ruled out") : `${formatFraction(p)} chance`;
    return (
      <TableCell key={slot} className="text-right tabular-nums text-charcoal">
        {formatScore(sub)}
        {chance && <span className="ml-1 text-xs text-slate-500">({chance})</span>}
      </TableCell>
    );
  };
  return (
    <SectionCard title="Complexity over the claim's life" flush aside={`As of ${data.as_of_date}`}>
      <p className="px-4 pb-2 pt-1 text-xs text-slate-500" data-testid="complexity-path-note">
        The complexity score at each point, using only what was known then and today's saved weights. Each sub-score
        ranks the claim against claims at the same stage (50 = typical).
        {outOfSample ? " This claim was training data, so each estimate comes from a model that never saw it." : ""}
      </p>
      <div className="overflow-x-auto">
        <Table>
          <TableHead>
            <TableRow className="bg-slate-50 text-xs uppercase tracking-wide text-slate-600">
              <TableHeaderCell>Known at</TableHeaderCell>
              <TableHeaderCell className="text-right">Score</TableHeaderCell>
              {SLOTS.map((s) => <TableHeaderCell key={s} className="text-right">{labels[s]}</TableHeaderCell>)}
            </TableRow>
          </TableHead>
          <TableBody>
            {data.rows.map((r) => (
              <TableRow key={r.day} className="hover:bg-slate-50">
                <TableCell className="text-charcoal">
                  {dayLabel(r.day)}
                  {data.actual === null && r.day === last && <span className="ml-1.5 text-xs text-slate-500">(current)</span>}
                </TableCell>
                <TableCell className="text-right"><ComplexityBadge score={r.score} /></TableCell>
                {SLOTS.map((s) => factorCell(s, r.subscores[s] ?? null, r.details))}
              </TableRow>
            ))}
            {data.actual && (
              <TableRow className="bg-slate-50" data-testid="complexity-actual">
                <TableCell className="font-medium text-charcoal">What happened</TableCell>
                <TableCell />
                {SLOTS.map((s) => {
                  const happened = data.actual![RISK_FACTOR[s]];
                  return (
                    <TableCell key={s} className="text-right text-charcoal">
                      {happened === undefined ? "—" : happened ? "Yes" : "No"}
                    </TableCell>
                  );
                })}
              </TableRow>
            )}
          </TableBody>
        </Table>
      </div>
    </SectionCard>
  );
}
