// Response types mirroring backend/api.py exactly. Nullable fields are null when the
// backend has no value (for example claims without a financial record).

export interface Pagination {
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

/** GET /claims item */
export interface ClaimListItem {
  claim_number: string;
  status: string | null;
  adjuster: string | null;
  employer: string | null;
  loss_type: string | null;
  injury_date: string | null; // YYYY-MM-DD
  complexity_score: number | null;
  cost_low: number | null;
  cost_median: number | null;
  cost_high: number | null;
  cost_confidence: number | null;
  /** Average (expected) cost; null when the cost model gives none. */
  cost_mean?: number | null;
  subscores: Subscores | null;
}

export interface ClaimListResponse {
  items: ClaimListItem[];
  pagination: Pagination;
}

export interface Subscores {
  duration: number | null;
  medical_intensity: number | null;
  time_loss: number | null;
  legal: number | null;
}

export interface ComplexityEstimate {
  score: number | null;
  subscores: Subscores;
  reasons: string[];
  /** Which complexity model made this estimate, e.g. "lookup" or "risk_factors". */
  model?: string | null;
  model_version?: string | null;
  /** Days after injury the complexity was estimated as of (0 = intake). */
  snapshot_day?: number | null;
  /** Extra outputs: e.g. p_time_loss (chance, 0-1) and known_time_loss (already happened). */
  details?: Record<string, number | boolean> | null;
}

export interface CostEstimate {
  low: number | null;
  median: number | null;
  high: number | null;
  confidence: number | null;
  dollar_year: number | null;
  /** Average (expected) cost; null when the cost model gives none (e.g. lookup tables). */
  mean?: number | null;
  /** Which cost model made this estimate, e.g. "lookup" or "payout_mixture". */
  model?: string | null;
  model_version?: string | null;
  /** Days after injury the cost was estimated as of (0 = intake). */
  snapshot_day?: number | null;
  /** Extra model outputs, e.g. p_zero / p_medical_only / p_time_loss (chance of each outcome, 0-1). */
  details?: Record<string, number> | null;
  reference_group: string | null;
  reference_level: string | null;
}

/** One record in GET /claims/{n} history */
export interface EstimateRecord {
  estimate_id: number;
  estimated_at: string | null; // ISO 8601 UTC, ends in Z
  weights_version: number;
  complexity: ComplexityEstimate;
  cost: CostEstimate;
}

export interface ClaimInfo {
  claim_number: string;
  status: string | null;
  adjuster: string | null;
  employer: string | null;
  insured_division: string | null;
  tier_2: string | null;
  loss_type: string | null;
  loss_cause: string | null;
  loss_nature: string | null;
  injury_date: string | null;
  injury_year: number | null;
  /** Accident description (identifiers masked). Absent when the backend hides descriptions. */
  description?: string | null;
  loss_agent?: string | null;
}

export interface HistoricalCosts {
  has_financials: boolean;
  incurred_to_date: number | null;
  final_cost: number | null;
}

/** GET /claims/{claim_number} */
export interface ClaimDetail {
  claim: ClaimInfo;
  historical_costs: HistoricalCosts;
  complexity: ComplexityEstimate | null;
  cost: CostEstimate | null;
  latest_estimate: { estimate_id: number; estimated_at: string | null; weights_version: number } | null;
  history: EstimateRecord[]; // previous estimates only, newest first
}

export interface SettingEntry<T = number> {
  value: T;
  source: string;
  approved_by: string;
  note?: string;
}

/** GET /weights */
export interface WeightsResponse {
  version: number;
  updated_at: string | null;
  complexity_weights: {
    duration: SettingEntry;
    medical_intensity: SettingEntry;
    time_loss: SettingEntry;
    legal: SettingEntry;
  };
  annual_inflation_rate: SettingEntry;
  cost_range_percentiles: { low: SettingEntry; high: SettingEntry };
  limits: { complexity_weight_min: number; annual_inflation_rate_min: number; annual_inflation_rate_max: number };
}

export type WeightKey = "duration" | "medical_intensity" | "time_loss" | "legal";
export type Weights = Record<WeightKey, number>;

/** PUT /weights body: only changed settings are sent. */
export type WeightsUpdate = Partial<Weights> & { annual_inflation_rate?: number };

export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";
export type JobType = "recalculate" | "estimate_batch" | "claim_paths";

/** What a finished job wrote (backend/worker.py), e.g. how many claims a recalculation covered. */
export interface JobResult {
  claims_recalculated?: number;
  [key: string]: unknown;
}

/** GET /jobs/{id}: work the backend runs outside the request (a recalculation, a batch, over-time paths). */
export interface Job {
  id: number;
  type: JobType;
  status: JobStatus;
  attempts: number;
  max_attempts: number;
  claims: number | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  retry_at: string | null;
  /** Short failure summary; never contains claim values. */
  error: string | null;
  replaced_by: number | null;
  weights_version: number | null;
  models: { cost: { name: string; version: string } | null; complexity: { name: string; version: string } | null };
  result: JobResult | null;
}

/** PUT /weights response (202): the settings are saved; the recalculation runs as a job. */
export interface WeightsUpdateResponse {
  settings: WeightsResponse;
  job: Job;
}

/** 202 from an over-time path endpoint while the backend calculates it. */
export interface PathPending {
  claim_number: string;
  model: string;
  model_version: string;
  job: Job;
}

/** One row of GET /claims/{n}/cost-path: the estimate as known at one snapshot day. */
export interface CostPathRow {
  day: number;
  low: number | null;
  median: number | null;
  high: number | null;
  mean: number | null;
  details: Record<string, number> | null;
  out_of_sample: boolean;
}

/** GET /claims/{claim_number}/cost-path */
export interface CostPath {
  claim_number: string;
  model: string;
  model_version: string;
  supported: boolean;
  as_of_date: string;
  final_cost: number | null;
  rows: CostPathRow[];
}

/** One row of GET /claims/{n}/complexity-path: the complexity as known at one snapshot day. */
export interface ComplexityPathRow {
  day: number;
  score: number | null;
  subscores: Partial<Record<WeightKey, number>>;
  details: Record<string, number | boolean> | null;
  out_of_sample: boolean;
}

/** GET /claims/{claim_number}/complexity-path */
export interface ComplexityPath {
  claim_number: string;
  model: string;
  model_version: string;
  supported: boolean;
  as_of_date: string;
  rows: ComplexityPathRow[];
  /** For closed claims: which factors actually happened (keyed by factor, e.g. time_loss). */
  actual: Record<string, boolean> | null;
}

/** GET /complexity-model: the complexity model in use (summary numbers only). */
export interface ComplexityValidation {
  n: number;
  positives: number;
  observed_rate: number;
  mean_predicted: number;
  predicted_over_observed: number | null;
  auc: number | null;
  ece: number;
}

export interface ComplexityModelInfo {
  name: string;
  version: string;
  slot_labels: Partial<Record<WeightKey, string>>;
  needs_training: boolean;
  as_of_date: string;
  description?: string;
  trained_at?: string | null;
  report: {
    validation_year?: number;
    test_claims?: number;
    production_train_claims?: number;
    by_factor?: Record<string, Record<string, ComplexityValidation>>;
  };
}

/** GET /cost-model: the cost model in use (summary numbers only). */
export interface CostModelValidationDay {
  n: number;
  miss_median: number | null;
  share_inside_range: number | null;
  bias_ratio: number | null;
  range_width_median?: number | null;
  rank_correlation?: number | null;
}

export interface CostModelInfo {
  name: string;
  version: string;
  supports_live_inflation: boolean;
  needs_training: boolean;
  as_of_date: string;
  description?: string;
  dollar_year?: number | null;
  trained_at?: string | null;
  report: {
    validation_year?: number;
    train_claims?: number;
    test_claims?: number;
    production_train_claims?: number;
    inflation_rate?: number;
    by_day?: Record<string, CostModelValidationDay>;
  };
}

export type GroupBy = "employer" | "tier_2" | "loss_cause" | "injury_year";

export interface AnalyticsGroup {
  group: string | number | null;
  claim_count: number;
  claims_with_estimates: number;
  average_complexity: number | null;
  total_predicted_median_cost: number | null;
  /** Sum of average (expected) costs; null when no claim in the group has one. */
  total_predicted_mean_cost?: number | null;
  claims_with_predicted_mean?: number;
  claims_with_financials: number;
  total_incurred_to_date: number | null;
  closed_claims_with_final_cost: number;
  total_final_cost: number | null;
}

/** GET /analytics */
export interface AnalyticsResponse {
  group_by: GroupBy;
  preview_weights: Weights | null;
  definitions: Record<string, string>;
  groups: AnalyticsGroup[];
}

export interface ThresholdEntry {
  value: number;
  source: string;
  approved_by: string;
  note?: string;
}

export interface WorkloadRow {
  adjuster: string | null;
  unassigned: boolean;
  assigned_claims: number;
  total_complexity: number;
  average_complexity: number | null;
  high_complexity_claims: number;
  workload_warning: boolean;
  warning_reasons: string[];
}

/** GET /workload */
export interface WorkloadResponse {
  statuses_included: string[];
  team_median_total_complexity: number;
  thresholds: {
    high_complexity_threshold: ThresholdEntry;
    warning_load_ratio: ThresholdEntry;
    warning_high_claims: ThresholdEntry;
  };
  preview_weights: Weights | null;
  adjusters: WorkloadRow[];
}

/** GET /filters */
export interface FilterOptions {
  statuses: string[];
  loss_types: string[];
  adjusters: string[];
  employers: string[];
  claims_without_adjuster: number;
}

export type SortBy = "complexity" | "cost" | "injury_date";
export type SortOrder = "asc" | "desc";

export interface ClaimQuery {
  search: string;
  status: string;
  loss_type: string;
  adjuster: string;
  employer: string;
  sort_by: SortBy;
  order: SortOrder;
  page: number;
  page_size: number;
}
