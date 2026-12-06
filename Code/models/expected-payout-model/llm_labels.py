"""Experiment 4.5: label injury descriptions with a small language model running locally.

Each unique description (with its loss agent, the same text train.py uses) gets a few fixed labels:
body part, injury type, how it happened, a severity guess and three yes/no flags.

Two backends:
  * local (default): a small open model downloaded once from Hugging Face, run on the local CPU.
    Nothing leaves this machine. Use this for unsanitized (production) data.
  * anthropic: Claude through the Anthropic API. This SENDS DESCRIPTIONS TO A THIRD PARTY. Penser
    approved it for the current sanitized extract only; never use it on unsanitized data. It must be
    asked for explicitly with --backend anthropic.

Only the parsed label codes are stored, never the model's raw reply (which could repeat the text).
Results are cached under data/clean/llm_labels/, keyed by a hash of the text, so a stopped run
resumes where it left off.

    python models/expected-payout-model/llm_labels.py run --limit 200     # pilot on a random sample
    python models/expected-payout-model/llm_labels.py run --limit 200 --backend anthropic
    python models/expected-payout-model/llm_labels.py run                 # every description
    python models/expected-payout-model/llm_labels.py report              # summary counts only

Only counts and summary measures are printed; no text from the data.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import train as tp  # noqa: E402

log = logging.getLogger("llm_labels")

MODEL_ID = "Qwen/Qwen2.5-1.5B-Instruct"  # Apache-2.0
MODEL_REVISION = "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"
PROMPT_VERSION = "v1"  # bump when the prompt or label lists change; old cache entries are ignored

LABELS: dict[str, tuple[str, ...]] = {
    "body": ("head_face", "eye", "neck", "back_spine", "shoulder", "arm_elbow", "hand_wrist_finger", "trunk",
             "hip", "knee", "leg_ankle_foot", "multiple", "internal_illness", "psychological", "unclear"),
    "type": ("strain_sprain", "fracture", "cut_puncture", "bruise", "burn", "tear_dislocation", "concussion",
             "hernia", "amputation", "exposure_illness", "repetitive", "other"),
    "how": ("lifting_overexertion", "fall_same_level", "fall_from_height", "struck", "caught_in", "vehicle",
            "repetitive_motion", "assault", "exposure", "other"),
    "sev": ("minor", "moderate", "severe"),
    "surgery": ("yes", "no"),
    "hospital": ("yes", "no"),
    "multi": ("yes", "no"),
}
UNKNOWN = "unknown"

SYSTEM = (
    "You label workers' compensation injury descriptions. Reply with exactly one line in this form:\n"
    "body=<b>; type=<t>; how=<h>; sev=<s>; surgery=<yes|no>; hospital=<yes|no>; multi=<yes|no>\n"
    + "".join(f"{k} must be one of: {', '.join(v)}\n" for k, v in LABELS.items() if k not in ("surgery", "hospital", "multi"))
    + "sev is your guess of medical severity. surgery: surgery is mentioned. hospital: emergency room or "
    "hospital is mentioned. multi: more than one body part is injured. Use unclear or other when unsure."
)
# Invented examples (not from the data) that show the format.
EXAMPLES = (
    ("Loss agent: Box. Employee lifted a heavy box and felt a sharp pain in lower back.",
     "body=back_spine; type=strain_sprain; how=lifting_overexertion; sev=moderate; surgery=no; hospital=no; multi=no"),
    ("Worker slipped on wet floor, fell and hit head and right wrist, taken to ER.",
     "body=multiple; type=bruise; how=fall_same_level; sev=moderate; surgery=no; hospital=yes; multi=yes"),
    ("Finger caught in machine roller, partial amputation of tip.",
     "body=hand_wrist_finger; type=amputation; how=caught_in; sev=severe; surgery=no; hospital=no; multi=no"),
)
LINE = re.compile(r"(\w+)\s*=\s*([\w]+)")

CLAUDE_MODEL = "claude-opus-5-5"
CLAUDE_EFFORT = "low"  # simple classification
# JSON schema for Claude's structured output: every label restricted to its allowed values.
LABEL_SCHEMA = {
    "type": "object",
    "properties": {k: {"type": "string", "enum": list(v)} for k, v in LABELS.items()},
    "required": list(LABELS),
    "additionalProperties": False,
}

LabelFn = Callable[[list[str]], list[str]]  # texts -> raw replies


def text_hash(t: str) -> str:
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def cache_path(clean_dir: Path, model_id: str = MODEL_ID, revision: str = MODEL_REVISION) -> Path:
    tag = f"{model_id.replace('/', '__')}-{revision[:8]}" if revision else model_id
    return clean_dir / "llm_labels" / f"{tag}-{PROMPT_VERSION}.parquet"


def parse(reply: str) -> dict[str, str]:
    """Label codes from one reply (a key=value line, or JSON); anything missing or not in the
    allowed list becomes unknown."""
    found = {}
    if reply.lstrip().startswith("{"):
        try:
            found = {str(k).lower(): str(v).lower() for k, v in json.loads(reply).items()}
        except (ValueError, AttributeError):
            found = {}
    if not found:
        found = {k.lower(): v.lower() for k, v in LINE.findall(reply)}
    return {k: (found.get(k) if found.get(k) in allowed else UNKNOWN) for k, allowed in LABELS.items()}


def messages(text: str) -> list[dict]:
    msgs = [{"role": "system", "content": SYSTEM}]
    for q, a in EXAMPLES:
        msgs += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
    return msgs + [{"role": "user", "content": text}]


def load_model(model_id: str, revision: str, threads: int) -> LabelFn:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.set_num_threads(threads)
    tok = AutoTokenizer.from_pretrained(model_id, revision=revision)
    tok.padding_side = "left"
    model = AutoModelForCausalLM.from_pretrained(model_id, revision=revision, dtype=torch.float32,
                                                 low_cpu_mem_usage=True).eval()

    def label(texts: list[str]) -> list[str]:
        prompts = [tok.apply_chat_template(messages(t), tokenize=False, add_generation_prompt=True) for t in texts]
        enc = tok(prompts, return_tensors="pt", padding=True)
        with torch.inference_mode():
            out = model.generate(**enc, max_new_tokens=60, do_sample=False, pad_token_id=tok.pad_token_id)
        return tok.batch_decode(out[:, enc["input_ids"].shape[1]:], skip_special_tokens=True)

    return label


# ---- scored local backend: three labels, answers picked by ranking the allowed letters
SCORED_FIELDS = ("body", "type", "how")
SCORED_VERSION = "v2-scored"
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
SCORED_SYSTEM = (
    "You classify workers' compensation injury descriptions. For each question answer with one letter.\n"
    + "".join(f"{k}: " + ", ".join(f"{LETTERS[i]}={v}" for i, v in enumerate(LABELS[k])) + "\n"
              for k in SCORED_FIELDS)
    + "body is the injured body part (multiple if more than one). type is the kind of injury. "
    "how is how it happened. Use unclear or other when the description does not say."
)
MIN_FREE_GB = 1.2  # stop before the machine runs short of memory


class LowMemory(RuntimeError):
    pass


def free_gb() -> float:
    import psutil
    return psutil.virtual_memory().available / 1e9


def load_scored_model(model_id: str, revision: str, threads: int) -> LabelFn:
    """Local model; each answer is the allowed letter with the highest score, so it is always valid."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.set_num_threads(threads)
    tok = AutoTokenizer.from_pretrained(model_id, revision=revision)
    tok.padding_side = "left"
    model = AutoModelForCausalLM.from_pretrained(model_id, revision=revision, dtype=torch.float32,
                                                 low_cpu_mem_usage=True).eval()
    letter_ids = {k: [tok.encode(" " + LETTERS[i], add_special_tokens=False)[0] for i in range(len(LABELS[k]))]
                  for k in SCORED_FIELDS}

    def label(texts: list[str]) -> list[str]:
        if free_gb() < MIN_FREE_GB:
            raise LowMemory(f"free memory below {MIN_FREE_GB} GB")
        prompts = [tok.apply_chat_template([{"role": "system", "content": SCORED_SYSTEM},
                                            {"role": "user", "content": t}],
                                           tokenize=False, add_generation_prompt=True) + f"{SCORED_FIELDS[0]}:"
                   for t in texts]
        enc = tok(prompts, return_tensors="pt", padding=True)
        ids, mask = enc["input_ids"], enc["attention_mask"]
        answers = [[] for _ in texts]
        past = None
        with torch.inference_mode():
            for j, field in enumerate(SCORED_FIELDS):
                pos = (mask.cumsum(-1) - 1).clamp(min=0)[:, -ids.shape[1]:]
                out = model(input_ids=ids, attention_mask=mask, position_ids=pos, past_key_values=past, use_cache=True)
                past = out.past_key_values
                scores = out.logits[:, -1, letter_ids[field]]
                pick = scores.argmax(-1).tolist()
                for b, p in enumerate(pick):
                    answers[b].append(f"{field}={LABELS[field][p]}")
                if j + 1 < len(SCORED_FIELDS):
                    nxt = f"\n{SCORED_FIELDS[j + 1]}:"
                    rows = [[letter_ids[field][p]] + tok.encode(nxt, add_special_tokens=False) for p in pick]
                    ids = torch.tensor(rows)
                    mask = torch.cat([mask, torch.ones_like(ids)], dim=1)
        return ["; ".join(a) for a in answers]

    return label


def load_claude(model: str = CLAUDE_MODEL, workers: int = 8) -> LabelFn:
    """Claude through the Anthropic API (third party: sanitized, approved data only)."""
    from concurrent.futures import ThreadPoolExecutor

    import anthropic

    client = anthropic.Anthropic()  # credentials from ANTHROPIC_API_KEY or an `ant auth login` profile
    system = [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]
    shots = []
    for q, a in EXAMPLES:
        shots += [{"role": "user", "content": q}, {"role": "assistant", "content": json.dumps(parse(a))}]

    def one(text: str) -> str:
        try:
            r = client.beta.messages.create(
                model=model, max_tokens=4000, system=system,
                messages=shots + [{"role": "user", "content": text}],
                output_config={"effort": CLAUDE_EFFORT, "format": {"type": "json_schema", "schema": LABEL_SCHEMA}},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            )
        except (anthropic.BadRequestError, anthropic.UnprocessableEntityError) as e:
            log.warning("request rejected (%s); stored as unknown", type(e).__name__)
            return ""
        if r.stop_reason in ("refusal", "max_tokens"):
            log.warning("no usable answer (stop reason %s); stored as unknown", r.stop_reason)
            return ""
        return next((b.text for b in r.content if b.type == "text"), "")

    def label(texts: list[str]) -> list[str]:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(one, texts))

    return label


def load_texts(clean_dir: Path) -> pd.Series:
    """The description text of every claim (same as train.py), in claim order."""
    df = tp.prepare(pd.read_parquet(clean_dir / "features.parquet"), pd.read_parquet(clean_dir / "diary_tasks.parquet"))
    return df["text"]


def read_cache(path: Path) -> pd.DataFrame:
    cols = ["text_sha", *LABELS, "valid"]
    return pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=cols)


def label_texts(texts: list[str], label_fn: LabelFn, path: Path, batch_size: int = 8, save_every: int = 64,
                fields=None) -> pd.DataFrame:
    """Label every text not yet in the cache at ``path``; returns the full cache. ``fields``: the
    labels this backend gives (default all); a reply is valid when all of those are."""
    fields = tuple(fields or LABELS)
    cache = read_cache(path)
    done = set(cache["text_sha"])
    todo = list(dict.fromkeys(t for t in texts if t and text_hash(t) not in done))
    log.info("%d texts to label (%d already cached)", len(todo), len(done))
    path.parent.mkdir(parents=True, exist_ok=True)
    rows, t0, n_done = [], time.time(), 0
    for i in range(0, len(todo), batch_size):
        batch = todo[i:i + batch_size]
        for t, reply in zip(batch, label_fn(batch)):
            lab = parse(reply)
            rows.append({"text_sha": text_hash(t), **lab, "valid": all(lab[k] != UNKNOWN for k in fields)})
        n_done += len(batch)
        if len(rows) >= save_every or n_done == len(todo):
            cache = pd.concat([cache, pd.DataFrame(rows)], ignore_index=True)
            cache.to_parquet(path, index=False)
            rows = []
            rate = n_done / (time.time() - t0)
            log.info("%d / %d labelled, %.2f texts/s, about %.0f min left, %.0f%% fully valid so far",
                     n_done, len(todo), rate, (len(todo) - n_done) / rate / 60, 100 * cache["valid"].mean())
    return cache


def labels_for(texts: pd.Series, cache: pd.DataFrame) -> pd.DataFrame:
    """Label columns aligned with ``texts``; empty or unlabelled texts get missing values."""
    lab = cache.drop_duplicates("text_sha").set_index("text_sha")[list(LABELS)]
    keys = texts.fillna("").map(lambda t: text_hash(t) if t else None)
    out = lab.reindex(keys.to_numpy())
    out.index = texts.index
    return out.where(out != UNKNOWN)


def report(texts: pd.Series, cache: pd.DataFrame) -> str:
    """Summary counts only: coverage, valid answers, label shares, and agreement with keyword flags."""
    import experiments as ex  # keyword patterns from Phase 4.2

    lab = labels_for(texts, cache)
    has = lab.notna().any(axis=1)
    lines = [f"Claims with labels: {int(has.sum()):,} of {len(texts):,} "
             f"({cache['text_sha'].nunique():,} unique texts labelled)",
             f"Replies fully valid: {cache['valid'].mean():.0%}", ""]
    for k in LABELS:
        share = cache[k].value_counts(normalize=True)
        lines.append(f"{k}: " + ", ".join(f"{v} {s:.0%}" for v, s in share.items()))
    lines.append("")
    low = texts.fillna("").str.lower()[has]
    checks = {"back_spine": "kw_back_spine", "knee": "kw_knee", "shoulder": "kw_shoulder", "eye": "kw_eye",
              "hand_wrist_finger": "kw_hand_finger", "neck": "kw_neck", "head_face": "kw_head"}
    lines.append("Body part vs keyword flag (claims with labels): of claims whose text has the keyword, "
                 "share labelled that body part or multiple; and of claims labelled that part, share with the keyword")
    for part, kw in checks.items():
        flag = low.str.contains(ex.KEYWORDS[kw], regex=True)
        body = lab.loc[has, "body"]
        recall = body[flag].isin([part, "multiple"]).mean() if flag.any() else float("nan")
        precision = flag[body == part].mean() if (body == part).any() else float("nan")
        lines.append(f"  {part}: keyword claims {int(flag.sum())}, labelled-as-keyword {recall:.0%}, "
                     f"labelled {int((body == part).sum())}, with keyword {precision:.0%}")
    for name, kw in (("type=fracture", "kw_fracture"), ("type=cut_puncture", "kw_laceration"),
                     ("surgery=yes", "kw_surgery"), ("type=burn", "kw_burn")):
        col, val = name.split("=")
        flag = low.str.contains(ex.KEYWORDS[kw], regex=True)
        got = lab.loc[has, col] == val
        lines.append(f"  {name}: keyword claims {int(flag.sum())}, labelled {got[flag].mean():.0%}; "
                     f"labelled {int(got.sum())}, with keyword {flag[got].mean() if got.any() else float('nan'):.0%}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Label injury descriptions with a local language model (4.5).")
    p.add_argument("cmd", choices=["run", "report"])
    p.add_argument("--clean-dir", default=str(tp.ROOT / "data" / "clean"))
    p.add_argument("--limit", type=int, default=None, help="label only a random sample of this many texts")
    p.add_argument("--batch-size", type=int, default=8)
    p.add_argument("--threads", type=int, default=8)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--subsample", type=int, default=None)
    p.add_argument("--backend", choices=["local", "local-scored", "anthropic"], default="local",
                   help="anthropic sends descriptions to a third party: sanitized, approved data only")
    a = p.parse_args(argv)
    clean_dir = Path(a.clean_dir)
    path = cache_path(clean_dir, CLAUDE_MODEL, "") if a.backend == "anthropic" else cache_path(clean_dir)
    if a.backend == "local-scored":
        path = path.with_name(path.name.replace(f"-{PROMPT_VERSION}.", f"-{SCORED_VERSION}."))
    tp.check_out_dir(path.parent)
    texts = load_texts(clean_dir)
    if a.cmd == "report":
        print(report(texts, read_cache(path)))
        return
    unique = [t for t in dict.fromkeys(texts.fillna("")) if t]
    if a.limit:
        rng = np.random.default_rng(a.seed)
        unique = [unique[i] for i in sorted(rng.choice(len(unique), size=min(a.limit, len(unique)), replace=False))]
    if a.subsample:  # a random part of the --limit sample (so earlier pilot labels can be compared)
        keep = np.random.default_rng(a.seed + 1).choice(len(unique), size=min(a.subsample, len(unique)), replace=False)
        unique = [unique[i] for i in sorted(keep)]
    if a.backend == "anthropic":
        label_texts(unique, load_claude(), path, batch_size=32, save_every=32)
    elif a.backend == "local-scored":
        try:
            label_texts(unique, load_scored_model(MODEL_ID, MODEL_REVISION, a.threads), path, a.batch_size,
                        save_every=a.batch_size, fields=SCORED_FIELDS)
        except LowMemory as e:
            log.warning("stopped: %s; labels so far are saved", e)
    else:
        label_texts(unique, load_model(MODEL_ID, MODEL_REVISION, a.threads), path, a.batch_size)
    print(report(texts, read_cache(path)))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    main()
