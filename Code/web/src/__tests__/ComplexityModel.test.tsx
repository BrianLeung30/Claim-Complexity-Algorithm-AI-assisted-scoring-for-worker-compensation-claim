// The dashboard with a trained (swappable) complexity model. Synthetic fixtures only.
import { render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import App from "../App";
import { hrefFor } from "../lib/router";
import { detail, estimate, job, jobSequence, listItem, listResponse, mockBackend, weights } from "../test/fixtures";
import type { ClaimDetail, ComplexityModelInfo, Job } from "../types/api";

const complexityModel: ComplexityModelInfo = {
  name: "risk_factors", version: "1", needs_training: true, as_of_date: "2026-09-09",
  slot_labels: { duration: "Long duration", medical_intensity: "Heavy medical", time_loss: "Time loss", legal: "Escalation" },
  description: "Synthetic risk model", trained_at: "2026-12-03T20:57:57Z",
  report: {
    validation_year: 2024, test_claims: 1500, production_train_claims: 7000,
    by_factor: {
      time_loss: { "0": { n: 1500, positives: 450, observed_rate: 0.3, mean_predicted: 0.29, predicted_over_observed: 0.97, auc: 0.73, ece: 0.02 },
                   "30": { n: 1400, positives: 460, observed_rate: 0.33, mean_predicted: 0.33, predicted_over_observed: 1, auc: 1, ece: 0 } },
      escalation: { "0": { n: 1500, positives: 21, observed_rate: 0.014, mean_predicted: 0.015, predicted_over_observed: 1.1, auc: 0.73, ece: 0.005 } },
    },
  },
};

const riskComplexity = {
  ...estimate(3).complexity,
  subscores: { duration: 80, medical_intensity: 55, time_loss: 100, legal: 92 },
  model: "risk_factors", model_version: "1", snapshot_day: 90,
  details: { p_long_duration: 0.34, p_heavy_medical: 0.12, p_time_loss: 1, p_escalation: 0.05,
             known_long_duration: false, known_heavy_medical: false, known_time_loss: true, known_escalation: false },
  reasons: ["Time loss: already happened", "Escalation (legal, rehab, impairment): 5% chance (above 92% of claims at day 90)"],
};

/** Mock the backend; the caller sets the page (``window.location.hash``) and renders. */
const pathRow = (day: number, score: number, oos = false) => ({
  day, score, out_of_sample: oos,
  subscores: { duration: 40 + day / 10, medical_intensity: 55, time_loss: day >= 30 ? 84 : 60, legal: 70 },
  details: { p_long_duration: 0.2, p_heavy_medical: 0.1, p_time_loss: day >= 30 ? 1 : 0.4, p_escalation: 0.03,
             known_long_duration: false, known_heavy_medical: false, known_time_loss: day >= 30, known_escalation: false },
});

/** With ``calculating``, the path is first answered with 202 and a job that goes through those states. */
function start(_page: string, claim?: ClaimDetail, withModel = true, path?: object, calculating?: Partial<Job>[]) {
  const pathJob = calculating ? jobSequence(9, "claim_paths", calculating) : null;
  let ready = !pathJob;
  return mockBackend((url) => {
    if (url.pathname === "/jobs/9" && pathJob) {
      const j = pathJob.next();
      ready = j.status === "succeeded";
      return { body: j };
    }
    if (url.pathname.endsWith("/complexity-path") && !ready) {
      return { status: 202, body: { claim_number: "ClaimNum 00042", model: "risk_factors", model_version: "2",
        job: job({ id: 9, type: "claim_paths", claims: 1 }) } };
    }
    if (url.pathname.endsWith("/complexity-path")) return path ? { body: path } : { status: 404, body: {} };
    if (url.pathname === "/complexity-model") return withModel ? { body: complexityModel } : { status: 404, body: {} };
    if (url.pathname === "/weights") return { body: weights };
    if (url.pathname.startsWith("/claims/") && !url.pathname.endsWith("/cost-path") && claim) return { body: claim };
    if (url.pathname === "/claims") return { body: listResponse([listItem(1)]) };
    if (url.pathname === "/filters") return { body: { statuses: [], loss_types: [], adjusters: [], employers: [], claims_without_adjuster: 0 } };
    return { status: 404, body: {} };
  });
}

describe("Trained complexity model", () => {
  it("labels the banner with the trained complexity model", async () => {
    start(hrefFor.scorer);
    window.location.hash = hrefFor.scorer;
    render(<App />);
    expect(await screen.findByTestId("model-banner")).toHaveTextContent("Cost: baseline · Complexity: trained model");
  });

  it("shows each factor's name, sub-score and chance on claim detail", async () => {
    start(hrefFor.claim("ClaimNum 00042"), detail({ complexity: riskComplexity }));
    window.location.hash = hrefFor.claim("ClaimNum 00042");
    render(<App />);
    const card = await screen.findByRole("region", { name: "Complexity estimate" });
    for (const label of ["Long duration", "Heavy medical", "Time loss", "Escalation"]) {
      expect(within(card).getByText(label)).toBeInTheDocument();
    }
    expect(within(card).getByTestId("chance-duration")).toHaveTextContent("34% chance");
    expect(within(card).getByTestId("chance-time_loss")).toHaveTextContent("Already happened");
    expect(within(card).getByTestId("complexity-model-note")).toHaveTextContent("as known 90 days after injury");
    expect(within(card).getByText(/Escalation \(legal, rehab, impairment\): 5% chance/)).toBeInTheDocument();
    expect(within(card).queryByText(/\$/)).not.toBeInTheDocument();         // complexity carries no cost
  });

  it("keeps the lookup wording for lookup estimates", async () => {
    start(hrefFor.claim("ClaimNum 00042"), detail(), false);
    window.location.hash = hrefFor.claim("ClaimNum 00042");
    render(<App />);
    const card = await screen.findByRole("region", { name: "Complexity estimate" });
    expect(within(card).getByText("Legal risk")).toBeInTheDocument();
    expect(within(card).queryByTestId("chance-legal")).not.toBeInTheDocument();
    expect(within(card).queryByTestId("complexity-model-note")).not.toBeInTheDocument();
  });

  it("names the weights after the model's factors and shows its validation", async () => {
    start(hrefFor.settings);
    window.location.hash = hrefFor.settings;
    render(<App />);
    const card = await screen.findByRole("region", { name: "Complexity model" });
    expect(within(card).getByText(/tested on 1,500 closed claims injured in 2024/)).toBeInTheDocument();
    const rows = within(card).getAllByRole("row").slice(1).map((r) => r.textContent);
    expect(rows).toEqual(["Time loss30%0.731.000.97", "Escalation1%0.73—1.10"]);   // rate, AUC 0 / 30, calibration
    expect(await screen.findByLabelText("Escalation")).toBeInTheDocument();       // weight slider named after the factor
  });

  it("shows complexity at each day an open claim has reached, marking the current one", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "risk_factors", model_version: "2", supported: true,
      as_of_date: "2026-09-09", actual: null, rows: [pathRow(0, 52), pathRow(30, 61), pathRow(90, 58)] };
    start("", detail({ complexity: riskComplexity }), true, path);
    window.location.hash = hrefFor.claim("ClaimNum 00042");
    render(<App />);
    await screen.findByTestId("complexity-path-note");
    const card = screen.getByRole("region", { name: "Complexity over the claim's life" });
    const rows = within(card).getAllByRole("row").slice(1);
    expect(rows.map((r) => (r as HTMLTableRowElement).cells[0]!.textContent)).toEqual(["Intake", "Day 30", "Day 90(current)"]);
    expect(within(rows[0]!).getByText("(40% chance)")).toBeInTheDocument();
    expect(within(rows[1]!).getByText("(happened)")).toBeInTheDocument();
    expect(within(card).getByRole("columnheader", { name: "Escalation" })).toBeInTheDocument();
    expect(within(card).queryByTestId("complexity-actual")).not.toBeInTheDocument();
    expect(within(card).queryByText(/\$/)).not.toBeInTheDocument();          // no cost here
  });

  it("shows what actually happened on a closed claim", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "risk_factors", model_version: "2", supported: true,
      as_of_date: "2026-09-09", rows: [pathRow(0, 52, true), pathRow(30, 61, true)],
      actual: { time_loss: true, heavy_medical: false, long_duration: false, escalation: true } };
    start("", detail({ complexity: riskComplexity }), true, path);
    window.location.hash = hrefFor.claim("ClaimNum 00042");
    render(<App />);
    expect(await screen.findByTestId("complexity-path-note")).toHaveTextContent("never saw it");
    const actual = screen.getByTestId("complexity-actual");
    expect(Array.from((actual as HTMLTableRowElement).cells).map((c) => c.textContent))
      .toEqual(["What happened", "", "No", "No", "Yes", "Yes"]);              // long duration, heavy medical, time loss, escalation
  });

  it("shows a loading state while the complexity by day is calculated", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "risk_factors", model_version: "2", supported: true,
      as_of_date: "2026-09-09", actual: null, rows: [pathRow(0, 52), pathRow(30, 61)] };
    const calls = start("", detail({ complexity: riskComplexity }), true, path,
      [{ status: "queued" }, { status: "running" }, { status: "succeeded" }]);
    window.location.hash = hrefFor.claim("ClaimNum 00042");
    render(<App />);
    expect(await screen.findByText("Calculating complexity by day…")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Complexity over the claim's life" })).queryByRole("table"))
      .not.toBeInTheDocument();
    await screen.findByTestId("complexity-path-note");
    expect(screen.queryByText("Calculating complexity by day…")).not.toBeInTheDocument();
    expect(calls.filter((c) => c.pathname === "/jobs/9")).toHaveLength(3);
  });

  it("hides the per-day complexity table when its calculation fails", async () => {
    const calls = start("", detail({ complexity: riskComplexity }), true, undefined, [{ status: "failed", attempts: 3 }]);
    window.location.hash = hrefFor.claim("ClaimNum 00042");
    render(<App />);
    expect(await screen.findByText("Calculating complexity by day…")).toBeInTheDocument();
    await waitFor(() => expect(calls.some((c) => c.pathname === "/jobs/9")).toBe(true));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Complexity over the claim's life" })).not.toBeInTheDocument());
    expect(screen.getByRole("region", { name: "Complexity estimate" })).toBeInTheDocument();
  });

  it("hides the per-day complexity table for the lookup model", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "lookup", model_version: "1", supported: false,
      as_of_date: "2026-09-09", rows: [], actual: null };
    start("", detail(), false, path);
    window.location.hash = hrefFor.claim("ClaimNum 00042");
    render(<App />);
    await screen.findByRole("region", { name: "Complexity estimate" });
    expect(screen.queryByRole("region", { name: "Complexity over the claim's life" })).not.toBeInTheDocument();
  });
});
