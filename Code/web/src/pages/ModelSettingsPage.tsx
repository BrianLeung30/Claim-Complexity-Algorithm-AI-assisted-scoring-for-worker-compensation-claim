import { Table, TableBody, TableCell, TableHead, TableHeaderCell, TableRow } from "../components/tremor";
import { SectionCard } from "../components/SectionCard";
import { ErrorState, LoadingState } from "../components/StateViews";
import { WeightsPanel } from "../components/WeightsPanel";
import { useComplexityModel, weightLabels } from "../lib/complexityModel";
import { modelLabel, useCostModel } from "../lib/costModel";
import { formatFraction, formatTimestamp, MISSING } from "../lib/format";
import { useSettings } from "../lib/settingsContext";
import { approvalStatus, normalise, savedWeights, WEIGHT_KEYS } from "../lib/weights";
import type { ComplexityModelInfo, CostModelInfo, SettingEntry } from "../types/api";

function Row({ label, entry, value }: { label: string; entry: SettingEntry; value: string }) {
  return (
    <TableRow className="hover:bg-slate-50">
      <TableCell className="text-charcoal">{label}</TableCell>
      <TableCell className="text-right font-medium tabular-nums text-charcoal">{value}</TableCell>
      <TableCell className="text-slate-600">{entry.source}</TableCell>
      <TableCell className="text-slate-600">{entry.approved_by}</TableCell>
    </TableRow>
  );
}

const pct = (v: number | null | undefined) => (v === null || v === undefined ? MISSING : `${Math.round(v * 100)}%`);

function CostModelCard({ m }: { m: CostModelInfo }) {
  const r = m.report;
  const days = Object.keys(r.by_day ?? {}).sort((a, b) => Number(a) - Number(b));
  return (
    <SectionCard title="Cost model" flush aside={`${modelLabel(m.name)} · ${m.version}`}>
      <div className="space-y-2 px-4 py-3 text-sm text-charcoal" data-testid="cost-model-card">
        {m.description && <p>{m.description}.</p>}
        <p className="text-xs text-slate-500">
          {m.trained_at ? <>Trained {formatTimestamp(m.trained_at)}{r.production_train_claims ? ` on ${r.production_train_claims.toLocaleString("en-US")} closed claims` : ""}. </> : null}
          Open claims are scored as at {m.as_of_date}, the latest date in the data. Complexity is a separate estimate.
        </p>
      </div>
      {days.length > 0 && (
        <div className="overflow-x-auto">
          <p className="px-4 pb-1 text-xs font-medium text-slate-500">
            Validation: trained on claims injured before {r.validation_year}, tested on {r.test_claims?.toLocaleString("en-US")} closed claims injured in {r.validation_year}
          </p>
          <Table>
            <TableHead>
              <TableRow className="bg-slate-50 text-xs uppercase tracking-wide text-slate-600">
                <TableHeaderCell>Days after injury</TableHeaderCell>
                <TableHeaderCell className="text-right">Claims</TableHeaderCell>
                <TableHeaderCell className="text-right" title="Median of max(actual / predicted, predicted / actual) - 1. 100% means off by 2x.">Typical miss</TableHeaderCell>
                <TableHeaderCell className="text-right" title="Share of final costs inside the low-high range (target 80%)">Inside range</TableHeaderCell>
                <TableHeaderCell className="text-right" title="Total of average predictions / total actual cost (1.00 = unbiased)">Bias</TableHeaderCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {days.map((d) => {
                const v = r.by_day![d]!;
                return (
                  <TableRow key={d} className="hover:bg-slate-50">
                    <TableCell className="text-charcoal">{d === "0" ? "0 (intake)" : d}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">{v.n.toLocaleString("en-US")}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">{pct(v.miss_median)}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">{pct(v.share_inside_range)}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">{v.bias_ratio === null ? MISSING : v.bias_ratio.toFixed(2)}</TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}
    </SectionCard>
  );
}

const FACTOR_NAMES: Record<string, string> = {
  time_loss: "Time loss", heavy_medical: "Heavy medical", long_duration: "Long duration", escalation: "Escalation",
};

function ComplexityModelCard({ m }: { m: ComplexityModelInfo }) {
  const r = m.report;
  const factors = Object.keys(r.by_factor ?? {});
  const cell = (f: string, d: string) => r.by_factor?.[f]?.[d];
  const auc = (v?: { auc: number | null; observed_rate: number }) =>
    !v ? MISSING : v.observed_rate >= 1 || v.auc === null ? "certain" : v.auc.toFixed(2);
  return (
    <SectionCard title="Complexity model" flush aside={`${m.name === "risk_factors" ? "trained risk model" : m.name} · ${m.version}`}>
      <div className="space-y-2 px-4 py-3 text-sm text-charcoal" data-testid="complexity-model-card">
        {m.description && <p>{m.description}.</p>}
        <p className="text-xs text-slate-500">
          {m.trained_at ? <>Trained {formatTimestamp(m.trained_at)}{r.production_train_claims ? ` on ${r.production_train_claims.toLocaleString("en-US")} closed claims` : ""}. </> : null}
          Separate from cost: it never reads the cost estimate, and examiner activity is never an input.
        </p>
      </div>
      {factors.length > 0 && (
        <div className="overflow-x-auto">
          <p className="px-4 pb-1 text-xs font-medium text-slate-500">
            Validation: trained on claims injured before {r.validation_year}, tested on {r.test_claims?.toLocaleString("en-US")} closed claims injured in {r.validation_year}.
            Ranking (AUC): 0.5 is chance, 1.0 is perfect. Calibration: predicted ÷ observed rate (1.00 is ideal).
          </p>
          <Table>
            <TableHead>
              <TableRow className="bg-slate-50 text-xs uppercase tracking-wide text-slate-600">
                <TableHeaderCell>Factor</TableHeaderCell>
                <TableHeaderCell className="text-right">Rate</TableHeaderCell>
                <TableHeaderCell className="text-right">Ranking at intake</TableHeaderCell>
                <TableHeaderCell className="text-right">Ranking at day 30</TableHeaderCell>
                <TableHeaderCell className="text-right">Calibration at intake</TableHeaderCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {factors.map((f) => {
                const d0 = cell(f, "0");
                return (
                  <TableRow key={f} className="hover:bg-slate-50">
                    <TableCell className="text-charcoal">{FACTOR_NAMES[f] ?? f}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">{pct(d0?.observed_rate)}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">{auc(d0)}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">{auc(cell(f, "30"))}</TableCell>
                    <TableCell className="text-right tabular-nums text-charcoal">
                      {d0?.predicted_over_observed == null ? MISSING : d0.predicted_over_observed.toFixed(2)}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </div>
      )}
    </SectionCard>
  );
}

export function ModelSettingsPage() {
  const costModel = useCostModel();
  const complexityModel = useComplexityModel();
  const WEIGHT_LABELS = weightLabels(complexityModel);
  const { saved: data, error, loading, reloadSaved } = useSettings();
  if (loading && !data) return <LoadingState label="Loading settings…" />;
  if (error && !data) return <ErrorState error={error} onRetry={reloadSaved} />;
  if (!data) return null;
  const w = data.complexity_weights;
  const shares = normalise(savedWeights(data));
  const p = data.cost_range_percentiles;
  return (
    <div className="grid gap-4 xl:grid-cols-[1fr_24rem]">
      <SectionCard
        title="Current settings"
        flush
        aside={<>Version {data.version}{data.updated_at ? ` · updated ${formatTimestamp(data.updated_at)}` : ""} · {approvalStatus(data).label}</>}
      >
        <div className="overflow-x-auto">
          <Table>
            <TableHead>
              <TableRow className="bg-slate-50 text-xs uppercase tracking-wide text-slate-600">
                <TableHeaderCell>Setting</TableHeaderCell>
                <TableHeaderCell className="text-right">Value</TableHeaderCell>
                <TableHeaderCell>Source</TableHeaderCell>
                <TableHeaderCell>Approval</TableHeaderCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {WEIGHT_KEYS.map((k) => (
                <Row key={k} label={`${WEIGHT_LABELS[k]} weight`} entry={w[k]} value={shares ? formatFraction(shares[k]) : MISSING} />
              ))}
              <Row label="Annual inflation rate" entry={data.annual_inflation_rate}
                value={formatFraction(data.annual_inflation_rate.value)} />
              <Row label="Cost range" entry={p.low} value={`P${p.low.value}–P${p.high.value}`} />
            </TableBody>
          </Table>
        </div>
        <p className="border-t border-slate-200 px-4 py-2.5 text-xs text-slate-500">
          Weights are each factor's share of the complexity score. Complexity and cost are separate estimates; weights never change cost.
        </p>
      </SectionCard>
      <SectionCard title="Edit settings" aside="Preview until saved">
        <WeightsPanel />
      </SectionCard>
      {complexityModel && complexityModel.name !== "lookup" && (
        <div className="xl:col-span-2"><ComplexityModelCard m={complexityModel} /></div>
      )}
      {costModel && <div className="xl:col-span-2"><CostModelCard m={costModel} /></div>}
    </div>
  );
}
