// The dashboard with a trained (swappable) cost model. Synthetic fixtures only.
import { render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import App from "../App";
import { hrefFor } from "../lib/router";
import {
  analytics, analyticsGroup, detail, estimate, job, jobSequence, listItem, listResponse, mockBackend, trainedCostModel,
  weights,
} from "../test/fixtures";
import type { ClaimDetail, Job } from "../types/api";

const trainedEstimate = estimate(3, {
  cost: {
    low: 400, median: 2200, high: 30000, confidence: 61, dollar_year: 2026, mean: 6100,
    model: "payout_mixture", model_version: "feat_text_lean-1", snapshot_day: 90,
    details: { p_zero: 0.05, p_medical_only: 0.35, p_time_loss: 0.6 },
    reference_group: null, reference_level: null,
  },
});

const pathRow = (day: number, median: number, oos = false) => ({
  day, low: median / 4, median, high: median * 5, mean: median * 2,
  details: { p_zero: 0.1, p_medical_only: 0.5, p_time_loss: 0.4 }, out_of_sample: oos,
});

/** With ``calculating``, the path is first answered with 202 and a job that goes through those states. */
function start(hash: string, claim?: ClaimDetail, path?: object, calculating?: Partial<Job>[]) {
  const pathJob = calculating ? jobSequence(9, "claim_paths", calculating) : null;
  let ready = !pathJob;
  const calls = mockBackend((url) => {
    if (url.pathname === "/jobs/9" && pathJob) {
      const j = pathJob.next();
      ready = j.status === "succeeded";
      return { body: j };
    }
    if (url.pathname.endsWith("/cost-path") && !ready) {
      return { status: 202, body: { claim_number: "ClaimNum 00042", model: "payout_mixture", model_version: "x",
        job: job({ id: 9, type: "claim_paths", claims: 1 }) } };
    }
    if (url.pathname.endsWith("/cost-path")) return path ? { body: path } : { status: 404, body: {} };
    if (url.pathname === "/cost-model") return { body: trainedCostModel };
    if (url.pathname === "/weights") return { body: weights };
    if (url.pathname.startsWith("/claims/") && claim) return { body: claim };
    if (url.pathname === "/claims") return { body: listResponse([listItem(1, { cost_mean: 5000 })]) };
    if (url.pathname === "/filters") return { body: { statuses: [], loss_types: [], adjusters: [], employers: [], claims_without_adjuster: 0 } };
    if (url.pathname === "/analytics") {
      return { body: analytics((url.searchParams.get("group_by") ?? "employer") as "employer", [
        analyticsGroup("Synthetic Employer A", { total_predicted_median_cost: 100_000, total_predicted_mean_cost: 250_000,
          claims_with_predicted_mean: 10 }),
      ]) };
    }
    return { status: 404, body: {} };
  });
  window.location.hash = hash;
  render(<App />);
  return calls;
}

describe("Trained cost model", () => {
  it("labels the header banner with the trained cost model", async () => {
    start(hrefFor.scorer);
    expect(await screen.findByTestId("model-banner")).toHaveTextContent("Cost: trained model · Complexity: baseline");
    expect(screen.queryByText("Baseline · Early Data")).not.toBeInTheDocument();
    expect(await screen.findByRole("columnheader", { name: "Average" })).toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: /confidence/i })).not.toBeInTheDocument();
  });

  it("shows the average, the model and the snapshot day on an open claim", async () => {
    start(hrefFor.claim("ClaimNum 00042"), detail({ cost: trainedEstimate.cost }));
    const card = await screen.findByRole("region", { name: "Cost estimate" });
    expect(within(card).getByTestId("cost-mean")).toHaveTextContent("$6,100");
    expect(within(card).queryByText(/confidence/i)).not.toBeInTheDocument();
    expect(within(card).getByTestId("cost-model-note")).toHaveTextContent(
      "From the trained payout model (feat_text_lean-1), as known 90 days after injury.");
    // complexity stays its own estimate
    expect(within(await screen.findByRole("region", { name: "Complexity estimate" })).queryByText(/\$/)).not.toBeInTheDocument();
  });

  it("says a closed claim's estimate is out of sample, made as at intake", async () => {
    const cost = { ...trainedEstimate.cost, snapshot_day: 0 };
    start(hrefFor.claim("ClaimNum 00042"), detail({ cost, historical_costs: { has_financials: true, incurred_to_date: 5000, final_cost: 5000 } }));
    const card = await screen.findByRole("region", { name: "Cost estimate" });
    expect(within(card).getByTestId("cost-model-note")).toHaveTextContent("out of sample");
  });

  it("keeps lookup wording for older estimates made by the lookup tables", async () => {
    start(hrefFor.claim("ClaimNum 00042"), detail({ cost: { ...trainedEstimate.cost, model: "lookup", mean: null } }));
    const card = await screen.findByRole("region", { name: "Cost estimate" });
    expect(within(card).getByText(/From the lookup tables/)).toBeInTheDocument();
    expect(within(card).queryByTestId("cost-mean")).not.toBeInTheDocument();
  });

  it("locks the inflation rate, which this model applies when trained", async () => {
    start(hrefFor.settings);
    const slider = await screen.findByLabelText("Annual inflation rate");
    expect(await screen.findByTestId("inflation-note")).toHaveTextContent("train-cost-model");
    expect(slider).toBeDisabled();
  });

  it("shows the cost model's validation results on Model Settings", async () => {
    start(hrefFor.settings);
    const card = await screen.findByRole("region", { name: "Cost model" });
    expect(within(card).getByText(/tested on 1,500 closed claims injured in 2024/)).toBeInTheDocument();
    expect(within(card).getByText("166%")).toBeInTheDocument();
    expect(within(card).getByText("79%")).toBeInTheDocument();
  });

  it("adds the expected-cost total to Insights", async () => {
    start(hrefFor.insights);
    expect(await screen.findByTestId("i-expected")).toHaveTextContent("$250");
    expect(screen.getByText(/trained payout model estimates$/)).toBeInTheDocument();
  });

  it("shows the chance of each outcome", async () => {
    start(hrefFor.claim("ClaimNum 00042"), detail({ cost: trainedEstimate.cost }));
    const chances = await screen.findByTestId("outcome-chances");
    for (const [label, v] of [["Closes at $0", "5%"], ["Medical only", "35%"], ["Time loss", "60%"]]) {
      expect(within(chances).getByText(label!)).toBeInTheDocument();
      expect(within(chances).getByText(v!)).toBeInTheDocument();
    }
  });

  it("shows the estimate at each day an open claim has reached, marking the current one", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "payout_mixture", model_version: "x", supported: true,
      as_of_date: "2026-09-09", final_cost: null, rows: [pathRow(0, 3000), pathRow(30, 2500), pathRow(90, 2200)] };
    start(hrefFor.claim("ClaimNum 00042"), detail({ cost: trainedEstimate.cost }), path);
    await screen.findByTestId("cost-path-note");   // wait for the loaded table, not the loading card
    const card = screen.getByRole("region", { name: "Estimate over the claim's life" });
    const rows = within(card).getAllByRole("row").slice(1);
    expect(rows.map((r) => r.textContent?.split("$")[0])).toEqual(["Intake", "Day 30", "Day 90(current)"]);
    expect(within(rows[2]!).getByText("$2,200")).toBeInTheDocument();
    expect(within(card).queryByText("Final in range")).not.toBeInTheDocument();
  });

  it("compares each day's estimate with the final cost on a closed claim", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "payout_mixture", model_version: "x", supported: true,
      as_of_date: "2026-09-09", final_cost: 2000, rows: [pathRow(0, 9000, true), pathRow(30, 1500, true)] };
    start(hrefFor.claim("ClaimNum 00042"), detail({ cost: trainedEstimate.cost }), path);
    await screen.findByTestId("cost-path-note");   // wait for the loaded table, not the loading card
    const card = screen.getByRole("region", { name: "Estimate over the claim's life" });
    expect(within(card).getByTestId("cost-path-note")).toHaveTextContent("never saw it");
    const rows = within(card).getAllByRole("row").slice(1);
    expect(within(rows[0]!).getByText("No")).toBeInTheDocument();   // 2,250-45,000 misses 2,000
    expect(within(rows[1]!).getByText("Yes")).toBeInTheDocument();  // 375-7,500 contains 2,000
  });

  it("shows a loading state while the estimates by day are calculated", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "payout_mixture", model_version: "x", supported: true,
      as_of_date: "2026-09-09", final_cost: null, rows: [pathRow(0, 3000), pathRow(30, 2500), pathRow(90, 2200)] };
    const calls = start(hrefFor.claim("ClaimNum 00042"), detail({ cost: trainedEstimate.cost }), path,
      [{ status: "running" }, { status: "succeeded" }]);
    expect(await screen.findByText("Calculating estimates by day…")).toBeInTheDocument();
    const card = screen.getByRole("region", { name: "Estimate over the claim's life" });
    expect(within(card).getByRole("status")).toBeInTheDocument();
    expect(within(card).queryByRole("table")).not.toBeInTheDocument();
    await screen.findByTestId("cost-path-note");                                     // ready once the job succeeds
    expect(screen.queryByText("Calculating estimates by day…")).not.toBeInTheDocument();
    const rows = within(screen.getByRole("region", { name: "Estimate over the claim's life" })).getAllByRole("row");
    expect(rows).toHaveLength(4);
    expect(calls.filter((c) => c.pathname === "/jobs/9")).toHaveLength(2);
    expect(calls.filter((c) => c.pathname.endsWith("/cost-path"))).toHaveLength(2);  // loaded again after the job
  });

  it("hides the estimates by day when their calculation fails", async () => {
    const calls = start(hrefFor.claim("ClaimNum 00042"), detail({ cost: trainedEstimate.cost }), undefined,
      [{ status: "failed", attempts: 3, error: "RuntimeError" }]);
    expect(await screen.findByText("Calculating estimates by day…")).toBeInTheDocument();
    await waitFor(() => expect(calls.some((c) => c.pathname === "/jobs/9")).toBe(true));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Estimate over the claim's life" })).not.toBeInTheDocument());
    expect(screen.getByRole("region", { name: "Cost estimate" })).toBeInTheDocument();  // the rest of the page stays
  });

  it("hides the per-day table for models without one", async () => {
    const path = { claim_number: "ClaimNum 00042", model: "lookup", model_version: "1", supported: false,
      as_of_date: "2026-09-09", final_cost: null, rows: [] };
    start(hrefFor.claim("ClaimNum 00042"), detail(), path);
    await screen.findByRole("region", { name: "Cost estimate" });
    expect(screen.queryByRole("region", { name: "Estimate over the claim's life" })).not.toBeInTheDocument();
  });
});
