"""Expected-payout baseline: frozen Industry-BERT-Insurance text embeddings + one trainable
linear regression layer that predicts the final cost (Total Incurred) of a claim.

This is a COST model only. It never reads or produces the complexity score.

Simulating what is known when
-----------------------------
Every feature belongs to a block with the day (after injury) it becomes known. A claim is
viewed at snapshot days (default 0, 30, 90, 180, 365). At day t:
  * blocks not yet available are set to "unknown" (all zeros, including the block's
    own "known" indicator column);
  * a claim is only used at day t if it was still open at day t (days_to_close > t), since a
    claim that already closed no longer needs a prediction;
  * the snapshot day itself is a feature, so the model learns that surviving longer means
    a bigger claim.
During training each claim is shown at one randomly chosen eligible snapshot per epoch, and
each block is also dropped at random (``--drop-prob``) to mimic incomplete intake data.
Validation and test are evaluated at every eligible snapshot with no random dropping.

Money columns (paid, reserves, incurred) are never features: on closed claims they are the
target itself, and only their final values exist in the extract (no history). Outcome
columns (status, closure date, days_to_close) are used only to decide eligibility.

Only the linear layer is trained. The encoder is frozen and its embeddings are cached under
the clean-data directory (gitignored), so later runs skip the encoder entirely.

Logging reports counts and metrics only; no text or rows from the data are printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from models import baseline  # noqa: E402
from pipeline.features import LEGAL_PATTERN  # noqa: E402

log = logging.getLogger("expected_payout")

MODEL_ID = "llmware/industry-bert-insurance-v0.1"
MODEL_REVISION = "f699a96ee968eaa5c656532f481ee70e0450901c"  # pinned for reproducibility
DEFAULT_STAGES = (0, 30, 90, 180, 365)

EmbedFn = Callable[[list[str]], np.ndarray]


# ----------------------------------------------------------------------------- feature blocks
@dataclass(frozen=True)
class Block:
    name: str
    kind: str            # categorical | numeric | season | embedding | legal
    source: str          # column in the prepared frame
    available_from: int  # days after injury when the block becomes known
    log1p: bool = False  # numeric only: log1p before standardising


# Availability assumptions. Adjust here; everything else follows.
BLOCKS: tuple[Block, ...] = (
    # Intake: on the First Report of Injury or set when the claim is entered.
    Block("claim_type", "categorical", "Claim Type", 0),
    Block("loss_cause", "categorical", "Loss Cause", 0),
    Block("loss_nature", "categorical", "Loss Nature", 0),
    Block("insured", "categorical", "Insured Name", 0),
    Block("division", "categorical", "Insured Division", 0),
    Block("tier2", "categorical", "Tier 2", 0),
    Block("reporting_lag", "numeric", "reporting_lag_days", 0, log1p=True),
    Block("entry_lag", "numeric", "entry_lag_days", 0, log1p=True),
    Block("tenure", "numeric", "tenure_at_injury_days", 0, log1p=True),
    Block("prior_claims", "numeric", "prior_claims", 0, log1p=True),
    Block("injury_year", "numeric", "injury_year", 0),
    Block("injury_season", "season", "Date Of Injury", 0),
    Block("description", "embedding", "text", 0),
    # Later. Loss Type is not intake: "Indemnity" vs "Medical only" almost exactly encodes
    # whether time loss was paid, which is only settled once the worker misses work.
    Block("loss_type", "categorical", "Loss Type", 30),
    Block("time_loss", "numeric", "time_loss", 30),
    # Legal: known yes once the earliest legal/BIIA/attorney diary task's due date has passed.
    # Due dates come after a task is created, so this reveals legal involvement late, never early.
    Block("legal", "legal", "legal_first_day", 30),
)
SNAPSHOT = "snapshot_day"


@dataclass
class Spec:
    """Everything fitted on training claims that is needed to rebuild features later."""
    vocab: dict[str, list[str]]
    num_stats: dict[str, list[float]]
    emb_mean: list[float]
    emb_std: list[float]
    slices: dict[str, list[int]]
    n_features: int
    max_stage: int


def _days(later: pd.Series, earlier: pd.Series) -> pd.Series:
    d = (later - earlier).dt.days.astype(float)
    return d.where(d >= 0)


def prepare(feats: pd.DataFrame, diary: pd.DataFrame) -> pd.DataFrame:
    """Add the derived columns the blocks read. One row per claim, original order."""
    df = feats.reset_index(drop=True).copy()
    doi = df["Date Of Injury"]
    df["entry_lag_days"] = _days(df["Entry Date"], doi)
    tl = (df["Indemnity Paid"].fillna(0) > 0).astype(float)
    df["time_loss"] = tl.where(df["has_financials"].astype(bool))

    task_text = diary["Diary Name"].fillna("") + " " + diary["Diary Type"].fillna("")
    legal = diary.loc[task_text.str.contains(LEGAL_PATTERN, case=False, regex=True), ["ClaimNum", "Due Date"]]
    first_due = legal.groupby("ClaimNum")["Due Date"].min()
    df["legal_first_day"] = (pd.to_datetime(df["ClaimNum"].map(first_due)) - doi).dt.days.astype(float).clip(lower=0)

    desc = df["Accident Description"].astype("string").fillna("").str.strip()
    agent = df["Loss Agent"].astype("string").fillna("").str.strip()
    prefix = ("Loss agent: " + agent + ". ").where(agent != "", "")
    df["text"] = (prefix + desc).str.strip()
    return df


def target(df: pd.DataFrame, cfg: dict) -> np.ndarray:
    """log1p of Total Incurred in as-of-year dollars (same adjustment as the lookup baseline)."""
    f = baseline.inflation_factor(df["injury_year"], cfg["inflation"], cfg["as_of_year"])
    return np.log1p((df["Total Incurred"] * f).clip(lower=0).to_numpy(dtype=float))


def eligible(df: pd.DataFrame, day: int) -> np.ndarray:
    """Claims that still needed a prediction at ``day`` (open at that point)."""
    if day == 0:
        return np.ones(len(df), dtype=bool)
    return (df["days_to_close"] > day).fillna(False).to_numpy(dtype=bool)


def _numeric(df: pd.DataFrame, b: Block) -> pd.Series:
    v = pd.to_numeric(df[b.source], errors="coerce").astype(float)
    return np.log1p(v.clip(lower=0)) if b.log1p else v


def fit_spec(df: pd.DataFrame, emb: np.ndarray, stages: list[int], min_count: int) -> Spec:
    vocab, stats, slices, pos = {}, {}, {}, 0
    for b in BLOCKS:
        if b.kind == "categorical":
            counts = df[b.source].astype("string").dropna().value_counts()
            vocab[b.name] = sorted(counts[counts >= min_count].index.tolist())
            width = len(vocab[b.name]) + 2  # vocab + "other" + known indicator
        elif b.kind == "numeric":
            v = _numeric(df, b).dropna()
            sd = float(v.std()) if len(v) > 1 else 0.0
            stats[b.name] = [float(v.mean()) if len(v) else 0.0, sd if sd > 0 else 1.0]
            width = 2
        elif b.kind == "season":
            width = 3
        elif b.kind == "embedding":
            width = emb.shape[1] + 1
        elif b.kind == "legal":
            width = 2
        else:
            raise ValueError(f"unknown block kind {b.kind}")
        slices[b.name] = [pos, pos + width]
        pos += width
    slices[SNAPSHOT] = [pos, pos + 1]
    has_text = df["text"].to_numpy() != ""
    ref = emb[has_text] if has_text.any() else emb
    sd = ref.std(axis=0)
    return Spec(vocab=vocab, num_stats=stats, emb_mean=ref.mean(axis=0).tolist(),
                emb_std=np.where(sd > 0, sd, 1.0).tolist(), slices=slices, n_features=pos + 1,
                max_stage=max(stages))


def build_matrix(df: pd.DataFrame, emb: np.ndarray, spec: Spec, day: int) -> np.ndarray:
    """Feature matrix for every claim as it looked ``day`` days after injury.

    A block that is not yet available, or whose value is missing, is all zeros (its known
    indicator, the block's last column, is 0).
    """
    n = len(df)
    X = np.zeros((n, spec.n_features), dtype=np.float32)
    rows = np.arange(n)
    for b in BLOCKS:
        if day < b.available_from:
            continue
        s, e = spec.slices[b.name]
        if b.kind == "categorical":
            vals = df[b.source].astype("string")
            known = vals.notna().to_numpy()
            index = {v: i for i, v in enumerate(spec.vocab[b.name])}
            col = vals.map(lambda v: index.get(v, len(index)) if pd.notna(v) else -1).to_numpy(dtype=int)
            X[rows[known], s + col[known]] = 1.0
            X[known, e - 1] = 1.0
        elif b.kind == "numeric":
            v = _numeric(df, b)
            known = v.notna().to_numpy()
            m, sd = spec.num_stats[b.name]
            X[known, s] = ((v[known] - m) / sd).to_numpy(dtype=np.float32)
            X[known, e - 1] = 1.0
        elif b.kind == "season":
            month = df[b.source].dt.month
            known = month.notna().to_numpy()
            ang = 2 * np.pi * (month[known].to_numpy(dtype=float) - 1) / 12
            X[known, s], X[known, s + 1], X[known, e - 1] = np.sin(ang), np.cos(ang), 1.0
        elif b.kind == "embedding":
            known = df[b.source].to_numpy() != ""
            X[known, s:e - 1] = (emb[known] - np.asarray(spec.emb_mean)) / np.asarray(spec.emb_std)
            X[known, e - 1] = 1.0
        elif b.kind == "legal":
            X[:, s] = (df[b.source] <= day).fillna(False).to_numpy(dtype=np.float32)
            X[:, e - 1] = 1.0
    X[:, spec.slices[SNAPSHOT][0]] = np.log1p(day) / np.log1p(max(spec.max_stage, 1))
    return X


def stack_stages(df, emb, spec, stages) -> tuple[np.ndarray, np.ndarray]:
    """(S, n, F) features and (S, n) eligibility for each snapshot day."""
    X = np.stack([build_matrix(df, emb, spec, d) for d in stages])
    E = np.stack([eligible(df, d) for d in stages])
    return X, E


def drop_blocks(X: np.ndarray, spec: Spec, p: float, rng: np.random.Generator) -> None:
    """In place: hide each block independently with probability ``p`` (feature dropping)."""
    if p <= 0:
        return
    for b in BLOCKS:
        s, e = spec.slices[b.name]
        hit = rng.random(len(X)) < p
        X[hit, s:e] = 0.0


def sample_stages(E: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """One random eligible snapshot index per claim. Snapshot 0 is always eligible."""
    scores = rng.random(E.shape)
    scores[~E] = -1.0
    return scores.argmax(axis=0)


# ----------------------------------------------------------------------------- embeddings
def load_encoder(model_id: str, revision: str):
    from transformers import AutoModel, AutoTokenizer

    return (AutoTokenizer.from_pretrained(model_id, revision=revision),
            AutoModel.from_pretrained(model_id, revision=revision))


def _pool(model, batch):
    """Mean pooling over real tokens (the model card's sentence-embedding usage)."""
    hidden = model(**batch).last_hidden_state
    mask = batch["attention_mask"].unsqueeze(-1).to(hidden.dtype)
    return (hidden * mask).sum(1) / mask.sum(1).clamp(min=1)


def encode_texts(model, tok, texts: list[str], max_length: int, batch_size: int, device: str) -> np.ndarray:
    import torch

    model.to(device).eval()
    order = np.argsort([len(t) for t in texts])  # similar lengths per batch: less padding
    out = np.zeros((len(texts), model.config.hidden_size), dtype=np.float32)
    t0, n_batches = time.time(), (len(texts) + batch_size - 1) // batch_size
    with torch.inference_mode():
        for k, i in enumerate(range(0, len(texts), batch_size)):
            idx = order[i:i + batch_size]
            batch = tok([texts[j] for j in idx], padding=True, truncation=True,
                        max_length=max_length, return_tensors="pt").to(device)
            out[idx] = _pool(model, batch).float().cpu().numpy()
            if (k + 1) % 50 == 0 or k + 1 == n_batches:
                log.info("embedded batch %d/%d (%.0fs)", k + 1, n_batches, time.time() - t0)
    return out


def cached_embeddings(texts: list[str], cache_path: Path, embed_fn: EmbedFn) -> np.ndarray:
    """Embed each distinct non-empty text once, reusing vectors cached by text hash."""
    keys = [hashlib.sha256(t.encode("utf-8")).hexdigest() for t in texts]
    cache: dict[str, np.ndarray] = {}
    if cache_path.is_file():
        z = np.load(cache_path)
        cache = dict(zip(z["keys"].tolist(), z["vectors"]))
    todo = sorted({k: t for k, t in zip(keys, texts) if t and k not in cache}.items())
    log.info("embeddings: %d distinct texts cached, %d to compute", len(cache), len(todo))
    if todo:
        vecs = embed_fn([t for _, t in todo])
        cache.update({k: v for (k, _), v in zip(todo, vecs)})
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(cache_path, keys=np.array(list(cache)), vectors=np.stack(list(cache.values())))
    dim = len(next(iter(cache.values()))) if cache else 768
    zero = np.zeros(dim, dtype=np.float32)
    return np.stack([cache.get(k, zero) if t else zero for k, t in zip(keys, texts)]).astype(np.float32)


# ----------------------------------------------------------------------------- training
def _pinball(pred, y, q):
    diff = y.unsqueeze(1) - pred
    return (q * diff).max((q - 1) * diff).mean()


def _eligible_pairs(X: np.ndarray, E: np.ndarray, y: np.ndarray, device: str):
    """Every (snapshot, claim) pair where the claim was still open, as tensors."""
    import torch

    s, i = np.nonzero(E)
    return torch.from_numpy(X[s, i]).to(device), torch.from_numpy(y[i].astype(np.float32)).to(device)


def train_head(Xtr, Etr, ytr, Xva, Eva, yva, spec, quantiles, args, device, objective: str = "quantile"):
    import torch

    torch.manual_seed(args.seed)
    rng = np.random.default_rng(args.seed)
    n = Xtr.shape[1]
    hidden = int(getattr(args, "hidden", 0) or 0)
    mean_objective = objective == "mean"
    q = torch.tensor(quantiles, dtype=torch.float32, device=device)
    # mean: Poisson deviance on dollars / scale with a log link, so exp(output) * scale is the
    # expected cost. quantile: pinball loss on log1p(cost).
    scale = float(np.expm1(ytr).mean()) if mean_objective else 1.0
    scale = scale if scale > 0 else 1.0

    def to_target(v):
        return (np.expm1(v) / scale) if mean_objective else v

    def loss_fn(out, t):
        if mean_objective:
            f = out[:, 0]
            return (torch.exp(f) - t * f).mean()
        return _pinball(out, t, q)

    head = _make_head(spec.n_features, 1 if mean_objective else len(quantiles), hidden).to(device)
    last = head if isinstance(head, torch.nn.Linear) else head[-1]
    with torch.no_grad():  # start as an intercept-only model: the training mean or quantiles
        last.weight.zero_()
        init = [0.0] if mean_objective else np.quantile(ytr, quantiles)
        last.bias.copy_(torch.tensor(init, dtype=torch.float32))
    opt = torch.optim.AdamW(head.parameters(), lr=args.lr, weight_decay=args.weight_decay)

    Xv, yv = _eligible_pairs(Xva, Eva, to_target(yva), device)
    ytr_t = torch.from_numpy(to_target(ytr).astype(np.float32)).to(device)

    best, best_state, best_epoch, bad = float("inf"), None, -1, 0
    for epoch in range(args.epochs):
        X = Xtr[sample_stages(Etr, rng), np.arange(n)]  # fancy indexing returns a copy
        drop_blocks(X, spec, args.drop_prob, rng)
        Xt = torch.from_numpy(X).to(device)
        head.train()
        perm = torch.from_numpy(rng.permutation(n))
        for i in range(0, n, args.batch_size):
            idx = perm[i:i + args.batch_size]
            loss = loss_fn(head(Xt[idx]), ytr_t[idx])
            opt.zero_grad()
            loss.backward()
            opt.step()
        head.eval()
        with torch.no_grad():
            val = float(loss_fn(head(Xv), yv))
        if val < best - 1e-5:
            best, best_epoch, bad = val, epoch, 0
            best_state = {k: v.detach().clone() for k, v in head.state_dict().items()}
        else:
            bad += 1
        if epoch % 25 == 0:
            log.info("epoch %d: val %s loss %.4f (best %.4f @ %d)", epoch, objective, val, best, best_epoch)
        if bad >= args.patience:
            break
    head.load_state_dict(best_state)
    info = {"epochs_run": epoch + 1, "best_epoch": best_epoch + 1, "best_val_pinball_log": best}
    if mean_objective:
        info = {"objective": "mean", "scale": scale, "epochs_run": epoch + 1, "best_epoch": best_epoch + 1,
                "best_val_poisson": best}
    return head, info


def _make_head(n_in: int, n_out: int, hidden: int = 0, dropout: float = 0.1):
    """The trainable part: a single linear layer, or a 2-layer network when ``hidden`` > 0."""
    import torch

    if hidden <= 0:
        return torch.nn.Linear(n_in, n_out)
    return torch.nn.Sequential(torch.nn.Linear(n_in, hidden), torch.nn.ReLU(), torch.nn.Dropout(dropout),
                               torch.nn.Linear(hidden, n_out))


def predict_mean(head, X: np.ndarray, scale: float, device: str) -> np.ndarray:
    """Expected cost in dollars from a head trained with objective='mean'."""
    import torch

    head.eval()
    with torch.no_grad():
        out = head(torch.from_numpy(X).to(device))[:, 0].cpu().numpy()
    return np.exp(np.clip(out, -50, 50)) * scale


def lora_finetune(df, tr_idx, val_idx, y, head, spec, stages, quantiles, args, device, tok, model):
    """Fine-tune LoRA adapters in the encoder together with the regression layer.

    Starts from the frozen-encoder layer (LoRA adapters start as a no-op, so epoch 0 is exactly
    the frozen model). Each step re-embeds the batch's descriptions with the adapted encoder and
    puts them into the description block, scaled with the same statistics as the frozen
    embeddings. Hidden or missing descriptions stay zero. Keeps the best epoch on validation.
    """
    import torch
    from peft import LoraConfig, get_peft_model

    torch.manual_seed(args.seed)
    rng = np.random.default_rng(args.seed + 1)
    enc = get_peft_model(model, LoraConfig(r=args.lora_r, lora_alpha=args.lora_alpha,
                                           lora_dropout=args.lora_dropout,
                                           target_modules=["query", "value"], bias="none")).to(device)
    lora_params = [p for p in enc.parameters() if p.requires_grad]
    log.info("LoRA: %d trainable encoder parameters (r=%d) + %d in the regression layer",
             sum(p.numel() for p in lora_params), args.lora_r, sum(p.numel() for p in head.parameters()))

    q = torch.tensor(quantiles, dtype=torch.float32, device=device)
    s, e = spec.slices["description"]
    mean = torch.tensor(spec.emb_mean, dtype=torch.float32, device=device)
    std = torch.tensor(spec.emb_std, dtype=torch.float32, device=device)

    tr = df.loc[tr_idx].reset_index(drop=True)
    va = df.loc[val_idx].reset_index(drop=True)
    texts = tr["text"].tolist()
    dim = len(spec.emb_mean)
    # description values are filled in live; the block's known indicator comes from the matrix
    Xtr, Etr = stack_stages(tr, np.zeros((len(tr), dim), dtype=np.float32), spec, stages)
    ytr = torch.from_numpy(y[tr_idx].astype(np.float32)).to(device)

    def val_loss() -> float:
        emb = encode_texts(enc, tok, va["text"].tolist(), args.max_length, args.embed_batch_size, device)
        Xv, yv = _eligible_pairs(*stack_stages(va, emb, spec, stages), y[val_idx], device)
        head.eval()
        with torch.no_grad():
            return float(_pinball(head(Xv), yv, q))

    def snapshot():
        return ({n: p.detach().clone() for n, p in enc.named_parameters() if p.requires_grad},
                {k: v.detach().clone() for k, v in head.state_dict().items()})

    best, best_epoch = val_loss(), 0
    best_state = snapshot()
    log.info("LoRA epoch 0 (frozen start): val pinball %.4f", best)
    opt = torch.optim.AdamW([{"params": lora_params, "lr": args.lora_lr},
                             {"params": head.parameters(), "lr": args.lora_head_lr}],
                            weight_decay=args.weight_decay)
    n, bs = len(tr), args.lora_batch_size
    steps, history = (n + bs - 1) // bs, []
    for epoch in range(1, args.lora_epochs + 1):
        X = Xtr[sample_stages(Etr, rng), np.arange(n)]
        drop_blocks(X, spec, args.drop_prob, rng)
        perm = rng.permutation(n)
        enc.train()
        head.train()
        t0, running = time.time(), 0.0
        for k, i in enumerate(range(0, n, bs)):
            idx = perm[i:i + bs]
            batch = tok([texts[j] for j in idx], padding=True, truncation=True,
                        max_length=args.max_length, return_tensors="pt").to(device)
            z = (_pool(enc, batch) - mean) / std
            xb = torch.from_numpy(X[idx]).to(device)
            known = xb[:, e - 1:e]
            xb = torch.cat([xb[:, :s], z * known, xb[:, e - 1:]], dim=1)
            loss = _pinball(head(xb), ytr[idx], q)
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(lora_params + list(head.parameters()), 1.0)
            opt.step()
            running += loss.item()
            if (k + 1) % 25 == 0 or k + 1 == steps:
                el = time.time() - t0
                log.info("LoRA epoch %d step %d/%d: train pinball %.4f (%.0fs, ~%.0fs left in epoch)",
                         epoch, k + 1, steps, running / (k + 1), el, el / (k + 1) * (steps - k - 1))
        val = val_loss()
        history.append({"epoch": epoch, "train_pinball_log": running / steps, "val_pinball_log": val,
                        "seconds": round(time.time() - t0, 1)})
        log.info("LoRA epoch %d: val pinball %.4f (best %.4f @ %d)", epoch, val, best, best_epoch)
        if val < best - 1e-5:
            best, best_epoch, best_state = val, epoch, snapshot()

    lora_best, head_best = best_state
    for name, p in enc.named_parameters():
        if name in lora_best:
            p.data.copy_(lora_best[name])
    head.load_state_dict(head_best)
    return head, enc, {"epochs_run": args.lora_epochs, "best_epoch": best_epoch,
                       "best_val_pinball_log": best, "history": history,
                       "trainable_encoder_params": int(sum(p.numel() for p in lora_params))}


def predict(head, X: np.ndarray, device: str) -> np.ndarray:
    """(n, 3) low/median/high in dollars. Quantiles are sorted so they never cross."""
    import torch

    head.eval()
    with torch.no_grad():
        out = head(torch.from_numpy(X).to(device)).cpu().numpy()
    return np.expm1(np.sort(out, axis=1)).clip(min=0)


# Ratio-based measures floor both sides at this many dollars so $0 claims don't divide by zero
# or turn tiny dollar misses into huge percentages.
RATIO_FLOOR = 50.0


def _spearman(a: np.ndarray, b: np.ndarray) -> float | None:
    if len(a) < 2:
        return None
    ra, rb = pd.Series(a).rank().to_numpy(), pd.Series(b).rank().to_numpy()
    if ra.std() == 0 or rb.std() == 0:
        return None
    return float(np.corrcoef(ra, rb)[0, 1])


def cost_metrics(low, med, high, actual, mean=None) -> dict:
    """Scale-free measures, so snapshots with bigger open claims compare fairly.

    * miss_*: symmetric miss, max(actual/pred, pred/actual) - 1. Over- and under-predicting by
      the same factor score the same, so it can't be gamed by predicting high. Headline measure.
    * miss_vs_prediction_median: |actual - pred| / pred, the "we said $X, missed by Y%" view.
      Median only: the mean is capped at 100% for over-predictions but unbounded under.
    * total_dollar_error_share: sum |actual - pred| / sum actual (big misses in dollars count more).
    * bias_ratio: sum of the AVERAGE (expected-cost) predictions / sum actual, when ``mean`` is
      given (1.0 = no over- or under-reserving overall). median_bias_ratio uses the medians
      instead; with skewed costs it is always low, so it is not a reserving measure.
    * share_inside_range / range_width_median: range coverage (target 80%) and typical high/low,
      so coverage can't be bought with very wide ranges.
    * rank_correlation: Spearman, how well claims are ordered from cheap to expensive.
    """
    n = len(actual)
    if n == 0:
        return {"n": 0}
    a, p = np.maximum(actual, RATIO_FLOOR), np.maximum(med, RATIO_FLOOR)
    miss = np.maximum(a / p, p / a) - 1
    return {
        "n": int(n),
        "miss_median": float(np.median(miss)),
        "share_missed_over_50pct": float((miss > 0.5).mean()),
        "share_missed_over_100pct": float((miss > 1.0).mean()),
        "miss_vs_prediction_median": float(np.median(np.abs(a - p) / p)),
        "total_dollar_error_share": float(np.abs(actual - med).sum() / actual.sum()) if actual.sum() > 0 else None,
        "bias_ratio": (float(np.sum(mean) / actual.sum())
                       if mean is not None and actual.sum() > 0 else None),
        "median_bias_ratio": float(med.sum() / actual.sum()) if actual.sum() > 0 else None,
        "share_inside_range": float(((actual >= low) & (actual <= high)).mean()),
        "range_width_median": float(np.median(np.maximum(high, RATIO_FLOOR) / np.maximum(low, RATIO_FLOOR))),
        "rank_correlation": _spearman(actual, med),
    }


# ----------------------------------------------------------------------------- run
def check_out_dir(out_dir: Path) -> None:
    """Outputs are derived from confidential data: inside the repo they must sit under data/."""
    out = out_dir.resolve()
    if out.is_relative_to(ROOT) and not out.is_relative_to(ROOT / "data"):
        raise SystemExit(f"refusing to write outside data/ inside the repo: {out}")


def pick_device(name: str) -> str:
    import torch

    if name != "auto":
        return name
    if torch.cuda.is_available():
        return "cuda"
    if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def run(args: argparse.Namespace, embed_fn: EmbedFn | None = None, encoder=None) -> dict:
    """Train and evaluate one variant. ``embed_fn`` / ``encoder`` (tokenizer, model) let tests
    inject small stand-ins; by default the pinned encoder is loaded from Hugging Face."""
    import torch

    if args.lora and args.no_text:
        raise SystemExit("--lora fine-tunes the description encoder, so it can't be combined with --no-text")
    variant = "lora" if args.lora else "no_text" if args.no_text else "frozen"
    t_start = time.time()
    clean_dir, out_dir = Path(args.clean_dir), Path(args.out_dir)
    check_out_dir(out_dir)
    device = pick_device(args.device)
    stages = sorted({int(s) for s in args.stages.split(",")} | {0})
    cfg = baseline.load_config(args.config)
    quantiles = [cfg["p_low"] / 100, 0.5, cfg["p_high"] / 100]
    log.info("variant=%s device=%s stages=%s quantiles=%s", variant, device, stages, quantiles)

    feats = pd.read_parquet(clean_dir / "features.parquet")
    diary = pd.read_parquet(clean_dir / "diary_tasks.parquet")
    df = prepare(feats, diary)

    # text embeddings (frozen encoder, cached)
    t0 = time.time()
    if args.no_text:
        df["text"] = ""  # the description block is then unknown for every claim
        emb = np.zeros((len(df), 768), dtype=np.float32)
    else:
        if encoder is None and (embed_fn is None or args.lora):
            encoder = load_encoder(args.model_id, args.revision)
        if embed_fn is None:
            tok, model = encoder

            def embed_fn(texts):
                return encode_texts(model, tok, texts, args.max_length, args.embed_batch_size, device)
        slug = f"{args.model_id.replace('/', '__')}-{args.revision[:8]}-L{args.max_length}"
        emb = cached_embeddings(df["text"].tolist(), clean_dir / "embeddings" / f"{slug}.npz", embed_fn)
    t_embed = time.time() - t0

    # splits: time-based test set (same as the lookup baseline's holdout), random validation
    ref = baseline.reference_claims(df)
    is_test = (ref["injury_year"] >= cfg["holdout_year"]).to_numpy()
    rng = np.random.default_rng(args.seed)
    pool = ref.index[~is_test].to_numpy()
    val_idx = rng.choice(pool, size=max(1, int(round(len(pool) * args.val_frac))), replace=False)
    tr_idx = np.setdiff1d(pool, val_idx)
    te_idx = ref.index[is_test].to_numpy()
    if len(te_idx) == 0 or len(tr_idx) == 0:
        raise SystemExit("need closed claims both before and in/after holdout_injury_year")
    log.info("closed claims: train %d, validation %d, test %d", len(tr_idx), len(val_idx), len(te_idx))

    spec = fit_spec(df.loc[tr_idx], emb[tr_idx], stages, args.min_category_count)
    log.info("features: %d columns in %d blocks", spec.n_features, len(BLOCKS) + 1)
    y = target(df, cfg)

    def split(idx):
        sub = df.loc[idx].reset_index(drop=True)
        X, E = stack_stages(sub, emb[idx], spec, stages)
        return sub, X, E, y[idx]

    _, Xtr, Etr, ytr = split(tr_idx)
    _, Xva, Eva, yva = split(val_idx)
    te_df, Xte, Ete, yte = split(te_idx)
    for name, E in (("train", Etr), ("validation", Eva), ("test", Ete)):
        log.info("%s claims open at each snapshot: %s", name, dict(zip(stages, E.sum(axis=1).tolist())))

    t0 = time.time()
    head, train_info = train_head(Xtr, Etr, ytr, Xva, Eva, yva, spec, quantiles, args, device)
    t_train = time.time() - t0
    actual = np.expm1(yte)

    def evaluate(X) -> dict:
        out = {}
        for k, day in enumerate(stages):
            p = predict(head, X[k][Ete[k]], device)
            out[str(day)] = cost_metrics(p[:, 0], p[:, 1], p[:, 2], actual[Ete[k]])
        return out

    lora_info, t_lora, frozen_eval = None, 0.0, None
    if args.lora:
        frozen_eval = evaluate(Xte)  # the same layer before LoRA, for a direct comparison
        tok, model = encoder
        t0 = time.time()
        head, enc, lora_info = lora_finetune(df, tr_idx, val_idx, y, head, spec, stages, quantiles,
                                             args, device, tok, model)
        emb_te = encode_texts(enc, tok, te_df["text"].tolist(), args.max_length, args.embed_batch_size, device)
        Xte, _ = stack_stages(te_df, emb_te, spec, stages)
        t_lora = time.time() - t0
    model_eval = evaluate(Xte)

    # lookup baseline on the same test claims (built from claims injured before the holdout year)
    base_tables = baseline.build_tables(df[df["injury_year"] < cfg["holdout_year"]], cfg)
    base = baseline.score(te_df, base_tables, cfg)
    shown = ("miss_median", "total_dollar_error_share", "bias_ratio", "share_inside_range",
             "range_width_median", "rank_correlation")
    per_stage = {}
    for k, day in enumerate(stages):
        m = Ete[k]
        per_stage[str(day)] = {"model": model_eval[str(day)]}
        if frozen_eval is not None:
            per_stage[str(day)]["model_before_lora"] = frozen_eval[str(day)]
        per_stage[str(day)]["lookup_baseline"] = cost_metrics(
            base["cost_low"].to_numpy()[m], base["cost_median"].to_numpy()[m],
            base["cost_high"].to_numpy()[m], actual[m])
        for who, r in per_stage[str(day)].items():
            log.info("test day %d %-17s n=%d  %s", day, who, r["n"],
                     "  ".join(f"{s}={r[s]:.2f}" for s in shown if r.get(s) is not None))

    out_dir.mkdir(parents=True, exist_ok=True)
    run_cfg = {k: v for k, v in vars(args).items()}
    torch.save({"state_dict": head.state_dict(), "spec": asdict(spec), "blocks": [asdict(b) for b in BLOCKS],
                "stages": stages, "quantiles": quantiles, "variant": variant, "run_config": run_cfg},
               out_dir / "model.pt")
    if args.lora:
        enc.save_pretrained(out_dir / "lora_adapter")
    metrics = {
        "variant": variant,
        "target": "Total Incurred of closed claims, as-of-year dollars",
        "split": {"holdout_injury_year": cfg["holdout_year"], "train": int(len(tr_idx)),
                  "validation": int(len(val_idx)), "test": int(len(te_idx))},
        "quantiles": quantiles,
        "n_features": spec.n_features,
        "training": train_info,
        "lora": lora_info,
        "seconds": {"embedding": round(t_embed, 1), "training": round(t_train, 1), "lora": round(t_lora, 1),
                    "total": round(time.time() - t_start, 1)},
        "test_by_snapshot_day": per_stage,
        "notes": [
            "lookup_baseline uses Loss Type from day 0; this model only sees it from day 30.",
            "Test claims are closed claims injured in or after the holdout year, so they skew toward "
            "claims that closed quickly; later snapshots have few test claims.",
        ],
        "run_config": run_cfg,
    }
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2))
    log.info("wrote %s", out_dir)
    return metrics


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--clean-dir", default=str(ROOT / "data" / "clean"))
    p.add_argument("--config", default=str(ROOT / "config" / "weights.yaml"))
    p.add_argument("--out-dir", default=str(ROOT / "data" / "models" / "expected_payout"))
    p.add_argument("--model-id", default=MODEL_ID)
    p.add_argument("--revision", default=MODEL_REVISION)
    p.add_argument("--max-length", type=int, default=128, help="tokens per description")
    p.add_argument("--embed-batch-size", type=int, default=32)
    p.add_argument("--device", default="auto", help="auto, cpu, cuda or mps")
    p.add_argument("--stages", default=",".join(map(str, DEFAULT_STAGES)), help="snapshot days after injury")
    p.add_argument("--drop-prob", type=float, default=0.15, help="chance of hiding each block in training")
    p.add_argument("--epochs", type=int, default=400)
    p.add_argument("--patience", type=int, default=30)
    p.add_argument("--batch-size", type=int, default=256)
    p.add_argument("--lr", type=float, default=1e-3)
    p.add_argument("--weight-decay", type=float, default=1e-4)
    p.add_argument("--val-frac", type=float, default=0.15)
    p.add_argument("--min-category-count", type=int, default=20)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--no-text", action="store_true", help="leave the description out (comparison run)")
    g = p.add_argument_group("LoRA fine-tuning of the encoder (after the frozen-encoder layer is trained)")
    g.add_argument("--lora", action="store_true")
    g.add_argument("--lora-epochs", type=int, default=3)
    g.add_argument("--lora-r", type=int, default=8)
    g.add_argument("--lora-alpha", type=int, default=16)
    g.add_argument("--lora-dropout", type=float, default=0.1)
    g.add_argument("--lora-lr", type=float, default=2e-4)
    g.add_argument("--lora-head-lr", type=float, default=1e-4)
    g.add_argument("--lora-batch-size", type=int, default=32)
    return p.parse_args(argv)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(parse_args())
