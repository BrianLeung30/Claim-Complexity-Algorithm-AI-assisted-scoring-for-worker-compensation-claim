"""Local demo of the selected expected-payout (cost) model, with a small web page.

    .venv/Scripts/python models/expected-payout-model/demo.py            # Windows
    .venv/bin/python models/expected-payout-model/demo.py                # macOS / Linux

On start it trains the selected model (see cost_model.py) on claims injured before the holdout
year (default 2024), which takes about a minute, then opens http://127.0.0.1:8050. The page has:
  * Held-out claims: pick a closed claim from the holdout year (never seen in training) and see
    the predicted range at each snapshot day next to what the claim actually cost.
  * Try a claim: type in a made-up claim and get its predicted range.

Local only: the server binds to 127.0.0.1 and the page loads nothing from the internet.
Descriptions of real claims are not shown unless you pass --show-descriptions.
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
import webbrowser
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import cost_model as cm  # noqa: E402
import experiments as ex  # noqa: E402
import train as tp  # noqa: E402

log = logging.getLogger("demo")

INPUT_FIELDS = [  # (label, source column, block name)
    ("Loss Cause", "Loss Cause", "loss_cause"), ("Loss Nature", "Loss Nature", "loss_nature"),
    ("Division", "Insured Division", "division"), ("Tier 2", "Tier 2", "tier2"),
    ("Reporting lag (days)", "reporting_lag_days", "reporting_lag"),
    ("Entry lag (days)", "entry_lag_days", "entry_lag"),
    ("Tenure at injury (days)", "tenure_at_injury_days", "tenure"),
    ("Prior claims", "prior_claims", "prior_claims"), ("Injury year", "injury_year", "injury_year"),
    ("Loss Type", "Loss Type", "loss_type"), ("Time loss", "time_loss", "time_loss"),
]


def _clean(v):
    if v is None or (isinstance(v, float) and np.isnan(v)) or v is pd.NA:
        return None
    if isinstance(v, (np.floating, float)):
        return float(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    return str(v)


class Demo:
    def __init__(self, ctx: ex.Context, holdout_year: int, show_descriptions: bool = False):
        self.ctx, self.year, self.show_text = ctx, holdout_year, show_descriptions
        [(_, tr, te)] = ex.folds(ctx.df, [holdout_year])
        t0 = time.time()
        self.model = cm.CostModel(ctx).fit(tr)
        self.train_n, self.test_rows = len(tr), te
        self.train_years = (int(ctx.df.loc[tr, "injury_year"].min()), int(ctx.df.loc[tr, "injury_year"].max()))
        log.info("trained on %d claims in %.0fs", len(tr), time.time() - t0)
        self.avail = {b.name: b.available_from for b in self.model.blocks}
        self.test = self.model.fctx.df.loc[te]
        self.by_num = {n: r for n, r in zip(self.test["ClaimNum"], te)}
        self.actual = pd.Series(np.expm1(ctx.y[te]), index=te)
        self.pred = {}
        metrics = {}
        for day in ctx.stages:
            m = tp.eligible(self.test, day)
            p = self.model.predict(self.test.loc[m], day)
            self.pred[day] = pd.DataFrame(p, index=te[m])
            mt = tp.cost_metrics(p["low"], p["median"], p["high"], self.actual.loc[te[m]].to_numpy(), mean=p["mean"])
            metrics[str(day)] = {"n": int(m.sum()), "miss_median": mt["miss_median"],
                                 "share_inside_range": mt["share_inside_range"], "bias_ratio": mt["bias_ratio"]}
        self.metrics = metrics

    # ------------------------------------------------------------------ api payloads
    def summary(self) -> dict:
        cats = self.model.train_categories
        return {
            "model": "Three-part LightGBM mixture ($0 / medical only / time loss) with description topics "
                     "and compressed Industry-BERT (feat_text_lean)",
            "train_claims": self.train_n, "train_years": list(self.train_years),
            "holdout_year": self.year, "holdout_claims": int(len(self.test_rows)),
            "stages": self.ctx.stages, "metrics": self.metrics,
            "options": {"loss_cause": cats.get("Loss Cause", []), "loss_nature": cats.get("Loss Nature", []),
                        "division": cats.get("Insured Division", []), "tier2": cats.get("Tier 2", []),
                        "loss_type": cats.get("Loss Type", [])},
            "available_from": {"loss_type": self.avail.get("loss_type"), "time_loss": self.avail.get("time_loss")},
        }

    def search(self, q: str, limit: int = 50) -> list[str]:
        q = (q or "").strip().lower()
        nums = sorted(self.by_num)
        return [n for n in nums if q in n.lower()][:limit]

    def random_claim(self, rng=np.random.default_rng()) -> str:
        return str(rng.choice(sorted(self.by_num)))

    def _rows(self, preds: dict[int, dict], actual: float | None) -> list[dict]:
        out = []
        for day in self.ctx.stages:
            p = preds.get(day)
            if p is None:
                out.append({"day": day, "open": False})
                continue
            row = {"day": day, "open": True, **{k: _clean(v) for k, v in p.items()}}
            if actual is not None:
                row["inside"] = bool(p["low"] <= actual <= p["high"])
            out.append(row)
        return out

    def claim(self, num: str) -> dict | None:
        r = self.by_num.get(num)
        if r is None:
            return None
        row = self.test.loc[r]
        actual = float(self.actual.loc[r])
        preds = {d: self.pred[d].loc[r].to_dict() for d in self.ctx.stages if r in self.pred[d].index}
        text = row.get("text") or ""
        inputs = [{"label": lab, "value": _clean(row.get(src)), "known_from": self.avail.get(blk, 0)}
                  for lab, src, blk in INPUT_FIELDS]
        return {
            "claim_number": num,
            "injury_date": row["Date Of Injury"].strftime("%Y-%m-%d") if pd.notna(row["Date Of Injury"]) else None,
            "final_cost": actual, "days_to_close": _clean(row.get("days_to_close")),
            "inputs": inputs,
            "description": text if self.show_text else None,
            "description_words": len(text.split()),
            "predictions": self._rows(preds, actual),
        }

    def predict_new(self, claim: dict) -> dict:
        frame = self.model.new_claim_frame(claim)
        preds = {d: {k: v[0] for k, v in self.model.predict(frame, d).items()} for d in self.ctx.stages}
        return {"predictions": self._rows(preds, None)}


def create_app(demo: Demo):
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import HTMLResponse

    app = FastAPI(title="Expected-payout model demo", docs_url=None, redoc_url=None)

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
<title>Cost Model Demo</title>
<style>
:root { --bg:#f6f7f9; --card:#fff; --ink:#1d2330; --muted:#5d6675; --line:#dde1e7; --accent:#2457c5;
        --range:#9db7ee; --good:#1d7a46; --bad:#b3261e; --actual:#d0352b; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#14171c; --card:#1c2027; --ink:#e7eaf0; --muted:#9aa3b2; --line:#2e343e; --accent:#7ea2ff;
          --range:#3b5591; --good:#5cc98b; --bad:#ff8a80; --actual:#ff6b5e; }
}
* { box-sizing: border-box; }
body { margin:0; font:14px/1.45 system-ui, -apple-system, "Segoe UI", Arial, sans-serif; background:var(--bg); color:var(--ink); }
header { padding:20px 24px 8px; }
h1 { margin:0; font-size:22px; }
.sub { color:var(--muted); margin-top:4px; }
main { padding:8px 24px 40px; max-width:1180px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; margin-top:16px; }
h2 { font-size:16px; margin:0 0 10px; }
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
.ok { color:var(--good); font-weight:600; }
.no { color:var(--bad); font-weight:600; }
.legend { display:flex; gap:16px; flex-wrap:wrap; color:var(--muted); font-size:12px; margin:6px 0 0; }
.sw { display:inline-block; width:14px; height:8px; vertical-align:middle; margin-right:5px; border-radius:2px; }
.hidden { display:none; }
.parts { font-size:12px; color:var(--muted); white-space:nowrap; }
.err { color:var(--bad); }
svg text { fill:var(--muted); font-size:10px; }
@media (max-width: 760px) { main, header { padding-left:16px; padding-right:16px; } .chartcol { display:none; } }
</style>
</head>
<body>
<header>
  <h1>Expected-payout model demo</h1>
  <div class="sub" id="modelinfo">Training the model…</div>
</header>
<main>
  <section class="card">
    <h2>Accuracy on held-out claims</h2>
    <div class="muted" id="heldoutinfo"></div>
    <table id="metrics"><thead></thead><tbody></tbody></table>
    <div class="muted" style="margin-top:6px;font-size:12px">Typical miss: median of how far off the median prediction was, as max(actual ÷ predicted, predicted ÷ actual) − 1 (100% = off by 2×).
      Inside range: share of claims whose final cost fell between low and high (target 80%). Bias: total of average predictions ÷ total actual (1.00 = unbiased).
      Later days only score claims still open on that day.</div>
  </section>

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

// ----- range chart: log scale $10 .. $1M
const W = 300, H = 34, LO = 1, HI = 6;
const xOf = v => { const l = Math.log10(Math.max(v, 10)); return 8 + (Math.min(Math.max(l, LO), HI) - LO) / (HI - LO) * (W - 16); };
function chart(p, actual) {
  const ns = "http://www.w3.org/2000/svg";
  const s = document.createElementNS(ns, "svg");
  s.setAttribute("viewBox", `0 0 ${W} ${H}`); s.setAttribute("width", W); s.setAttribute("height", H);
  s.setAttribute("role", "img");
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
function legend(withActual) {
  const sw = (c, txt, round) => el("span", {}, Object.assign(el("span", {class:"sw"}), {style:`background:${c};${round ? "border-radius:50%;width:9px;height:9px" : ""}`}), txt);
  const L = el("div", {class:"legend"}, sw("var(--range)", "low–high range (80%)"), sw("var(--accent)", "median"), sw("var(--ink)", "average", true));
  if (withActual) L.append(sw("var(--actual)", "actual final cost"));
  return L;
}
function predTable(rows, actual) {
  const t = el("table");
  const hasActual = actual != null;
  t.append(el("thead", {}, el("tr", {}, el("th", {}, "Day"), el("th", {class:"chartcol"}, "Range"),
    el("th", {class:"num"}, "Low"), el("th", {class:"num"}, "Median"), el("th", {class:"num"}, "High"),
    el("th", {class:"num"}, "Average"), el("th", {}, "Chance of $0 / medical only / time loss"),
    ...(hasActual ? [el("th", {}, "Actual in range?")] : []))));
  const tb = el("tbody");
  for (const r of rows) {
    if (!r.open) { tb.append(el("tr", {}, el("td", {}, String(r.day)), el("td", {colspan: hasActual ? 7 : 6, class:"muted"}, "Claim had already closed — no prediction needed at this day."))); continue; }
    tb.append(el("tr", {}, el("td", {}, String(r.day)), el("td", {class:"chartcol"}, chart(r, actual)),
      el("td", {class:"num"}, money(r.low)), el("td", {class:"num"}, money(r.median)), el("td", {class:"num"}, money(r.high)),
      el("td", {class:"num"}, money(r.mean)), el("td", {class:"parts"}, `${pct(r.p_zero)} / ${pct(r.p_medical_only)} / ${pct(r.p_time_loss)}`),
      ...(hasActual ? [el("td", {class: r.inside ? "ok" : "no"}, r.inside ? "yes" : "no")] : [])));
  }
  t.append(tb);
  const wrap = el("div"); wrap.append(t, legend(hasActual));
  return wrap;
}

// ----- summary
let SUMMARY;
async function loadSummary() {
  SUMMARY = await api("/api/summary");
  $("#modelinfo").textContent = `${SUMMARY.model}. Trained on ${SUMMARY.train_claims.toLocaleString()} closed claims injured ${SUMMARY.train_years[0]}–${SUMMARY.train_years[1]}. Runs locally.`;
  $("#heldoutinfo").textContent = `Held out: ${SUMMARY.holdout_claims.toLocaleString()} closed claims injured in ${SUMMARY.holdout_year}, never seen in training.`;
  const days = SUMMARY.stages.map(String);
  $("#metrics thead").append(el("tr", {}, el("th", {}, ""), ...days.map(d => el("th", {class:"num"}, "Day " + d))));
  const line = (label, f) => el("tr", {}, el("td", {}, label), ...days.map(d => el("td", {class:"num"}, f(SUMMARY.metrics[d]))));
  const tb = $("#metrics tbody");
  tb.append(line("Claims scored", m => m.n.toLocaleString()), line("Typical miss", m => pct(m.miss_median)),
            line("Inside range", m => pct(m.share_inside_range)), line("Bias of average", m => m.bias_ratio == null ? "—" : m.bias_ratio.toFixed(2)));
  for (const [name, values] of Object.entries(SUMMARY.options)) {
    const sel = $(`select[name=${name}]`); if (!sel) continue;
    sel.append(el("option", {value:""}, "unknown"));
    for (const v of values) sel.append(el("option", {value:v}, v));
  }
  $("#lt-note").textContent = `(used from day ${SUMMARY.available_from.loss_type})`;
  $("#tl-note").textContent = `(used from day ${SUMMARY.available_from.time_loss})`;
  $("#tryform").injury_date.value = `${SUMMARY.holdout_year}-06-15`;
  const list = await api("/api/claims?q=");
  for (const n of list.claims) $("#claimlist").append(el("option", {value:n}));
}

// ----- held-out claims
async function showClaim(num) {
  const box = $("#claim"); box.classList.remove("hidden"); box.textContent = "Loading…";
  try {
    const c = await api("/api/claims/" + encodeURIComponent(num));
    box.textContent = "";
    const fact = (k, v) => el("div", {class:"fact"}, el("div", {class:"k"}, k), el("div", {class:"v"}, v));
    box.append(el("div", {class:"facts"}, fact("Claim", c.claim_number), fact("Injury date", c.injury_date || "—"),
      fact("Actual final cost", money(c.final_cost)), fact("Days to close", c.days_to_close == null ? "—" : Math.round(c.days_to_close).toLocaleString())));
    const inp = el("table");
    inp.append(el("thead", {}, el("tr", {}, el("th", {}, "Input"), el("th", {}, "Value"), el("th", {}, "Known from"))));
    const tb = el("tbody");
    for (const i of c.inputs) tb.append(el("tr", {}, el("td", {}, i.label), el("td", {}, i.value == null ? "—" : String(i.value)), el("td", {class:"muted"}, i.known_from ? `day ${i.known_from}` : "intake")));
    tb.append(el("tr", {}, el("td", {}, "Description"), el("td", {}, c.description != null ? c.description : `${c.description_words} words (hidden; start with --show-descriptions to show)`), el("td", {class:"muted"}, "intake")));
    inp.append(tb);
    box.append(el("h2", {}, "Prediction at each snapshot day"), predTable(c.predictions, c.final_cost),
               el("h2", {style:"margin-top:16px"}, "What the model knew"), inp);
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
    $("#tryout").textContent = ""; $("#tryout").append(el("h2", {}, "Predicted cost at each snapshot day"), predTable(r.predictions, null));
    $("#trystatus").textContent = "";
  } catch (err) { $("#trystatus").textContent = ""; $("#tryout").textContent = ""; $("#tryout").append(el("div", {class:"err"}, "Could not predict: " + err.message)); }
});

// ----- tabs
for (const [tab, panel] of [["#tab-held", "#panel-held"], ["#tab-try", "#panel-try"]]) {
  $(tab).onclick = () => {
    for (const t of document.querySelectorAll(".tab")) t.setAttribute("aria-selected", "false");
    $(tab).setAttribute("aria-selected", "true");
    $("#panel-held").classList.toggle("hidden", panel !== "#panel-held");
    $("#panel-try").classList.toggle("hidden", panel !== "#panel-try");
  };
}
loadSummary().catch(e => { $("#modelinfo").textContent = "Could not load the model summary: " + e.message; });
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Local demo of the expected-payout model.")
    p.add_argument("--holdout-year", type=int, default=2024,
                   help="train on claims injured before this year; demo on closed claims from it")
    p.add_argument("--port", type=int, default=8050)
    p.add_argument("--clean-dir", default=str(tp.ROOT / "data" / "clean"))
    p.add_argument("--config", default=str(tp.ROOT / "config" / "weights.yaml"))
    p.add_argument("--show-descriptions", action="store_true",
                   help="show real claims' descriptions on the page (they stay local, but mind screen sharing)")
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args(argv)

    import uvicorn

    log.info("loading data and training the model (about a minute)...")
    ctx = ex.load_context(Path(a.clean_dir), Path(a.config))
    demo = Demo(ctx, a.holdout_year, a.show_descriptions)
    url = f"http://127.0.0.1:{a.port}"
    log.info("demo ready at %s (Ctrl+C to stop)", url)
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(demo), host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    main()
