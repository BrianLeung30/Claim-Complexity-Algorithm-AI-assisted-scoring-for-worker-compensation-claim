"""Expected-payout training script, on synthetic fixtures with a fake embedder (no download)."""
from __future__ import annotations

import importlib.util
import json
import sys

import numpy as np
import pytest

pytest.importorskip("torch")

from tests.conftest import ROOT  # noqa: E402

_spec = importlib.util.spec_from_file_location("expected_payout_train",
                                               ROOT / "models" / "expected-payout-model" / "train.py")
ep = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ep  # dataclasses look the module up while it loads
_spec.loader.exec_module(ep)

DIM = 8


def fake_embed(texts):
    """Deterministic stand-in for the encoder, keyed on text length."""
    return np.array([[len(t) % (k + 2) for k in range(DIM)] for t in texts], dtype=np.float32)


@pytest.fixture(scope="module")
def prepared(cleaned, feats):
    _, diary, *_ = cleaned
    df = ep.prepare(feats, diary)
    emb = fake_embed(df["text"].tolist())
    spec = ep.fit_spec(df, emb, list(ep.DEFAULT_STAGES), min_count=1)
    return df, emb, spec


def _block(X, spec, name):
    s, e = spec.slices[name]
    return X[:, s:e]


def test_later_blocks_hidden_at_intake(prepared):
    df, emb, spec = prepared
    X0 = ep.build_matrix(df, emb, spec, 0)
    for b in ep.BLOCKS:
        if b.available_from > 0:
            assert not _block(X0, spec, b.name).any(), b.name
    X30 = ep.build_matrix(df, emb, spec, 30)
    assert _block(X30, spec, "loss_type")[:, -1].any()
    assert _block(X30, spec, "time_loss")[:, -1].any()


def test_no_money_or_outcome_columns_used():
    sources = {b.source for b in ep.BLOCKS}
    banned = {"Total Incurred", "Medical Paid", "Indemnity Paid", "Expense Paid", "Rehab Paid",
              "Medical Reserve", "Indemnity Reserve", "Expense Reserve", "Rehab Reserve",
              "Total Outstanding Reserves", "Period Paid", "Status", "Claim Status", "Closure Date",
              "Status Date", "days_to_close", "is_closed", "complexity_score"}
    assert not sources & banned


def test_legal_revealed_only_after_due_date(prepared):
    df, emb, spec = prepared
    first = df["legal_first_day"]
    assert first.notna().any()
    for day in (30, 90, 365):
        known_yes = _block(ep.build_matrix(df, emb, spec, day), spec, "legal")[:, 0].astype(bool)
        assert (known_yes == (first <= day).fillna(False).to_numpy()).all()


def test_only_open_claims_eligible_after_intake(prepared):
    df, *_ = prepared
    assert ep.eligible(df, 0).all()
    for day in (30, 180):
        e = ep.eligible(df, day)
        assert (df.loc[e, "days_to_close"] > day).all()
        assert not e[(df["days_to_close"] <= day).fillna(True).to_numpy()].any()


def test_drop_blocks_hides_whole_block(prepared):
    df, emb, spec = prepared
    X = ep.build_matrix(df, emb, spec, 365)
    ep.drop_blocks(X, spec, 1.0, np.random.default_rng(0))
    assert not X[:, : spec.slices[ep.SNAPSHOT][0]].any()
    assert X[:, spec.slices[ep.SNAPSHOT][0]].all()  # snapshot day is never dropped


def test_cost_metrics_by_hand():
    actual = np.array([110.0, 100.0, 1000.0, 0.0])
    pred = np.array([100.0, 110.0, 100.0, 100.0])
    m = ep.cost_metrics(pred * 0.5, pred, pred * 2, actual)
    # symmetric miss: 10%, 10%, 900%, and $0 vs $100 floors to $50 vs $100 = 100%
    assert m["miss_median"] == pytest.approx((0.1 + 1.0) / 2)
    assert m["share_missed_over_100pct"] == pytest.approx(0.25)
    # vs prediction: 10%, 9.09%, 900%, 50%
    assert m["miss_vs_prediction_median"] == pytest.approx((0.1 + 0.5) / 2)
    assert m["median_bias_ratio"] == pytest.approx(410 / 1210)
    assert m["bias_ratio"] is None  # needs an average prediction
    assert ep.cost_metrics(pred * 0.5, pred, pred * 2, actual, mean=pred * 3)["bias_ratio"] == pytest.approx(1230 / 1210)
    assert m["total_dollar_error_share"] == pytest.approx((10 + 10 + 900 + 100) / 1210)
    assert m["share_inside_range"] == pytest.approx(0.5)
    assert m["range_width_median"] == pytest.approx(4.0)
    assert -1 <= m["rank_correlation"] <= 1
    assert ep.cost_metrics(np.array([]), np.array([]), np.array([]), np.array([])) == {"n": 0}


def test_over_predicting_is_not_rewarded():
    actual = np.full(10, 1000.0)
    honest = ep.cost_metrics(actual, np.full(10, 100.0), actual, actual)   # 10x too low
    inflated = ep.cost_metrics(actual, np.full(10, 10000.0), actual, actual)  # 10x too high
    assert honest["miss_median"] == pytest.approx(inflated["miss_median"])


def test_out_dir_inside_repo_must_be_under_data():
    with pytest.raises(SystemExit):
        ep.check_out_dir(ROOT / "models" / "expected-payout-model" / "out")
    ep.check_out_dir(ROOT / "data" / "models" / "x")


def _write_inputs(tmp_path, cleaned, feats):
    _, diary, *_ = cleaned
    feats.to_parquet(tmp_path / "features.parquet", index=False)
    diary.to_parquet(tmp_path / "diary_tasks.parquet", index=False)


def tiny_encoder(tmp_path):
    """A 2-layer, randomly initialised BERT with a toy vocabulary: no download, runs in seconds."""
    from transformers import BertConfig, BertModel, BertTokenizerFast

    words = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "employee", "xxxx", "while", "lifting",
             "loss", "agent", "part", "broke", "ref", "and", "gave", ":", ".", "-"]
    vocab = tmp_path / "vocab.txt"
    vocab.write_text("\n".join(words + [str(i) for i in range(10)]))
    tok = BertTokenizerFast(vocab_file=str(vocab), do_lower_case=True)
    model = BertModel(BertConfig(vocab_size=len(words) + 10, hidden_size=16, num_hidden_layers=2,
                                 num_attention_heads=2, intermediate_size=32, max_position_embeddings=64))
    return tok, model


def test_no_text_hides_description(tmp_path, cleaned, feats):
    _write_inputs(tmp_path, cleaned, feats)
    args = ep.parse_args(["--clean-dir", str(tmp_path), "--out-dir", str(tmp_path / "out"), "--device", "cpu",
                          "--epochs", "5", "--patience", "2", "--min-category-count", "1", "--no-text"])
    called = []
    metrics = ep.run(args, embed_fn=lambda t: called.append(1))
    assert called == [] and metrics["variant"] == "no_text"
    assert not (tmp_path / "embeddings").exists()
    with pytest.raises(SystemExit):
        ep.run(ep.parse_args(["--no-text", "--lora", "--out-dir", str(tmp_path / "x")]))


def test_lora_end_to_end_on_tiny_encoder(tmp_path, cleaned, feats):
    pytest.importorskip("peft")
    _write_inputs(tmp_path, cleaned, feats)
    tok, model = tiny_encoder(tmp_path)
    args = ep.parse_args(["--clean-dir", str(tmp_path), "--out-dir", str(tmp_path / "out"), "--device", "cpu",
                          "--epochs", "5", "--patience", "2", "--min-category-count", "1", "--max-length", "32",
                          "--lora", "--lora-epochs", "1", "--lora-batch-size", "16"])
    metrics = ep.run(args, encoder=(tok, model))
    assert metrics["variant"] == "lora"
    assert metrics["lora"]["trainable_encoder_params"] > 0
    assert len(metrics["lora"]["history"]) == 1
    day0 = metrics["test_by_snapshot_day"]["0"]
    assert {"model", "model_before_lora", "lookup_baseline"} <= set(day0)
    assert (tmp_path / "out" / "lora_adapter").is_dir()
    # only LoRA adapters were trained; the base encoder weights are unchanged
    base = {n: p for n, p in model.named_parameters() if "lora_" not in n}
    assert all(not p.requires_grad for p in base.values())


def test_end_to_end_on_synthetic(tmp_path, cleaned, feats):
    _, diary, *_ = cleaned
    feats.to_parquet(tmp_path / "features.parquet", index=False)
    diary.to_parquet(tmp_path / "diary_tasks.parquet", index=False)
    args = ep.parse_args(["--clean-dir", str(tmp_path), "--out-dir", str(tmp_path / "out"), "--device", "cpu",
                          "--epochs", "20", "--patience", "5", "--min-category-count", "1"])
    metrics = ep.run(args, embed_fn=fake_embed)
    assert (tmp_path / "out" / "model.pt").is_file()
    saved = json.loads((tmp_path / "out" / "metrics.json").read_text())
    assert set(saved["test_by_snapshot_day"]) == {str(d) for d in ep.DEFAULT_STAGES}
    day0 = metrics["test_by_snapshot_day"]["0"]
    assert day0["model"]["n"] == metrics["split"]["test"] > 0
    assert day0["model"]["miss_median"] >= 0
    assert set(day0["model"]) == set(day0["lookup_baseline"])
    # embeddings are cached; a second run computes nothing new
    calls = []
    ep.run(args, embed_fn=lambda t: calls.append(len(t)) or fake_embed(t))
    assert calls == []
