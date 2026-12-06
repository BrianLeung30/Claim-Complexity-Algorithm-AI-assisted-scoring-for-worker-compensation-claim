# Expected-payout model (baseline)

Predicts a claim's final cost (`Total Incurred`, closed claims) as a low / median / high range.
This is a **cost** model only. It does not read or produce the complexity score.

- **Encoder:** `llmware/industry-bert-insurance-v0.1` (Apache-2.0, BERT-base sentence embedder),
  pinned to a fixed revision and **frozen**. It embeds the accident description plus loss agent.
- **Trained part:** one linear layer over `[text embedding, structured features]` with three
  outputs, the 10th / 50th / 90th percentiles of `log1p(cost)`, fitted with pinball (quantile)
  loss. The percentiles come from `config/weights.yaml`, the same ones the lookup baseline uses.
- **Inputs:** `data/clean/features.parquet` and `data/clean/diary_tasks.parquet`, so run
  `cli.py all` first.

## Simulating what is known when

Each feature block has a day (after injury) when it becomes known. A claim is viewed at snapshot
days 0, 30, 90, 180 and 365. Blocks that aren't known yet are hidden (zeros, with a "known"
indicator set to 0). A claim only counts at day *t* if it was still open then.

| Known from | Blocks |
|---|---|
| Day 0 (intake) | Claim Type, Loss Cause, Loss Nature, Insured Name / Division, Tier 2, reporting lag, entry lag, tenure at injury, prior claims, injury year and season, description embedding |
| Day 30 | Loss Type, time loss (any indemnity paid) |
| Day 30+, by date | Legal / BIIA / attorney involvement, revealed once the earliest legal diary task's due date has passed |
| Always | The snapshot day itself |

During training each claim is shown at one random eligible snapshot per epoch, and every block
is also hidden at random (`--drop-prob`, default 0.15) to mimic incomplete intake. Validation
and test use every eligible snapshot with nothing randomly hidden.

These timings are assumptions. Adjust them in `BLOCKS` at the top of `train.py`.

Never used as features:
- **Paid, reserve and incurred amounts.** They are the target on closed claims, and the extract
  only holds their final values.
- **Outcome columns** (status, closure dates, `days_to_close`). These decide eligibility only.
- **Counts of diary tasks or examiner activity.**
- **Birth Date.** It is tokenized in the extract, so no age can be derived.

## Running

```bash
# once: CPU build of torch, then the extras
.venv/Scripts/python -m pip install torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu
.venv/Scripts/python -m pip install -r models/expected-payout-model/requirements.txt

.venv/Scripts/python models/expected-payout-model/train.py          # all defaults
.venv/Scripts/python models/expected-payout-model/train.py --help   # options
```

On macOS / Linux use `.venv/bin/python`. `--device auto` picks CUDA, then Apple MPS, then CPU.

### Variants

| Command | What it does | Time on the dev laptop CPU |
|---|---|---|
| *(default)* | Frozen encoder, trains the linear layer only | ~6 min first run, seconds after (cached embeddings) |
| `--no-text --out-dir data/models/expected_payout_no_text` | Leaves the description out, to measure what the text adds | seconds |
| `--lora --out-dir data/models/expected_payout_lora` | Trains the frozen-encoder layer first, then fine-tunes LoRA adapters (r=8 on query/value in all 12 layers) together with the layer for `--lora-epochs` (default 3). Keeps the best epoch on validation. | ~17 min per epoch |

A LoRA run also reports `model_before_lora` in `metrics.json` (the same layer before fine-tuning)
and saves the adapter to `lora_adapter/` next to `model.pt`. LoRA needs `peft`
(in `requirements.txt`).

The first run downloads the encoder (about 440 MB) and embeds every description. The embeddings
are cached in `data/clean/embeddings/`, keyed by text hash, so later runs only train the layer.

## Outputs (`data/models/expected_payout/`, gitignored)

- `model.pt`: layer weights plus everything needed to rebuild features (vocabularies, scaling,
  block layout, snapshot days).
- `metrics.json`: results on the test set at each snapshot day, for this model and the lookup
  baseline on the same claims. It also records split sizes, training stats, timings and the run
  configuration.

### Measures in `metrics.json`

Dollar errors grow with claim size, so they can't be compared across snapshot days. These
measures don't depend on scale. Both sides are floored at $50 so $0 claims don't break the ratios.

| Measure | Meaning | Better |
|---|---|---|
| `miss_median` | **Headline.** Typical symmetric miss, max(actual/pred, pred/actual) − 1. 1.0 means off by 2×, either way. | lower |
| `share_missed_over_50pct` / `_100pct` | Share of claims missed by more than 1.5× / 2× | lower |
| `miss_vs_prediction_median` | Typical \|actual − pred\| / pred ("we said $X, missed by Y%"). Median only, because over-predictions can't score above 100%. | lower |
| `total_dollar_error_share` | Total dollars missed ÷ total actual dollars. Big misses count more. | lower |
| `bias_ratio` | Total predicted ÷ total actual. Below 1 under-reserves, above 1 over-reserves. | near 1.0 |
| `share_inside_range` | Share of actual costs inside low–high | near 0.80 |
| `range_width_median` | Typical high ÷ low. Keeps coverage honest. | lower |
| `rank_correlation` | Spearman correlation: does it order claims from cheap to expensive correctly? | higher |

The test set matches the lookup baseline's holdout: closed claims injured in or after
`holdout_injury_year`. Training uses earlier claims, with 15% held out for early stopping.
The script refuses to write inside the repo anywhere except `data/`.

## Cloud

Paths, device and batch sizes are all arguments, and nothing is tied to Windows. The data is
confidential and, under the project rules, stays on this machine. **Running in the cloud needs
Penser's approval for where the data may go before anything is uploaded.**

## Local demo
A small web page for showing the selected model (`feat_text_lean`, built by `cost_model.py`):

```bash
.venv/Scripts/python models/expected-payout-model/demo.py      # Windows; .venv/bin/python elsewhere
```

It trains on claims injured before 2024 (about 20 seconds), then opens http://127.0.0.1:8050.
- **Accuracy table:** the model's accuracy on the held-out 2024 claims, by snapshot day.
- **Held-out claims tab:** pick or search a 2024 claim (or press Random claim). It shows the
  predicted range at each day next to the claim's actual final cost, the chance of $0, medical
  only and time loss, and what the model knew on each day.
- **Try a claim tab:** type in a made-up claim, including a description, and get its predicted
  range. The first prediction loads Industry-BERT, which takes a few seconds.

Options:
- `--holdout-year 2023` changes the held-out year.
- `--port` changes the port.
- `--no-browser` stops it from opening the browser.
- `--show-descriptions` shows real claims' descriptions, which are hidden by default. They stay
  local either way, but take care when screen sharing.

The server binds to 127.0.0.1 only, and the page loads nothing from the internet.
