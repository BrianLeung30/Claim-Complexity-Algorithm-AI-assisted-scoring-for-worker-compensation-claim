"""4.5 language-model labels, with a fake labeller (no model download, no real data)."""
from __future__ import annotations

import importlib.util
import sys

import pandas as pd

from tests.conftest import ROOT

HERE = ROOT / "models" / "expected-payout-model"
spec = importlib.util.spec_from_file_location("expected_payout_llm_labels", HERE / "llm_labels.py")
ll = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ll
spec.loader.exec_module(ll)

GOOD = "body=knee; type=strain_sprain; how=lifting_overexertion; sev=minor; surgery=no; hospital=yes; multi=no"


def test_parse_accepts_only_listed_values():
    assert ll.parse(GOOD) == {"body": "knee", "type": "strain_sprain", "how": "lifting_overexertion",
                              "sev": "minor", "surgery": "no", "hospital": "yes", "multi": "no"}
    bad = ll.parse("Sure! body=elbowish; type=fracture; sev=terrible")
    assert bad["body"] == ll.UNKNOWN and bad["type"] == "fracture" and bad["sev"] == ll.UNKNOWN
    assert bad["how"] == ll.UNKNOWN  # missing


def test_label_texts_caches_resumes_and_stores_no_text(tmp_path):
    calls = []

    def fake(texts):
        calls.append(len(texts))
        return [GOOD if "knee" in t else "nonsense" for t in texts]

    path = tmp_path / "labels.parquet"
    texts = ["hurt knee lifting", "other thing", "hurt knee lifting", ""]
    cache = ll.label_texts(texts, fake, path, batch_size=1, save_every=1)
    assert sum(calls) == 2 and len(cache) == 2                     # duplicates and empty text skipped
    assert set(cache.columns) == {"text_sha", *ll.LABELS, "valid"}  # codes only, no text
    assert cache["valid"].tolist() == [True, False]
    ll.label_texts(texts + ["new knee"], fake, path)                # resumes: only the new text
    assert sum(calls) == 3
    out = ll.labels_for(pd.Series(texts), ll.read_cache(path))
    assert out.loc[0, "body"] == "knee" and out.loc[2, "body"] == "knee"
    assert out.loc[1].isna().all() and out.loc[3].isna().all()     # unknown and empty -> missing


def test_prompt_lists_every_allowed_value():
    for values in ll.LABELS.values():
        for v in values:
            assert v in ll.SYSTEM or v in ("yes", "no")
    for _, a in ll.EXAMPLES:
        assert all(v != ll.UNKNOWN for v in ll.parse(a).values())


def test_parse_reads_json_and_rejects_unlisted_values():
    lab = ll.parse('{"body": "knee", "type": "fracture", "how": "struck", "sev": "minor", '
                   '"surgery": "no", "hospital": "no", "multi": "maybe"}')
    assert lab["body"] == "knee" and lab["multi"] == ll.UNKNOWN
    assert all(v == ll.UNKNOWN for v in ll.parse("{not json").values())


def test_schema_matches_label_lists():
    props = ll.LABEL_SCHEMA["properties"]
    assert set(props) == set(ll.LABELS) and ll.LABEL_SCHEMA["required"] == list(ll.LABELS)
    assert all(props[k]["enum"] == list(v) for k, v in ll.LABELS.items())


def test_backends_cache_separately(tmp_path):
    assert ll.cache_path(tmp_path) != ll.cache_path(tmp_path, ll.CLAUDE_MODEL, "")


def test_scored_prompt_letters_cover_each_field():
    for k in ll.SCORED_FIELDS:
        assert len(ll.LABELS[k]) <= len(ll.LETTERS)
        for i, v in enumerate(ll.LABELS[k]):
            assert f"{ll.LETTERS[i]}={v}" in ll.SCORED_SYSTEM


def test_validity_counts_only_the_backends_fields(tmp_path):
    reply = "body=knee; type=fracture; how=struck"
    cache = ll.label_texts(["a knee"], lambda ts: [reply] * len(ts), tmp_path / "x.parquet", fields=ll.SCORED_FIELDS)
    assert cache["valid"].tolist() == [True] and cache["sev"].tolist() == [ll.UNKNOWN]
