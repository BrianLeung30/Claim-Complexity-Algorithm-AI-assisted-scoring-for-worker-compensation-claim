# Expected-payout experiments

Everything to try with the current extract. Getting better data from Penser (payment and reserve
history, diagnosis codes, body part, dated events) is out of scope for now.

**References** every experiment is compared against:
- **R1:** the lookup tables (`models/baseline.py`)
- **R2:** the linear layer with no description (`train.py --no-text`), the current best model
- **R3:** the best result found so far

## Ground rules
- **Never used as inputs:** paid, reserve or incurred amounts; outcome columns (status, closure
  dates, `days_to_close`); counts of diary tasks or examiner activity.
- **Every input follows the day-by-day reveal simulation:** nothing is visible before the day it
  becomes known.
- **Results are summary numbers only,** written under `data/`. No rows or text are printed.
- **A change is adopted only if** it improves the headline measure (`miss_median`) averaged over
  the 3 test folds without making bias, coverage or ranking clearly worse.

## How to run
`experiments.py` is the shared harness. Register a new experiment in its `EXPERIMENTS` table,
then run it:

```bash
.venv/Scripts/python models/expected-payout-model/experiments.py list
.venv/Scripts/python models/expected-payout-model/experiments.py run <name> [<name> ...]
.venv/Scripts/python models/expected-payout-model/experiments.py compare   # -> data/experiments/summary.md
```

## Phase 0: Evaluation setup (done)

Implemented in `experiments.py`. R1, R2 and the frozen-description linear model are re-scored as
`lookup`, `linear_no_text` and `linear_text`.

**Finding:** the bias measure compared the total of the *median* predictions with total actual
cost. With costs this skewed, a median predictor always looks biased low.

**Fixed:** every model now also predicts the **average (expected) cost**, the right number for
reserves. `bias_ratio` uses it; the old median-based value is kept as `median_bias_ratio`.
- **Lookup:** the group's average cost.
- **Neural heads:** a second head trained with Poisson loss on dollars.
- **Trees:** a Tweedie model on dollars.

Every model is also tested to make sure a test claim's day-0 prediction can't change when its
later information (Loss Type, time loss, legal) changes.
| # | What | Why |
|---|---|---|
| 0.1 | Test on several past years in turn: train on claims injured up to year Y, test on closed claims injured in Y+1, for Y = 2022, 2023, 2024 | Long claims have had time to close, so later-day results are reliable. Averaging over 3 folds means one lucky split can't decide. |
| 0.2 | Report the same-claims view (each group of claims scored at every snapshot day) alongside the current one | Shows directly whether new information helps |
| 0.3 | One shared results table for every experiment: all measures by snapshot day, averaged over the folds | Makes experiments easy to compare |
| 0.4 | Re-score R1 and R2, plus the frozen-description linear model, under 0.1 | Puts the references on the same footing |

## Phase 1: Model architecture

Implemented as `lgbm` (1.1), `catboost` (1.2), `lgbm_per_day` (1.3), `nn_no_text` (1.4) and
`lookup_fair` (1.5). Trees use the same inputs and day-by-day reveal, minus the description.

**Result:** `lgbm_per_day` is the new best (R3). It is best or tied on the typical miss at every
day (178% / 150% / 162% / 165% / 175%), has the least biased average prediction, and gives
narrower ranges from day 30 on. `nn_no_text` is a close second. Gains over the linear layer are
modest (a few points, within the fold-to-fold spread) except at day 365 (175% vs 216%). Every
model beats the fair lookup at day 0 (193%). The original lookup's day-0 lead comes entirely from
Loss Type, so when Loss Type is really known (4.9) matters more than the model choice at day 0.
| # | What | Tests |
|---|---|---|
| 1.1 | LightGBM quantile model (10th / 50th / 90th percentile), same inputs and reveal simulation | Do trees beat the linear layer? |
| 1.2 | CatBoost quantile model with native categories | Is native category handling better than one-hot? |
| 1.3 | One model per snapshot day vs one model with day as an input | Does the cost pattern change enough over a claim's life to need separate models? |
| 1.4 | Small neural network (2 layers) on the same inputs | Was the linear layer's simplicity the problem, rather than the neural approach? |
| 1.5 | Lookup tables without `Loss Type` at day 0 | A fair version of R1 |

## Phase 2: Training method and target
| # | What | Tests |
|---|---|---|
| 2.1 | Two-part model: chance the claim becomes time-loss or expensive, then cost within each branch | Does modelling the two cost humps separately cut the misses? |
| 2.2 | Three-part model: chance of a $0 claim, then the two-part model | 561 closed claims cost $0 |
| 2.3 | Different loss functions: quantile vs Tweedie vs a log-scale loss | Which fits heavy-tailed costs best? |
| 2.4 | Sample weighting: equal per claim vs equal per snapshot day vs extra weight on recent years | Should recent claims or every day count more? |
| 2.5 | Rate of randomly hidden inputs during training: 0, 0.15, 0.3 | Does random hiding help? |
| 2.6 | Inflation adjustment on vs off, using a trial rate (not an approved one) | Does expressing older years in today's dollars help? |

**Result (Phase 2):** `three_part_drop0` (2.2 + 2.5) is the new best (R3). Its typical miss
matches `lgbm_per_day` within noise (181% / 154% / 159% / 165% / 171%), but it fixes the other
problems:
- **Average prediction:** bias 0.93–1.03 at every day, against 0.73–0.95.
- **Ranges:** 79–82% inside, on the 80% target, against 71–76%.
- **Range width:** narrower from day 30 on (high ÷ low 28–30× against 34–54×).

Other results:
- **Two-part without a $0 part, and plain log-scale L2, are worse.** The 561 claims closed at $0
  distort a log-scale model unless they get their own part.
- **Tweedie with a ratio range** hits coverage but with wider ranges and a worse day-0 miss.
- **Weighting (2.4) and the trial trend (2.6)** change little.
- **Random hiding (2.5) does not help.** Turning it off is slightly better from day 90 on.
- **Average-prediction bias swings by test year** (about 0.75 for 2023 and 1.7–1.9 for 2025, for
  every model). A trend doesn't explain it. The 2025 test claims are the ones that closed fast
  and cheap, so the latest year's bias is unreliable until those claims mature.

## Phase 3: Ranges
| # | What | Tests |
|---|---|---|
| 3.1 | Conformal calibration for each snapshot day | Do ranges hit 80%, and how wide must they be? |
| 3.2 | Conformal calibration by group (medical-only vs time-loss) | Do ranges fit both kinds of claim? |

Implemented as `conf_day` (3.1) and `conf_group` (3.2). 20% of the training claims are held out for
calibration, picked at random (or from the newest training year, `*_latest`). The low and high ends
are shifted on the log scale until 10% of calibration claims fall below and 10% above. For 3.2,
groups are thirds of the predicted cost at day 0 (`Claim Type` is effectively one value) and
medical-only / time-loss from day 30. `calib_control` holds the same claims out without using them.
The results now also show coverage per test year and by kind of claim (final time-loss status).

**Result (Phase 3): not adopted. R3 stays `three_part_drop0`.**
- **R3's ranges already fit both kinds of claim.** Inside the range: medical-only 79–85%,
  time-loss 79–81% from day 30. The one weak spot is time-loss claims at day 0 (73%).
- **Holding out 20% of claims costs more than calibration gains.** With the same claims held out,
  bias rises from 0.93–1.03 to 1.04–1.18, the miss worsens at day 90 (166% vs 159%) and day 365
  (190% vs 171%), and ranges widen. Calibration then moves coverage by only 1–2 points.
- **Calibrating by group** lifts day-0 time-loss coverage only from 74% to 76%, and makes the day-0
  range wider (87× vs 66×).
- **Calibration claims from the newest year** are no better than a random draw.
- **On plain quantile LightGBM** calibration does fix coverage (71–76% to 79–82%), but its ranges
  are about twice as wide as R3's (57–76× vs 28–30× from day 30). The three-part model gets
  calibrated ranges for free, with no claims held out.
- **Coverage per test year** stays within 75–86% for R3. The swings follow the test year's
  maturity (the same truncation as the bias), not a calibration problem.

## Phase 4: Features (columns already in the extract)
| # | What | Tests |
|---|---|---|
| 4.1 | Remove one input group at a time | Which inputs matter? Remove the ones that don't. |
| 4.2 | Text keyword flags: surgery, fracture, back or spine, head, laceration, amputation, multiple body parts | Do targeted text signals beat no text? |
| 4.3 | Text topics: word-count features reduced to about 20 numbers | A middle ground between keywords and full embeddings |
| 4.4 | BERT embeddings squeezed from 768 numbers to about 16 | Does the BERT signal help once the noise is removed? |
| 4.5 | Text labels (body part, severity, mechanism of injury) from a small language model running locally | The richest text signal. Only if 4.2–4.4 show text matters. Must not use an outside API. |
| 4.6 | Typical cost of similar earlier claims (same employer, cause or nature), from earlier claims only | Lookup-table knowledge as model inputs |
| 4.7 | More from existing columns: `Tier 3`/`Tier 4`, `Department Name`, injury day of week and weekend, injury-to-entry lag | Small gains from unused columns |
| 4.8 | Claimant's earlier claims in more detail: cost and time-loss, only on claims closed before this injury | Does a worker's history predict their cost? |
| 4.9 | Sensitivity of the timing guesses: `Loss Type` and time-loss known at day 7 or 14 instead of 30 | How much do results depend on those guesses? |

Implemented on R3 as `without_<input>` (4.1), `feat_<set>` (4.2–4.8), `timing_<day>` (4.9, with
extra snapshot days 7 and 14) and combinations (`feat_text`, `feat_bert_topics`, `feat_text_lean`,
`feat_text_history`). Topics and compressed BERT are fitted on each fold's training claims only.
Cost histories use only claims closed before the claim's injury date. 4.5 was tried and parked (see below).

**Result (Phase 4): `feat_text_lean` is the new best (R3).** It is R3 plus topics and compressed
BERT, without the insured, claim type and legal inputs.
- **Typical miss:** 176% / 148% / 155% / 155% / 159%, against 181% / 154% / 159% / 165% / 171%.
  That's 7 points better on average, and better in every test year (−12, −4 and −14 points).
- **Other measures:** bias stays 0.93–1.04, ranges are narrower (25–28× from day 30), and ranking
  is unchanged.
- **Coverage is slightly low:** 77–80% against the 80% target. Accepted for now.

**Text helps once it is compressed.** Each text set alone improves the average miss:
- compressed BERT −4 points, topics −3, keywords −2;
- the full 768-number embedding hurt, because of its noise.

That made 4.5 (labels from a language model) worth trying.

**4.5 tried and parked.** `llm_labels.py` labels descriptions with Qwen2.5-1.5B-Instruct (Apache-2.0),
running locally on the CPU. It stores label codes only, never text.
- **Free-text answers (200-text pilot, stopped at 128 when the computer ran low on memory):**
  - 14 s per text, about 37 h for every description.
  - Only 57% of replies fully valid.
  - It invents details: surgery marked for 18 claims, none with a surgery word; fracture for 17
    claims, only 1 mentioning a fracture.
- **Scored answers (50 texts):** three labels, the answer being the allowed letter the model
  scores highest.
  - 100% valid, but 5.5 s per text (about 14 h in total).
  - The model picks letters that match a word's initial: every knee claim was labelled
    leg/ankle/foot (K), and falls were labelled vehicle (F).
- **Conclusion:** a model small enough for this laptop is too weak for the task.
- **Revisit with a larger model on AWS.** The script is ready for that, and also has a Claude
  backend (third party: sanitized, approved data only).

**Which inputs matter (4.1):**
- **Time-loss** matters most: removing it costs 9 points on average, 18 at day 180.
- **Then** Loss Nature (+5), Loss Cause (+4), tenure (+3) and entry lag (+2).
- **`Claim Type` and legal** change nothing (identical results), so they're removed.
- **Insured (employer)** slightly hurts (removing it gains 3 points), likely noise from 62 employers.

**Other feature sets:**
- **Group cost histories (4.6)** add no accuracy and push bias up (1.06–1.19).
- **More columns (4.7):** no net gain.
- **Claimant history (4.8):** about 1 point, within noise.

**Timing of Loss Type (4.9) matters a lot at day 0:**
- If Loss Type and time-loss were known at intake, the day-0 miss would drop from 181% to 144%,
  and ranking from 0.32 to 0.57.
- Known at day 7 or 14 instead, the miss is 145–147% from that day.
- Later days are unaffected.

**Day-0 accuracy depends mainly on when Penser actually records Loss Type.** That's worth asking
them, since it can't be told from the extract.

## Phase 5: Combining models
| # | What | Tests |
|---|---|---|
| 5.1 | Average the best tree model with the lookup tables | Do they make different mistakes that cancel out? |
| 5.2 | Average several tree models trained with different random settings | Is there a cheap stability gain? |

Implemented as `exp_blend`. It averages members' low / median / high on the log scale and their
average-cost predictions in dollars. Weights are fixed in advance, never tuned on test claims.
Experiments: `blend_lookup_25`, `blend_lookup_50`, `blend_nn_25`, `seeds_5` and
`seeds_5_lookup_25`.

**Result (Phase 5): nothing adopted. R3 stays `feat_text_lean`.**

| | Change in typical miss (points, average over days) | Per test year (2023 / 2024 / 2025) |
|---|---|---|
| 25% fair lookup | +6 | +2 / +10 / +13 |
| 50% fair lookup | +20 | +13 / +30 / +30 |
| 25% 2-layer network | −4 pooled | −4 / −2 / +6 |
| 5 random seeds | 0 | +1 / 0 / +3 |

- **The lookup tables make it worse.** Their ranges are wide and their later-day estimates are
  poor (343% at day 365), so blending them in only adds error.
- **The network blend** looks 4 points better pooled, but averages about 0 over the three test
  years and is worse for 2025. Its average prediction also runs lower at later days (bias 0.86–0.90
  against 0.93–0.94), and its ranges are wider. Not a clear win.
- **Averaging 5 seeds** gives no gain, so the model is already stable. Seed-to-seed differences of
  a few points show the noise level. That makes Phase 4's 7-point gain, consistent across all three
  test years, a real one.

## Dependencies and cost
- **Phase 0 comes first.** Without it, results from the other phases can't be trusted.
- **Phases 1 and 2 decide the main model.** Phases 3–5 then build on the winner.
- **Packages:** 1.1 needs `lightgbm` and 1.2 needs `catboost`. 4.5 needs a local language model (several GB, slow on CPU).
- **Time on the laptop:** everything except 4.4 and 4.5 should take seconds to minutes per run. 4.4 reuses the cached embeddings. 4.5 could take hours.
