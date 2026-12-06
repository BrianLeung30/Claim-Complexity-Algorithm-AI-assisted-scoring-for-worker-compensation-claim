# Complexity model: design and results

Status as of Dec 3, 2026. Code: `complexity_model.py` (labels and model) and `complexity_eval.py`
(validation). Results come from `complexity_eval.py` on the current extract. Summary numbers only.

## Design
- **Factors:** each complexity factor is the predicted chance of an outcome, with one LightGBM
  classifier per factor and snapshot day (0/30/90/180/365 days after injury).

  | Factor | Outcome label (closed claims with a known cost) | Share of closed claims |
  |---|---|---|
  | `time_loss` | Indemnity (wage replacement) paid | 33.5% |
  | `heavy_medical` | Medical paid above $5,000 (placeholder threshold) | 14.8% |
  | `long_duration` | Open more than 365 days | 18.4% |
  | `escalation` | Any of: legal / BIIA / attorney task, vocational rehab paid, PPD or impairment task, independent medical exam task | about 1.5% |

- **Escalation is pooled:** litigation alone is in only 29 closed claims (0.4%), too rare to
  learn, so it is combined with the other rare signals. Reopening can't be labelled at all:
  closed claims carry no reopen history.
- **Inputs:** the same as the selected cost model (intake fields, the day-by-day reveal, and
  description topics plus compressed Industry-BERT). Never touch points: diary task wording
  defines the escalation label only, never an input.
- **Cost stays separate:** the model never reads the cost model or its outputs.
- **Factors settled by the scoring day are certain, not predicted:**
  - time loss is recorded from day 30;
  - legal involvement counts once its first task is due;
  - a claim still open at day 365 has run over a year.
- **Sub-scores:** a factor's chance is ranked against claims at the same snapshot day, giving
  0–100: "complex for a claim this old".
  - This puts rare and common factors on the same scale; the chance itself is shown alongside.
  - Ties take the middle rank, so a factor every claim at that stage shares scores 50. For example,
    at day 365 every open claim has been open a year.
  - Ranking against new claims instead pushed long-open claims to the top: 58% of open claims
    scored 75 or above.
- **Overall score:** the weighted average of the four sub-scores, using the existing weights in
  `config/weights.yaml`. Long duration fills the duration slot, heavy medical the
  medical-intensity slot, and escalation the legal slot.

## Validation
Train on claims injured before year Y, test on closed claims injured in Y, for Y = 2023, 2024 and
2025, pooled.

**Ranking (AUC) by factor, against the current lookup-table sub-scores.** At intake the lookup
tables are run without Loss Type, as the model is, since Loss Type almost exactly encodes time
loss.

| Factor | Model at intake | Lookup at intake | Model at day 30 | Lookup at day 30 |
|---|---|---|---|---|
| Time loss | 0.71 | 0.63 | known (1.00) | 0.98 |
| Heavy medical | 0.70 | 0.65 | 0.82 | 0.75 |
| Long duration | 0.78 | 0.64 | 0.83 | 0.72 |
| Escalation | 0.73 | 0.60 | 0.74 | 0.57 |

**Overall score against realized complexity.** Realized complexity is how many of the four
outcomes a closed claim actually had (60% had none; 14% had two or more).

| | Model | Lookup |
|---|---|---|
| Intake: Spearman | 0.34 | 0.22 |
| Intake: AUC for 2+ outcomes | 0.70 | 0.63 |
| Day 30: Spearman | 0.74 | 0.66 |
| Day 30: AUC for 2+ outcomes | 0.89 | 0.83 |

**Calibration** (mean predicted chance ÷ observed rate, without the newest test year):
- time loss 1.07 at intake;
- heavy medical 0.95–0.99;
- long duration 1.14–1.17, somewhat high;
- escalation 1.01–1.19.

Including 2025, long duration reads about 1.35, because only 2025's short claims have closed so
far (the same young-year effect as the cost model).

**Group checks:**
- **Calibration across loss-cause groups** (100+ claims each): the median group ratio is
  1.03–1.42 by factor, but a few groups are over-predicted by up to 3–4×.
- **Calibration across employer groups:** a tighter spread, 0.71–2.17.
- **Touch points:** the overall score's correlation with the number of diary tasks is 0.03.

## Known limitations
- **No ground truth for complexity:** realized outcomes are a proxy. An examiner review
  (comparing claim pairs) is still to be arranged with Penser.
- **Rare factors are pooled:** litigation, PPD, settlement and return-to-work need the diary
  notes or Penser fields before they can stand alone.
- **Placeholders pending Penser:** the heavy-medical threshold ($5,000) and the factor weights
  (25% each).
- **Some loss-cause groups are over-predicted** (see Group checks above).

## In the dashboard
- **Model:** `risk_factors` in `config/models.yaml`, trained with `python cli.py train-complexity-model`.
- **Validation on 2024 claims (the promotion check):**
  - ranking: AUC 0.69–0.84 by factor and day (time loss is certain from day 30);
  - calibration (predicted ÷ observed): 0.90–1.13, except long duration at 1.35–1.51. Part of that
    is truncation: 2024 claims still open after a year aren't in the closed test set yet.
- **Effect on open claims:** with sub-scores ranked against claims of the same age, open claims
  spread across the scale (median 50; the middle 80% score 25–71).
  - Only 4% (55 claims) reach the workload board's high threshold of 75, and one adjuster gets
    the "15+ high claims" warning. Under the lookup tables it was 28%.
  - The threshold (75) is still a placeholder pending Penser. Under this scale it now means
    roughly the top 5% for their age.
