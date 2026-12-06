import { formatCurrency, formatFraction } from "../lib/format";
import { usePathOrJob } from "../lib/useJob";
import { api } from "../services/api";
import type { CostPathRow } from "../types/api";
import { SectionCard } from "./SectionCard";
import { LoadingState } from "./StateViews";
import { Table, TableBody, TableCell, TableHead, TableHeaderCell, TableRow } from "./tremor";

const dayLabel = (d: number) => (d === 0 ? "Intake" : `Day ${d}`);

function MiniRange({ r, max, actual }: { r: CostPathRow; max: number; actual: number | null }) {
  const pct = (v: number) => `${Math.min(100, Math.max(0, (v / max) * 100))}%`;
  if (r.low === null || r.high === null || r.median === null) return null;
  return (
    <div className="relative h-2.5 w-40 rounded-full bg-slate-100" aria-hidden="true">
      <div className="absolute inset-y-0 rounded-full bg-navy-200" style={{ left: pct(r.low), width: `calc(${pct(r.high)} - ${pct(r.low)})` }} />
      <div className="absolute -top-0.5 h-3.5 w-0.5 bg-navy-700" style={{ left: pct(r.median) }} />
      {actual !== null && <div className="absolute -top-1 w-0.5 bg-accent-dark" style={{ left: pct(actual), height: "1.1rem" }} />}
    </div>
  );
}

/** The cost estimate at each snapshot day the claim has reached, as known on that day. The backend may
 *  still be calculating it (a job): the card shows a loading state until it is ready. */
export function CostPathCard({ claimNumber, dataVersion }: { claimNumber: string; dataVersion: number }) {
  const { data, error, loading, calculating, jobFailed } = usePathOrJob(
    (s) => api.getCostPath(claimNumber, s), `${claimNumber}#${dataVersion}`);
  if (error || jobFailed || (data && (!data.supported || data.rows.length === 0))) return null;
  if (calculating) return <SectionCard title="Estimate over the claim's life"><LoadingState label="Calculating estimates by day…" /></SectionCard>;
  if (loading && !data) return <SectionCard title="Estimate over the claim's life"><LoadingState label="Loading estimates by day…" /></SectionCard>;
  if (!data) return null;
  const actual = data.final_cost;
  const max = Math.max(...data.rows.map((r) => r.high ?? 0), actual ?? 0, 1) * 1.1;
  const outOfSample = data.rows.some((r) => r.out_of_sample);
  const last = data.rows[data.rows.length - 1]!.day;
  return (
    <SectionCard title="Estimate over the claim's life" flush
      aside={actual !== null ? `Final cost ${formatCurrency(actual)}` : `As of ${data.as_of_date}`}>
      <p className="px-4 pb-2 pt-1 text-xs text-slate-500" data-testid="cost-path-note">
        What the model would have estimated at each point, using only what was known then.
        {outOfSample ? " This claim was training data, so each estimate comes from a model that never saw it." : ""}
      </p>
      <div className="overflow-x-auto">
        <Table>
          <TableHead>
            <TableRow className="bg-slate-50 text-xs uppercase tracking-wide text-slate-600">
              <TableHeaderCell>Known at</TableHeaderCell>
              <TableHeaderCell>Range</TableHeaderCell>
              <TableHeaderCell className="text-right">Low</TableHeaderCell>
              <TableHeaderCell className="text-right">Median</TableHeaderCell>
              <TableHeaderCell className="text-right">High</TableHeaderCell>
              <TableHeaderCell className="text-right">Average</TableHeaderCell>
              <TableHeaderCell className="text-right" title="Chance the claim closes at $0 / as medical only / with time loss">
                $0 / Medical / Time loss
              </TableHeaderCell>
              {actual !== null && <TableHeaderCell title="Did the final cost fall inside the low–high range?">Final in range</TableHeaderCell>}
            </TableRow>
          </TableHead>
          <TableBody>
            {data.rows.map((r) => {
              const d = r.details ?? {};
              const inside = actual !== null && r.low !== null && r.high !== null ? actual >= r.low && actual <= r.high : null;
              return (
                <TableRow key={r.day} className="hover:bg-slate-50">
                  <TableCell className="text-charcoal">
                    {dayLabel(r.day)}
                    {actual === null && r.day === last && <span className="ml-1.5 text-xs text-slate-500">(current)</span>}
                  </TableCell>
                  <TableCell><MiniRange r={r} max={max} actual={actual} /></TableCell>
                  <TableCell className="text-right tabular-nums text-charcoal">{formatCurrency(r.low)}</TableCell>
                  <TableCell className="text-right tabular-nums font-medium text-charcoal">{formatCurrency(r.median)}</TableCell>
                  <TableCell className="text-right tabular-nums text-charcoal">{formatCurrency(r.high)}</TableCell>
                  <TableCell className="text-right tabular-nums text-charcoal">{formatCurrency(r.mean)}</TableCell>
                  <TableCell className="text-right tabular-nums text-charcoal">
                    {formatFraction(d.p_zero)} / {formatFraction(d.p_medical_only)} / {formatFraction(d.p_time_loss)}
                  </TableCell>
                  {actual !== null && <TableCell className="text-charcoal">{inside === null ? "—" : inside ? "Yes" : "No"}</TableCell>}
                </TableRow>
              );
            })}
          </TableBody>
        </Table>
      </div>
      <p className="border-t border-slate-200 px-4 py-2 text-xs text-slate-500">
        Range bars share one $0-based scale; the dark line is the median{actual !== null ? " and the red line the final cost" : ""}.
      </p>
    </SectionCard>
  );
}
