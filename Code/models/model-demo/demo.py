"""Local demo of the two models: the cost model and the complexity model, side by side.

    .venv/Scripts/python models/model-demo/demo.py           # Windows
    .venv/bin/python models/model-demo/demo.py               # macOS / Linux

On start it trains both models on claims injured before the holdout year (default 2024), about a
minute, then opens http://127.0.0.1:8060. The page has:
  * Held-out claims: a closed claim from the holdout year (never seen in training), with the cost
    estimate and the complexity estimate at each snapshot day, next to its final cost and which
    complexity factors actually happened.
  * Try a claim: type in a made-up claim and get both estimates for every snapshot day.

The two estimates are computed by separate models and never combined; neither reads the other.
Local only: the server binds to 127.0.0.1 and the page loads nothing from the internet.
Descriptions of real claims are not shown unless you pass --show-descriptions.
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
import threading
import time
import webbrowser
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
MODELS = HERE.parent
for p in (MODELS / "expected-payout-model", MODELS / "complexity-model"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import complexity_eval as cxe  # noqa: E402
import complexity_model as cxm  # noqa: E402
import cost_model as cm  # noqa: E402
import experiments as ex  # noqa: E402
import train as tp  # noqa: E402

log = logging.getLogger("model_demo")

INPUT_FIELDS = [  # (label, source column, block name)
    ("Loss Cause", "Loss Cause", "loss_cause"), ("Loss Nature", "Loss Nature", "loss_nature"),
    ("Division", "Insured Division", "division"), ("Tier 2", "Tier 2", "tier2"),
    ("Reporting lag (days)", "reporting_lag_days", "reporting_lag"),
    ("Entry lag (days)", "entry_lag_days", "entry_lag"),
    ("Tenure at injury (days)", "tenure_at_injury_days", "tenure"),
    ("Prior claims", "prior_claims", "prior_claims"), ("Injury year", "injury_year", "injury_year"),
    ("Loss Type", "Loss Type", "loss_type"), ("Time loss", "time_loss", "time_loss"),
]
FACTOR_LABELS = {"time_loss": "Time loss", "heavy_medical": "Heavy medical", "long_duration": "Long duration",
                 "escalation": "Escalation"}


def _clean(v):
    if v is None or v is pd.NA or (isinstance(v, float) and np.isnan(v)):
        return None
    if isinstance(v, (np.floating, float)):
        return float(v)
    if isinstance(v, (np.integer, np.bool_)):
        return v.item()
    return str(v)


class ModelsDemo:
    def __init__(self, ctx: ex.Context, diary: pd.DataFrame, holdout_year: int, show_descriptions: bool = False):
        self.ctx = dataclasses.replace(ctx, df=cxm.add_labels(ctx.df, diary))
        self.year, self.show_text = holdout_year, show_descriptions
        [(_, tr, te)] = ex.folds(self.ctx.df, [holdout_year])
        t0 = time.time()
        self.cost = cm.CostModel(self.ctx).fit(tr)
        self.cx = cxm.ComplexityModel(self.ctx).fit(tr)
        log.info("trained both models on %d claims in %.0fs", len(tr), time.time() - t0)
        self.weights = self.ctx.cfg["weights"]
        self.train_n, self.test_rows = len(tr), te
        self.train_years = (int(self.ctx.df.loc[tr, "injury_year"].min()), int(self.ctx.df.loc[tr, "injury_year"].max()))
        self.avail = {b.name: b.available_from for b in self.cost.blocks}
        self.cost_test = self.cost.fctx.df.loc[te]
        self.cx_test = self.cx.fctx.df.loc[te]
        self.by_num = dict(zip(self.cost_test["ClaimNum"], te))
        self.actual = pd.Series(np.expm1(self.ctx.y[te]), index=te)
        self.cost_pred, self.cx_pred = {}, {}
        cost_metrics, cx_metrics, realized = {}, {}, {}
        for day in self.ctx.stages:
            m = tp.eligible(self.cost_test, day)
            if not m.any():
                continue
            rows = te[m]
            p = self.cost.predict(self.cost_test.loc[m], day)
            self.cost_pred[day] = pd.DataFrame(p, index=rows)
            mt = tp.cost_metrics(p["low"], p["median"], p["high"], self.actual.loc[rows].to_numpy(), mean=p["mean"])
            cost_metrics[str(day)] = {"n": int(m.sum()), "miss_median": mt["miss_median"],
                                      "share_inside_range": mt["share_inside_range"], "bias_ratio": mt["bias_ratio"]}
            c = self._complexity(self.cx_test.loc[m], day)
            self.cx_pred[day] = pd.DataFrame(c, index=rows)
            labs = {f: self.cx_test.loc[m, f"lab_{f}"].to_numpy() for f in cxm.FACTORS}
            for f in cxm.FACTORS:
                ok = ~np.isnan(labs[f])
                r = cxe.calib(c[f"p_{f}"][ok], labs[f][ok])
                cx_metrics.setdefault(f, {})[str(day)] = {
                    "n": r["n"], "observed_rate": r["observed_rate"], "auc": r["auc"],
                    "predicted_over_observed": r["predicted_over_observed"]}
            if day in (0, 30):
                ok = ~np.isnan(np.column_stack(list(labs.values()))).any(axis=1)
                count = sum(labs[f][ok] for f in cxm.FACTORS)
                realized[str(day)] = {"n": int(ok.sum()), "spearman": float(pd.Series(c["score"][ok]).corr(
                    pd.Series(count), method="spearman"))}
        self.cost_metrics, self.cx_metrics, self.realized = cost_metrics, cx_metrics, realized

    # ------------------------------------------------------------------ complexity helpers
    def _complexity(self, frame: pd.DataFrame, day: int) -> dict[str, np.ndarray]:
        probs = self.cx.predict(frame, day)
        sub = cxm.subscores(probs, self.cx.reference, day)
        out = {"score": cxm.overall(sub, self.weights)}
        for f in cxm.FACTORS:
            out[f"sub_{f}"], out[f"p_{f}"], out[f"known_{f}"] = sub[f], np.asarray(probs[f], float), probs[f"known_{f}"]
        return out

    # ------------------------------------------------------------------ api payloads
    def summary(self) -> dict:
        cats = self.cost.train_categories
        return {
            "cost_model": "Three-part LightGBM ($0 / medical only / time loss) with description features",
            "complexity_model": "Chance of time loss, heavy medical, long duration and escalation, each ranked "
                                "against claims at the same stage and combined with the complexity weights",
            "train_claims": self.train_n, "train_years": list(self.train_years),
            "holdout_year": self.year, "holdout_claims": int(len(self.test_rows)), "stages": self.ctx.stages,
            "cost_metrics": self.cost_metrics, "complexity_metrics": self.cx_metrics, "realized": self.realized,
            "weights": {k: float(v) for k, v in self.weights.items()}, "factor_labels": FACTOR_LABELS,
            "options": {"loss_cause": cats.get("Loss Cause", []), "loss_nature": cats.get("Loss Nature", []),
                        "division": cats.get("Insured Division", []), "tier2": cats.get("Tier 2", []),
                        "loss_type": cats.get("Loss Type", [])},
            "available_from": {"loss_type": self.avail.get("loss_type"), "time_loss": self.avail.get("time_loss")},
        }

    def search(self, q: str, limit: int = 50) -> list[str]:
        q = (q or "").strip().lower()
        return [n for n in sorted(self.by_num) if q in n.lower()][:limit]

    def random_claim(self, rng=np.random.default_rng()) -> str:
        return str(rng.choice(sorted(self.by_num)))

    def _cost_rows(self, preds: dict[int, dict], actual: float | None) -> list[dict]:
        out = []
        for day in self.ctx.stages:
            p = preds.get(day)
            if p is None:
                out.append({"day": day, "open": False})
                continue
            row = {"day": day, "open": True, **{k: _clean(p[k]) for k in
                                                 ("low", "median", "high", "mean", "p_zero", "p_medical_only", "p_time_loss")}}
            if actual is not None:
                row["inside"] = bool(p["low"] <= actual <= p["high"])
            out.append(row)
        return out

    def _cx_rows(self, preds: dict[int, dict]) -> list[dict]:
        out = []
        for day in self.ctx.stages:
            p = preds.get(day)
            if p is None:
                out.append({"day": day, "open": False})
                continue
            out.append({"day": day, "open": True, "score": _clean(p["score"]),
                        "factors": {f: {"subscore": _clean(p[f"sub_{f}"]), "chance": _clean(p[f"p_{f}"]),
                                        "known": bool(p[f"known_{f}"])} for f in cxm.FACTORS}})
        return out

    def claim(self, num: str) -> dict | None:
        r = self.by_num.get(num)
        if r is None:
            return None
        row = self.cost_test.loc[r]
        actual = float(self.actual.loc[r])
        cost = {d: self.cost_pred[d].loc[r].to_dict() for d in self.cost_pred if r in self.cost_pred[d].index}
        cx = {d: self.cx_pred[d].loc[r].to_dict() for d in self.cx_pred if r in self.cx_pred[d].index}
        text = row.get("text") or ""
        labs = {f: self.cx_test.loc[r, f"lab_{f}"] for f in cxm.FACTORS}
        return {
            "claim_number": num,
            "injury_date": row["Date Of Injury"].strftime("%Y-%m-%d") if pd.notna(row["Date Of Injury"]) else None,
            "final_cost": actual, "days_to_close": _clean(row.get("days_to_close")),
            "inputs": [{"label": lab, "value": _clean(row.get(src)), "known_from": self.avail.get(blk, 0)}
                       for lab, src, blk in INPUT_FIELDS],
            "description": text if self.show_text else None, "description_words": len(text.split()),
            "cost": self._cost_rows(cost, actual),
            "complexity": self._cx_rows(cx),
            "happened": {f: (None if pd.isna(v) else bool(v)) for f, v in labs.items()},
        }

    def predict_new(self, claim: dict) -> dict:
        cost_frame = self.cost.new_claim_frame(claim)
        text = cost_frame["text"].iloc[0]
        E = self.cost.embed([text]) if text else np.zeros((1, self.cx.pca.mean.shape[0]), dtype=np.float32)
        base = cost_frame[[c for c in cost_frame if not c.startswith(("topic_", "bert_"))]]
        cx_frame = pd.concat([base, self.cx.text_columns([text], E)], axis=1)
        cost = {d: {k: v[0] for k, v in self.cost.predict(cost_frame, d).items()} for d in self.ctx.stages}
        cx = {d: {k: np.asarray(v)[0] for k, v in self._complexity(cx_frame, d).items()} for d in self.ctx.stages}
        return {"cost": self._cost_rows(cost, None), "complexity": self._cx_rows(cx)}


def create_app(demo: ModelsDemo):
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import HTMLResponse

    app = FastAPI(title="Cost and complexity models demo", docs_url=None, redoc_url=None)

    @app.get("/", response_class=HTMLResponse)
    def page():
        return PAGE

    @app.get("/api/summary")
    def summary():
        return demo.summary()

    @app.get("/api/claims")
    def claims(q: str = ""):
        return {"claims": demo.search(q)}

    @app.get("/api/random")
    def random_claim():
        return {"claim_number": demo.random_claim()}

    @app.get("/api/claims/{num}")
    def claim(num: str):
        c = demo.claim(num)
        if c is None:
            raise HTTPException(404, "not a held-out claim")
        return c

    @app.post("/api/predict")
    def predict(body: dict):
        try:
            return demo.predict_new(body)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e

    return app


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Claim Models Demo</title>
<style>
:root { --bg:#f6f7f9; --card:#fff; --ink:#1d2330; --muted:#5d6675; --line:#dde1e7; --accent:#2457c5;
        --range:#9db7ee; --good:#1d7a46; --bad:#b3261e; --actual:#d0352b; --cx:#7a4fc4; --cxsoft:#e6dcf7; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#14171c; --card:#1c2027; --ink:#e7eaf0; --muted:#9aa3b2; --line:#2e343e; --accent:#7ea2ff;
          --range:#3b5591; --good:#5cc98b; --bad:#ff8a80; --actual:#ff6b5e; --cx:#b79cf0; --cxsoft:#3a2d55; }
}
* { box-sizing: border-box; }
body { margin:0; font:14px/1.45 system-ui, -apple-system, "Segoe UI", Arial, sans-serif; background:var(--bg); color:var(--ink); }
header { padding:20px 24px 8px; }
h1 { margin:0; font-size:22px; }
.sub { color:var(--muted); margin-top:4px; }
main { padding:8px 24px 40px; max-width:1240px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; margin-top:16px; }
.two { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
@media (max-width: 1000px) { .two { grid-template-columns:1fr; } }
h2 { font-size:16px; margin:0 0 10px; }
h3 { font-size:14px; margin:16px 0 6px; }
.tag { display:inline-block; font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:.04em; padding:2px 7px; border-radius:999px; margin-right:6px; vertical-align:2px; }
.tag.cost { background:var(--range); color:var(--ink); }
.tag.cx { background:var(--cxsoft); color:var(--cx); }
table { border-collapse:collapse; width:100%; }
th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--line); vertical-align:middle; }
th { color:var(--muted); font-weight:600; font-size:12px; text-transform:uppercase; letter-spacing:.03em; }
td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; }
.tabs { display:flex; gap:6px; margin-top:16px; }
.tab { border:1px solid var(--line); background:var(--card); color:var(--ink); padding:8px 14px; border-radius:8px; cursor:pointer; font:inherit; }
.tab[aria-selected="true"] { border-color:var(--accent); color:var(--accent); font-weight:600; }
.row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
input, select, textarea, button { font:inherit; }
input, select, textarea { padding:7px 9px; border:1px solid var(--line); border-radius:7px; background:var(--card); color:var(--ink); }
button.primary { background:var(--accent); color:#fff; border:0; padding:8px 14px; border-radius:7px; cursor:pointer; }
button.plain { background:transparent; color:var(--accent); border:1px solid var(--line); padding:7px 12px; border-radius:7px; cursor:pointer; }
.grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(230px, 1fr)); gap:10px 14px; }
.grid label { display:flex; flex-direction:column; gap:4px; color:var(--muted); font-size:12px; }
.grid label.wide { grid-column:1 / -1; }
.facts { display:grid; grid-template-columns:repeat(auto-fill, minmax(170px, 1fr)); gap:10px; margin-bottom:12px; }
.fact { border:1px solid var(--line); border-radius:8px; padding:8px 10px; }
.fact .k { color:var(--muted); font-size:12px; }
.fact .v { font-size:17px; font-weight:600; }
.muted { color:var(--muted); }
.small { font-size:12px; }
.ok { color:var(--good); font-weight:600; }
.no { color:var(--bad); font-weight:600; }
.legend { display:flex; gap:16px; flex-wrap:wrap; color:var(--muted); font-size:12px; margin:6px 0 0; }
.sw { display:inline-block; width:14px; height:8px; vertical-align:middle; margin-right:5px; border-radius:2px; }
.hidden { display:none; }
.err { color:var(--bad); }
.score { display:inline-block; min-width:34px; text-align:center; font-weight:700; padding:1px 6px; border-radius:6px; background:var(--cxsoft); color:var(--cx); }
.chance { color:var(--muted); font-size:12px; }
svg text { fill:var(--muted); font-size:10px; }
@media (max-width: 760px) { main, header { padding-left:16px; padding-right:16px; } .chartcol { display:none; } }
</style>
</head>
<body>
<header>
  <h1>Cost and complexity models</h1>
  <div class="sub" id="info">Training both models…</div>
</header>
<main>
  <div class="two">
    <section class="card">
      <h2><span class="tag cost">Cost</span>Accuracy on held-out claims</h2>
      <table id="costmetrics"><thead></thead><tbody></tbody></table>
      <p class="muted small">Typical miss: median of max(actual ÷ predicted, predicted ÷ actual) − 1 (100% = off by 2×).
        Inside range: share whose final cost fell between low and high (target 80%). Bias: total average predicted ÷ total actual (1.00 = unbiased).</p>
    </section>
    <section class="card">
      <h2><span class="tag cx">Complexity</span>Accuracy on held-out claims</h2>
      <table id="cxmetrics"><thead></thead><tbody></tbody></table>
      <p class="muted small" id="realized"></p>
      <p class="muted small">Ranking (AUC): how well each factor's chance separates claims where it happened from those where it did not (0.5 = chance, 1.0 = perfect; "known" = already recorded by that day).</p>
    </section>
  </div>

  <div class="tabs" role="tablist">
    <button class="tab" role="tab" id="tab-held" aria-selected="true">Held-out claims</button>
    <button class="tab" role="tab" id="tab-try" aria-selected="false">Try a claim</button>
  </div>

  <section class="card" id="panel-held">
    <div class="row">
      <input id="search" list="claimlist" placeholder="Claim number" style="min-width:240px" aria-label="Claim number">
      <datalist id="claimlist"></datalist>
      <button class="primary" id="show">Show</button>
      <button class="plain" id="random">Random claim</button>
    </div>
    <div id="claim" class="hidden" style="margin-top:14px"></div>
  </section>

  <section class="card hidden" id="panel-try">
    <form id="tryform" class="grid">
      <label>Injury date<input type="date" name="injury_date" required></label>
      <label>Loss Cause<select name="loss_cause"></select></label>
      <label>Loss Nature<select name="loss_nature"></select></label>
      <label>Division<select name="division"></select></label>
      <label>Tier 2<select name="tier2"></select></label>
      <label>Reporting lag (days)<input type="number" name="reporting_lag_days" min="0" value="2"></label>
      <label>Entry lag (days)<input type="number" name="entry_lag_days" min="0" value="3"></label>
      <label>Tenure at injury (days)<input type="number" name="tenure_days" min="0" placeholder="unknown"></label>
      <label>Prior claims<input type="number" name="prior_claims" min="0" value="0"></label>
      <label>Loss Type <span id="lt-note"></span><select name="loss_type"></select></label>
      <label>Time loss <span id="tl-note"></span><select name="time_loss"><option value="">unknown</option><option value="0">no</option><option value="1">yes</option></select></label>
      <label>Loss agent<input name="loss_agent" placeholder="e.g. Box, Ladder"></label>
      <label class="wide">Accident description<textarea name="description" rows="3" placeholder="e.g. Employee lifted a heavy box and felt pain in lower back."></textarea></label>
      <div><button class="primary" type="submit">Predict</button> <span class="muted" id="trystatus"></span></div>
    </form>
    <div id="tryout" style="margin-top:14px"></div>
  </section>
</main>
<script>
const $ = (s, el=document) => el.querySelector(s);
const money = v => v == null ? "—" : "$" + Math.round(v).toLocaleString();
const pct = v => v == null ? "—" : Math.round(v * 100) + "%";
const num = (v, d=0) => v == null ? "—" : Number(v).toFixed(d);
const dayLabel = d => d === 0 ? "Intake" : "Day " + d;
const FACTORS = ["long_duration", "heavy_medical", "time_loss", "escalation"];
let LABELS = {};
function el(tag, attrs={}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) { if (k === "class") e.className = v; else e.setAttribute(k, v); }
  for (const k of kids) e.append(k instanceof Node ? k : document.createTextNode(k ?? ""));
  return e;
}
async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.json();
}

// ----- cost range chart: log scale $10 .. $1M
const W = 260, H = 34, LO = 1, HI = 6;
const xOf = v => { const l = Math.log10(Math.max(v, 10)); return 8 + (Math.min(Math.max(l, LO), HI) - LO) / (HI - LO) * (W - 16); };
function chart(p, actual) {
  const ns = "http://www.w3.org/2000/svg";
  const s = document.createElementNS(ns, "svg");
  s.setAttribute("viewBox", `0 0 ${W} ${H}`); s.setAttribute("width", W); s.setAttribute("height", H); s.setAttribute("role", "img");
  s.setAttribute("aria-label", `Range ${money(p.low)} to ${money(p.high)}, median ${money(p.median)}` + (actual != null ? `, actual ${money(actual)}` : ""));
  const add = (tag, a) => { const e = document.createElementNS(ns, tag); for (const k in a) e.setAttribute(k, a[k]); s.append(e); return e; };
  for (let d = LO; d <= HI; d++) {
    const x = 8 + (d - LO) / (HI - LO) * (W - 16);
    add("line", {x1:x, x2:x, y1:6, y2:22, stroke:"var(--line)"});
    const t = add("text", {x, y:32, "text-anchor":"middle"}); t.textContent = ["", "$10", "$100", "$1k", "$10k", "$100k", "$1M"][d];
  }
  add("rect", {x:xOf(p.low), y:9, width:Math.max(xOf(p.high) - xOf(p.low), 2), height:10, rx:3, fill:"var(--range)"});
  add("line", {x1:xOf(p.median), x2:xOf(p.median), y1:6, y2:22, stroke:"var(--accent)", "stroke-width":2.5});
  add("circle", {cx:xOf(p.mean), cy:14, r:3.5, fill:"var(--card)", stroke:"var(--ink)", "stroke-width":1.5});
  if (actual != null) add("line", {x1:xOf(actual), x2:xOf(actual), y1:3, y2:25, stroke:"var(--actual)", "stroke-width":2.5});
  return s;
}
function costTable(rows, actual) {
  const t = el("table"); const has = actual != null;
  t.append(el("thead", {}, el("tr", {}, el("th", {}, "Known at"), el("th", {class:"chartcol"}, "Range"),
    el("th", {class:"num"}, "Low"), el("th", {class:"num"}, "Median"), el("th", {class:"num"}, "High"), el("th", {class:"num"}, "Average"),
    el("th", {class:"num"}, "$0 / Medical / Time loss"), ...(has ? [el("th", {}, "In range?")] : []))));
  const tb = el("tbody");
  for (const r of rows) {
    if (!r.open) { tb.append(el("tr", {}, el("td", {}, dayLabel(r.day)), el("td", {colspan: has ? 7 : 6, class:"muted"}, "Already closed"))); continue; }
    tb.append(el("tr", {}, el("td", {}, dayLabel(r.day)), el("td", {class:"chartcol"}, chart(r, actual)),
      el("td", {class:"num"}, money(r.low)), el("td", {class:"num"}, money(r.median)), el("td", {class:"num"}, money(r.high)),
      el("td", {class:"num"}, money(r.mean)), el("td", {class:"num chance"}, `${pct(r.p_zero)} / ${pct(r.p_medical_only)} / ${pct(r.p_time_loss)}`),
      ...(has ? [el("td", {class: r.inside ? "ok" : "no"}, r.inside ? "yes" : "no")] : [])));
  }
  t.append(tb);
  const wrap = el("div"); wrap.append(t);
  const sw = (c, txt, round) => el("span", {}, Object.assign(el("span", {class:"sw"}), {style:`background:${c};${round ? "border-radius:50%;width:9px;height:9px" : ""}`}), txt);
  const L = el("div", {class:"legend"}, sw("var(--range)", "low–high range (80%)"), sw("var(--accent)", "median"), sw("var(--ink)", "average", true));
  if (has) L.append(sw("var(--actual)", "final cost"));
  wrap.append(L);
  return wrap;
}
function cxTable(rows, happened) {
  const t = el("table");
  t.append(el("thead", {}, el("tr", {}, el("th", {}, "Known at"), el("th", {class:"num"}, "Score"),
    ...FACTORS.map(f => el("th", {class:"num"}, LABELS[f] || f)))));
  const tb = el("tbody");
  for (const r of rows) {
    if (!r.open) { tb.append(el("tr", {}, el("td", {}, dayLabel(r.day)), el("td", {colspan:5, class:"muted"}, "Already closed"))); continue; }
    tb.append(el("tr", {}, el("td", {}, dayLabel(r.day)), el("td", {class:"num"}, el("span", {class:"score"}, num(r.score))),
      ...FACTORS.map(f => { const x = r.factors[f];
        const ch = x.known ? (x.chance >= 0.5 ? "happened" : "ruled out") : pct(x.chance) + " chance";
        return el("td", {class:"num"}, num(x.subscore), " ", el("span", {class:"chance"}, `(${ch})`)); })));
  }
  if (happened) {
    tb.append(el("tr", {}, el("td", {}, el("strong", {}, "What happened")), el("td", {}),
      ...FACTORS.map(f => el("td", {class: "num " + (happened[f] ? "no" : "muted")}, happened[f] == null ? "—" : happened[f] ? "Yes" : "No"))));
  }
  t.append(tb);
  const wrap = el("div"); wrap.append(t,
    el("p", {class:"muted small"}, "Score 0–100: weighted average of the four sub-scores. Each sub-score ranks the claim's chance against claims at the same stage (50 = typical)."));
  return wrap;
}
function pair(cost, cx, actual, happened) {
  const c1 = el("section", {class:"card"}, el("h2", {}, el("span", {class:"tag cost"}, "Cost"), "Estimate at each day"), costTable(cost, actual));
  const c2 = el("section", {class:"card"}, el("h2", {}, el("span", {class:"tag cx"}, "Complexity"), "Estimate at each day"), cxTable(cx, happened));
  const wrap = el("div"); wrap.append(c1, c2); return wrap;
}

// ----- summary
async function loadSummary() {
  const S = await api("/api/summary");
  LABELS = S.factor_labels;
  $("#info").textContent = `Both trained on ${S.train_claims.toLocaleString()} closed claims injured ${S.train_years[0]}–${S.train_years[1]}; held out: ${S.holdout_claims.toLocaleString()} closed claims injured in ${S.holdout_year}. Separate models, never combined. Runs locally.`;
  const days = S.stages.map(String).filter(d => S.cost_metrics[d]);
  $("#costmetrics thead").append(el("tr", {}, el("th", {}, ""), ...days.map(d => el("th", {class:"num"}, dayLabel(+d)))));
  const line = (label, f) => el("tr", {}, el("td", {}, label), ...days.map(d => el("td", {class:"num"}, f(S.cost_metrics[d]))));
  $("#costmetrics tbody").append(line("Claims", m => m.n.toLocaleString()), line("Typical miss", m => pct(m.miss_median)),
    line("Inside range", m => pct(m.share_inside_range)), line("Bias", m => num(m.bias_ratio, 2)));
  $("#cxmetrics thead").append(el("tr", {}, el("th", {}, "Ranking (AUC)"), ...days.map(d => el("th", {class:"num"}, dayLabel(+d)))));
  for (const f of FACTORS) {
    const m = S.complexity_metrics[f] || {};
    $("#cxmetrics tbody").append(el("tr", {}, el("td", {}, LABELS[f]), ...days.map(d => {
      const v = m[d]; return el("td", {class:"num"}, !v ? "—" : (v.observed_rate >= 1 || v.auc == null || v.auc >= 0.999) ? "known" : num(v.auc, 2)); })));
  }
  const r = S.realized;
  if (r["0"]) $("#realized").textContent = `Overall score vs how many of the four outcomes actually happened (Spearman): ${num(r["0"].spearman, 2)} at intake` + (r["30"] ? `, ${num(r["30"].spearman, 2)} at day 30.` : ".");
  for (const [name, values] of Object.entries(S.options)) {
    const sel = $(`select[name=${name}]`); if (!sel) continue;
    sel.append(el("option", {value:""}, "unknown")); for (const v of values) sel.append(el("option", {value:v}, v));
  }
  $("#lt-note").textContent = `(used from day ${S.available_from.loss_type})`;
  $("#tl-note").textContent = `(used from day ${S.available_from.time_loss})`;
  $("#tryform").injury_date.value = `${S.holdout_year}-06-15`;
  const list = await api("/api/claims?q=");
  for (const n of list.claims) $("#claimlist").append(el("option", {value:n}));
}

// ----- held-out claims
async function showClaim(id) {
  const box = $("#claim"); box.classList.remove("hidden"); box.textContent = "Loading…";
  try {
    const c = await api("/api/claims/" + encodeURIComponent(id));
    box.textContent = "";
    const fact = (k, v) => el("div", {class:"fact"}, el("div", {class:"k"}, k), el("div", {class:"v"}, v));
    box.append(el("div", {class:"facts"}, fact("Claim", c.claim_number), fact("Injury date", c.injury_date || "—"),
      fact("Final cost", money(c.final_cost)), fact("Days to close", c.days_to_close == null ? "—" : Math.round(c.days_to_close).toLocaleString())));
    box.append(pair(c.cost, c.complexity, c.final_cost, c.happened));
    const inp = el("table");
    inp.append(el("thead", {}, el("tr", {}, el("th", {}, "Input"), el("th", {}, "Value"), el("th", {}, "Known from"))));
    const tb = el("tbody");
    for (const i of c.inputs) tb.append(el("tr", {}, el("td", {}, i.label), el("td", {}, i.value == null ? "—" : String(i.value)), el("td", {class:"muted"}, i.known_from ? `day ${i.known_from}` : "intake")));
    tb.append(el("tr", {}, el("td", {}, "Description"), el("td", {}, c.description != null ? c.description : `${c.description_words} words (hidden; start with --show-descriptions to show)`), el("td", {class:"muted"}, "intake")));
    inp.append(tb);
    box.append(el("h3", {}, "What the models knew (both use the same inputs)"), inp);
  } catch (e) { box.textContent = ""; box.append(el("div", {class:"err"}, "Could not load claim: " + e.message)); }
}
$("#show").onclick = () => { const v = $("#search").value.trim(); if (v) showClaim(v); };
$("#search").addEventListener("keydown", e => { if (e.key === "Enter") $("#show").click(); });
let timer;
$("#search").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(async () => {
  const list = await api("/api/claims?q=" + encodeURIComponent($("#search").value));
  const dl = $("#claimlist"); dl.textContent = ""; for (const n of list.claims) dl.append(el("option", {value:n})); }, 200); });
$("#random").onclick = async () => { const r = await api("/api/random"); $("#search").value = r.claim_number; showClaim(r.claim_number); };

// ----- try a claim
$("#tryform").addEventListener("submit", async e => {
  e.preventDefault();
  const body = Object.fromEntries(new FormData(e.target).entries());
  $("#trystatus").textContent = "Predicting… (the first description loads the language model, which can take a few seconds)";
  try {
    const r = await api("/api/predict", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
    $("#tryout").textContent = ""; $("#tryout").append(pair(r.cost, r.complexity, null, null));
    $("#trystatus").textContent = "";
  } catch (err) { $("#trystatus").textContent = ""; $("#tryout").textContent = ""; $("#tryout").append(el("div", {class:"err"}, "Could not predict: " + err.message)); }
});

for (const [tab, panel] of [["#tab-held", "#panel-held"], ["#tab-try", "#panel-try"]]) {
  $(tab).onclick = () => {
    for (const t of document.querySelectorAll(".tab")) t.setAttribute("aria-selected", "false");
    $(tab).setAttribute("aria-selected", "true");
    $("#panel-held").classList.toggle("hidden", panel !== "#panel-held");
    $("#panel-try").classList.toggle("hidden", panel !== "#panel-try");
  };
}
loadSummary().catch(e => { $("#info").textContent = "Could not load the models: " + e.message; });
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Local demo of the cost and complexity models.")
    p.add_argument("--holdout-year", type=int, default=2024,
                   help="train on claims injured before this year; demo on closed claims from it")
    p.add_argument("--port", type=int, default=8060)
    p.add_argument("--clean-dir", default=str(tp.ROOT / "data" / "clean"))
    p.add_argument("--config", default=str(tp.ROOT / "config" / "weights.yaml"))
    p.add_argument("--show-descriptions", action="store_true",
                   help="show real claims' descriptions (they stay local, but mind screen sharing)")
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args(argv)

    import uvicorn

    log.info("loading data and training both models (about a minute)...")
    clean = Path(a.clean_dir)
    ctx = ex.load_context(clean, Path(a.config))
    demo = ModelsDemo(ctx, pd.read_parquet(clean / "diary_tasks.parquet"), a.holdout_year, a.show_descriptions)
    url = f"http://127.0.0.1:{a.port}"
    log.info("demo ready at %s (Ctrl+C to stop)", url)
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(demo), host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    main()
