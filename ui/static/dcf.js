/* The Lynch Pin · Quant Portal — DCF model: the engine's bear / base / bull 5-year cases as editable assumptions next
   to the reported 5 years, the returns recomputed on every edit, and bars of revenue, EPS and cash flow, reported and
   projected, on a canvas (drawn like the trading view and the backtest: no libraries).

   ui/dcf.py prefills it (its docstring has the model): base = the reverse DCF (EPS compounding at the engine's average
   5Y rate from the NTM consensus, exiting at its terminal forward P/E); bear / bull = the EPS growth and exit P/E that
   deliver the engine's bear / bull ROI at the base case's PEG. ``project`` below is ui/dcf.py's ``project``: the model
   is a few hundred floating-point operations, so the page runs it on each keystroke instead of asking the server.
   Opened by "DCF model" under View chart. Depends on app.js helpers ($, el). */
"use strict";

(() => {
  const YEARS = 5;
  const SC = ["bear", "base", "bull"];
  const NAME = { bear: "Bear", base: "Base", bull: "Bull" };
  const COLOR = { bear: "#FF4B2B", base: "#5D9CEC", bull: "#2ECC71" };
  const C = { grid: "#222222", text: "#8E8E8E", title: "#B0B0B0", hist: "#6B7A8F", ocf: "#323A46", sep: "#4A4A4A",
    whisker: "rgba(255,255,255,.8)", zero: "#555555" };
  // [key, label, unit, hint, can be negative (no decimal pad on iOS: it has no minus key)]
  const ROWS = [
    ["rev_growth", "Revenue growth", "%/yr", "Revenue's compound growth a year over 5 years, from the next twelve months' consensus. Editing it keeps the net margin: EPS growth follows.", true],
    ["eps_growth", "EPS growth", "%/yr", "EPS's compound growth a year over 5 years, from the NTM consensus EPS. Historical: the trailing EPS trend. Editing it moves the net margin.", true],
    ["net_margin", "Net margin", "% at exit", "Net income / revenue in the exit year. Editing it moves EPS growth (revenue and share count held). Historical: the average.", false],
    ["fcf_margin", "FCF margin", "% at exit", "Free cash flow / revenue in the exit year (it moves in a straight line from today's). Historical: the average.", true],
    ["shares", "Share count", "%/yr", "Diluted shares' change a year: negative = buybacks. Editing it keeps the net margin: EPS growth follows.", true],
    ["pe", "Exit P/E", "× fwd", "The forward P/E the stock trades at in 5 years. Historical: the median trailing P/E of the last 5 years.", false],
    ["pfcf", "Exit P/FCF", "× fwd", "The forward price / free cash flow in 5 years. Historical: the median at the fiscal year ends.", false],
  ];
  const LIMIT = { rev_growth: [-90, 500], eps_growth: [-90, 500], net_margin: [0, 100], fcf_margin: [-100, 100],
    shares: [-50, 50], pe: [0, 1000], pfcf: [0, 1000] };
  const PRESETS = [["blended", "Blended"], ["midcycle", "Mid-Cycle"], ["peg", "PEG"]];
  const D = { data: null, sym: "", a: null, pre: null, in: null, res: null, pick: "base", inputs: {}, cells: {},
    wCells: {}, weights: { bear: 25, base: 50, bull: 25 }, preset: null, ro: null, geo: null, raf: 0 };
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const copy = (o) => JSON.parse(JSON.stringify(o));
  const defaultWeights = () => {
    const w = D.data && D.data.weights;
    return (w && isNum(w.bear) && isNum(w.base) && isNum(w.bull))
      ? { bear: w.bear, base: w.base, bull: w.bull }
      : { bear: 25, base: 50, bull: 25 };
  };

  /* ── formatting ─────────────────────────────────────────────────────────── */
  const fmtIn = (v) => (isNum(v) ? String(+v.toFixed(1)) : "");
  const pct = (v, d = 1) => (isNum(v) ? `${v < 0 ? "−" : ""}${Math.abs(v).toFixed(d)}%` : "–");
  const signedPct = (v) => (isNum(v) ? `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(0)}%` : "–");
  const fmtCache = new Map();
  function nf(cur, compact, digits) {
    const key = `${cur}|${compact}|${digits}`;
    if (!fmtCache.has(key)) {
      let f;
      try {
        f = new Intl.NumberFormat(undefined, { style: "currency", currency: cur || "USD", maximumFractionDigits: digits,
          minimumFractionDigits: compact ? 0 : digits, ...(compact ? { notation: "compact" } : {}) });
      } catch (_) { f = { format: (v) => v.toFixed(digits) }; }
      fmtCache.set(key, f);
    }
    return fmtCache.get(key);
  }
  const price = (v) => (isNum(v) ? nf(D.data.currency, false, 2).format(v) : "–");
  const priceR = (v) => (isNum(v) ? nf(D.data.currency, false, Math.abs(v) >= 100 ? 0 : 2).format(v) : "–");  // results: narrow
  const wide = (text) => el("span", { class: "dcf-wide" }, text);  // dropped on phones (app.css)
  const money = (v) => (isNum(v) ? nf(D.data.fin_currency, true, 1).format(v) : "–");
  const short = (v) => (isNum(v) ? nf(D.data.fin_currency, true, Math.abs(v) >= 1e12 ? 1 : 0).format(v) : "–");

  /* ── the model (ui/dcf.py) ──────────────────────────────────────────────── */
  function marginOf(sc) {
    return D.a.m * ((1 + sc.eps_growth / 100) * (1 + sc.shares / 100) / (1 + sc.rev_growth / 100)) ** YEARS * 100;
  }

  function epsFromMargin(sc) {
    return ((sc.net_margin / 100 / D.a.m) ** (1 / YEARS) * (1 + sc.rev_growth / 100) / (1 + sc.shares / 100) - 1) * 100;
  }

  function project(sc) {
    const a = D.a, gR = sc.rev_growth / 100, gE = sc.eps_growth / 100, s = sc.shares / 100, fX = sc.fcf_margin / 100;
    const f0 = isNum(a.fcfm0) ? a.fcfm0 : fX;
    const n = YEARS + 1, eps = [], revenue = [], ni = [], fcf = [];
    for (let t = 0; t < n; t++) {
      eps.push(a.eps * (1 + gE) ** t);
      revenue.push(a.rev * (1 + gR) ** t);
      ni.push(a.m * a.rev * (1 + gE) ** t * (1 + s) ** t);
      fcf.push(revenue[t] * (f0 + (fX - f0) * (t + 1) / n));
    }
    const m6 = ni[n - 1] / revenue[n - 1];
    const fcfps = m6 > 0 ? eps[n - 1] * fX / m6 : NaN;
    const ptPE = sc.pe * eps[n - 1], ptFCF = sc.pfcf * fcfps;
    const ret = (pt) => (pt > 0 ? ((pt / a.price) ** (1 / YEARS) - 1) * 100 + a.div : -100);
    const disc = 1 + (sc.desired - a.div) / 100;
    const fv = (pt) => (pt > 0 && disc > 0 ? pt / disc ** YEARS : NaN);
    return { eps, revenue, ni, fcf, retPE: ret(ptPE), retFCF: ret(ptFCF), ptPE, ptFCF, fvPE: fv(ptPE), fvFCF: fv(ptFCF) };
  }

  /* ── the table: assumptions, then the 5-year result ─────────────────────── */
  function histVal(key) {
    const h = D.data.hist || {};
    const v = h[key];
    if (!isNum(v)) return "–";
    return key === "pe" || key === "pfcf" ? `${v.toFixed(1)}×` : pct(v);
  }

  function input(sc, row) {
    const [key, label, unit, , signed] = row;
    const inp = el("input", { type: "number", step: "any", class: "dcf-in", inputmode: signed ? null : "decimal",
      enterkeyhint: "done", autocomplete: "off", value: fmtIn(D.in[sc][key]), "data-sc": sc, "data-k": key,
      "aria-label": `${NAME[sc]} ${label}, ${unit}` });
    inp.addEventListener("input", onInput);
    inp.addEventListener("change", () => show(sc, key));  // tidy the number once the edit is done
    (D.inputs[sc] ||= {})[key] = inp;
    return el("td", {}, inp);
  }

  const RESULTS = [  // [key, label, title, historical column]
    ["retPE", "Return / yr · P/E", "Annualised 5-year return valued on the exit P/E, dividend included. Historical: the share price's growth a year over the last 5 years (dividends not included).", "price_cagr"],
    ["retFCF", "Return / yr · P/FCF", "The same, valued on the exit P/FCF", null],
    ["ptPE", "Price in 5Y · P/E", "Exit P/E × the forward EPS in 5 years. Historical: today's price", "price"],
    ["fvPE", "Buy below · P/E", "The price today that earns the hurdle return (the ~9%/yr of an index fund, dividend included), and how far today's price is from it", null],
    ["fvFCF", "Buy below · P/FCF", "The same, valued on the exit P/FCF", null],
    ["rev", "Revenue", "What it has to sell in the exit year. Historical: the last twelve months", "revenue"],
    ["ni", "Net income", "What it has to earn in the exit year. Historical: the last twelve months", "net_income"],
    ["fcf", "Free cash flow", "Its free cash flow in the exit year. Historical: the last twelve months", "fcf"],
  ];

  function table() {
    const d = D.data, h = d.hist || {};
    const exit = d.labels[d.labels.length - 1];
    const span = isNum(h.years) ? `${h.years.toFixed(1)}Y` : "5Y";
    const ttm = d.history[d.history.length - 1] || {};
    const head = el("thead", {},
      el("tr", {}, el("th", { scope: "col", class: "dcf-corner" }, `$${D.sym}`),
        el("th", { scope: "col", title: h.from ? `${h.from} → ${h.to}` : null }, wide("Historical"),
          el("span", { class: "dcf-narrow" }, "Hist."), el("span", { class: "dcf-unit" }, span)),
        SC.map((s) => el("th", { scope: "col", class: `dcf-col-${s}` }, NAME[s],
          el("span", { class: "dcf-unit", title: "The engine's 5Y ROI for this case" }, wide("engine "), pct(d.engine.roi[s]))))));
    const body = el("tbody", {}, ROWS.map((row) => el("tr", {},
      el("th", { scope: "row", title: row[3] }, row[1], el("span", { class: "dcf-unit" }, row[2])),
      el("td", { class: "dcf-hist", title: row[0] === "eps_growth" && h.eps_years ? `${h.eps_years}Y EPS trend` : null }, histVal(row[0])),
      SC.map((s) => input(s, row)))));
    D.cells = {};
    const res = el("tbody", { class: "dcf-res" },
      el("tr", { class: "dcf-sec" }, el("th", { scope: "rowgroup", colspan: "5" }, "5-year result")),
      RESULTS.map(([key, label, title, hk]) => {
        let hv = "";
        if (hk === "price_cagr") hv = pct(h.price_cagr);
        else if (hk === "price") hv = priceR(D.a.price);
        else if (hk) hv = money(ttm[hk]);
        const name = ["rev", "ni", "fcf"].includes(key) ? `${label} ${exit}` : label;
        return el("tr", {}, el("th", { scope: "row", title }, name),
          el("td", { class: "dcf-hist" }, hv),
          SC.map((s) => { const td = el("td", {}); (D.cells[key] ||= {})[s] = td; return td; }));
      }));
    return el("div", { class: "dcf-table-wrap", tabindex: "0", "aria-label": "DCF assumptions and results, scroll sideways on a phone" },
      el("table", { class: "dcf-table" }, el("caption", { class: "sr-only" }, `${D.sym} DCF model: historical figures and editable bear, base and bull assumptions, then the 5-year result of each`),
        head, body, res));
  }

  function onInput(e) {
    const inp = e.target, sc = inp.dataset.sc, k = inp.dataset.k;
    const v = parseFloat(String(inp.value).replace(",", "."));
    const [lo, hi] = LIMIT[k];
    const ok = Number.isFinite(v) && v > lo && v < hi;
    inp.setAttribute("aria-invalid", ok ? "false" : "true");
    if (!ok) return;
    const s = D.in[sc];
    s[k] = v;
    if (k === "eps_growth") { s.net_margin = marginOf(s); show(sc, "net_margin"); }
    else if (k === "net_margin" || k === "rev_growth" || k === "shares") { s.eps_growth = epsFromMargin(s); show(sc, "eps_growth"); }
    inp.classList.toggle("edited", edited(sc, k));
    setActivePreset(null);
    update();
  }

  const edited = (sc, k) => Math.abs(D.in[sc][k] - D.pre[sc][k]) > 1e-6;
  const weightsEdited = () => {
    const dw = defaultWeights();
    return SC.some((s) => Math.abs((D.weights[s] || 0) - dw[s]) > 1e-6);
  };

  /** Writes one input's value (not the one being typed in) and its edited mark. */
  function show(sc, k) {
    const inp = D.inputs[sc] && D.inputs[sc][k];
    if (!inp || (document.activeElement === inp && inp.getAttribute("aria-invalid") === "true")) return;
    inp.value = fmtIn(D.in[sc][k]);  // an invalid entry left behind goes back to the last valid value
    inp.setAttribute("aria-invalid", "false");
    inp.classList.toggle("edited", edited(sc, k));
  }

  function setActivePreset(key) {
    D.preset = key;
    const bar = $("#dcf-presets");
    if (!bar) return;
    bar.querySelectorAll(".dcf-preset-btn").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.preset === key)));
  }

  function applyPreset(key) {
    const src = D.data && D.data.presets && D.data.presets[key];
    if (!src) return;
    D.in = copy(src);
    setActivePreset(key);
    for (const s of SC) for (const [k] of ROWS) show(s, k);
    update();
  }

  function reset() {
    D.in = copy(D.pre);
    D.weights = defaultWeights();
    setActivePreset(D.data && D.data.presets ? "blended" : null);
    for (const s of SC) for (const [k] of ROWS) show(s, k);
    update();
  }

  /* ── presets, probability-weighted summary, and JSON paste ──────────────── */
  function presetBar() {
    const presets = D.data && D.data.presets;
    const keys = presets ? PRESETS.filter(([k]) => presets[k]) : [];
    if (keys.length < 2) return null;
    const cyc = D.data.cycle;
    let meta = null;
    if (cyc && isNum(cyc.w_cyc)) {
      const isInf = cyc.regime === "inflection";
      const reg = cyc.regime === "cyclical" ? "Cyclical" : isInf ? "Inflection" : "Semi-cyclical";
      const ph = isInf
        ? (cyc.phase === "elevated" || cyc.phase === "peak" ? "Elevated" : "Mid")
        : (cyc.phase === "peak" ? "Peak" : cyc.phase === "trough" ? "Trough" : "Mid-cycle");
      const bits = [`${reg} · ${ph}`, `${Math.round(cyc.w_cyc * 100)}% ${isInf ? "normalization blend" : "cycle weight"}`];
      if (isNum(cyc.m_10y) && isNum(cyc.m_ntm)) bits.push(`${cyc.market ? `${cyc.market} market` : "10Y"} margin ${(cyc.m_10y * 100).toFixed(0)}% → NTM ${(cyc.m_ntm * 100).toFixed(0)}%`);
      if (isNum(cyc.rev_vs_trend) && Math.abs(cyc.rev_vs_trend - 1) >= 0.2) bits.push(`rev ${cyc.rev_vs_trend.toFixed(1)}× ${cyc.market ? "normal" : "trend"}`);
      meta = el("span", { class: "dcf-cycle-meta" }, bits.join(" · "));
    }
    return el("div", { class: "dcf-presets-row" },
      el("div", { class: "dcf-pick", id: "dcf-presets", role: "radiogroup", "aria-label": "Scenario preset" },
        el("span", { class: "dcf-pick-lab" }, "Preset"),
        keys.map(([k, lab]) => el("button", {
          type: "button", role: "radio", class: "dcf-chip dcf-preset-btn", "data-preset": k,
          "aria-checked": String(D.preset === k),
          title: k === "blended" ? "Engine blend of mid-cycle and PEG"
            : k === "midcycle" ? "100% mid-cycle normalized margins, trend revenue, and buybacks"
            : "Pure GARP PEG reverse DCF baseline",
          onclick: () => applyPreset(k),
        }, lab))),
      meta);
  }

  function weightedBar() {
    D.wCells = {};
    const metric = (key, lab, title) => {
      const val = el("div", { class: "dcf-w-val" }, "–");
      D.wCells[key] = val;
      return el("div", { class: "dcf-w-item", title }, el("span", { class: "dcf-w-lab" }, lab), val);
    };
    return el("div", { class: "dcf-weighted", "aria-label": "Probability-weighted 5-year result" },
      el("div", { class: "dcf-w-head" },
        el("span", { class: "dcf-w-title" }, "Weighted"),
        el("span", { class: "dcf-w-split", id: "dcf-w-split" }, `${D.weights.bear} / ${D.weights.base} / ${D.weights.bull}`)),
      el("div", { class: "dcf-w-grid" },
        metric("retPE", "Return / yr · P/E", "Annualised return of the probability-weighted 5-year P/E target price, dividend included"),
        metric("retFCF", "Return / yr · P/FCF", "Annualised return of the probability-weighted 5-year P/FCF target price, dividend included"),
        metric("ptPE", "Price in 5Y · P/E", "Probability-weighted 5-year price (Bear / Base / Bull)"),
        metric("fvPE", "Buy below · P/E", "Price today that earns the hurdle return from the weighted 5-year target")));
  }

  function currentJson() {
    const out = {};
    for (const s of SC) {
      const sc = D.in[s];
      out[s] = {
        rev_growth: +sc.rev_growth.toFixed(1),
        net_margin: +sc.net_margin.toFixed(1),
        fcf_margin: +sc.fcf_margin.toFixed(1),
        shares: +sc.shares.toFixed(1),
        pe: +sc.pe.toFixed(1),
        pfcf: +sc.pfcf.toFixed(1),
      };
    }
    out.weights = [D.weights.bear, D.weights.base, D.weights.bull];
    return JSON.stringify(out, null, 2);
  }

  function pasteNum(v) {
    if (typeof v === "number") return Number.isFinite(v) ? v : NaN;
    if (typeof v === "string") {
      const clean = v.trim().replace(/[×x%]$/i, "").replace(",", ".");
      return clean ? Number(clean) : NaN;
    }
    return NaN;
  }

  function applyPastedJson() {
    const ta = $("#dcf-paste-text"), err = $("#dcf-paste-err");
    if (!ta || !err) return;
    let text = String(ta.value || "").trim();
    text = text.replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/i, "").trim();
    const firstBrace = text.indexOf("{"), lastBrace = text.lastIndexOf("}");
    if (firstBrace >= 0 && lastBrace > firstBrace) text = text.slice(firstBrace, lastBrace + 1);
    let parsed;
    try { parsed = JSON.parse(text); }
    catch (_) { err.textContent = "Could not parse JSON — paste a {...} block with bear / base / bull."; return; }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      err.textContent = "Expected a JSON object with bear, base, and/or bull keys."; return;
    }
    const lower = {};
    for (const [k, v] of Object.entries(parsed)) lower[k.toLowerCase()] = v;
    const nextIn = copy(D.in);
    let appliedScenarios = 0;
    const keys = ["rev_growth", "eps_growth", "net_margin", "fcf_margin", "shares", "pe", "pfcf"];
    for (const s of SC) {
      const raw = lower[s];
      if (!raw || typeof raw !== "object" || Array.isArray(raw)) continue;
      const sc = nextIn[s];
      const given = new Set();
      for (const k of keys) {
        if (!(k in raw)) continue;
        const v = pasteNum(raw[k]);
        const [lo, hi] = LIMIT[k];
        if (!Number.isFinite(v) || v <= lo || v >= hi) {
          err.textContent = `Invalid ${s}.${k}: must be between ${lo} and ${hi}.`;
          return;
        }
        sc[k] = v;
        given.add(k);
      }
      if (given.size === 0) continue;
      if (given.has("net_margin")) {
        const g = epsFromMargin(sc);
        if (!Number.isFinite(g) || g <= LIMIT.eps_growth[0] || g >= LIMIT.eps_growth[1]) {
          err.textContent = `Implied ${s}.eps_growth is out of range for those margins/growth.`;
          return;
        }
        sc.eps_growth = g;
      } else if (given.has("eps_growth")) {
        const m = marginOf(sc);
        if (Number.isFinite(m) && m > LIMIT.net_margin[0] && m < LIMIT.net_margin[1]) sc.net_margin = m;
      } else if (given.has("rev_growth") || given.has("shares")) {
        sc.eps_growth = epsFromMargin(sc);
      }
      appliedScenarios++;
    }
    let nextW = copy(D.weights);
    if ("weights" in lower && lower.weights) {
      const wRaw = lower.weights;
      let wb, wm, wu;
      if (Array.isArray(wRaw) && wRaw.length === 3) [wb, wm, wu] = wRaw.map(pasteNum);
      else if (typeof wRaw === "object") [wb, wm, wu] = [pasteNum(wRaw.bear), pasteNum(wRaw.base), pasteNum(wRaw.bull)];
      if (isNum(wb) && isNum(wm) && isNum(wu) && wb >= 0 && wm >= 0 && wu >= 0 && (wb + wm + wu) > 0) {
        const scale = (wb + wm + wu) <= 1.05 ? 100 : 1;
        nextW = { bear: Math.round(wb * scale), base: Math.round(wm * scale), bull: Math.round(wu * scale) };
      } else {
        err.textContent = "Invalid weights: use [25, 50, 25] or {bear, base, bull}.";
        return;
      }
    }
    if (!appliedScenarios) {
      err.textContent = "No valid bear / base / bull fields found in JSON.";
      return;
    }
    D.in = nextIn;
    D.weights = nextW;
    setActivePreset(null);
    for (const s of SC) for (const [k] of ROWS) show(s, k);
    err.textContent = "";
    togglePaste(false);
    update();
  }

  function togglePaste(force) {
    const panel = $("#dcf-paste-panel");
    if (!panel) return;
    const openNow = typeof force === "boolean" ? force : panel.hidden;
    panel.hidden = !openNow;
    const btn = $("#dcf-paste");
    if (btn) btn.setAttribute("aria-expanded", String(openNow));
    if (openNow) {
      const err = $("#dcf-paste-err");
      if (err) err.textContent = "";
      const ta = $("#dcf-paste-text");
      if (ta) ta.focus();
    }
  }

  function pastePanel() {
    const copyBtn = el("button", { type: "button", class: "btn-ghost dcf-paste-sm", onclick: async () => {
      const ok = typeof copyText === "function" ? await copyText(currentJson())
        : (navigator.clipboard ? await navigator.clipboard.writeText(currentJson()).then(() => true, () => false) : false);
      const err = $("#dcf-paste-err");
      if (err) err.textContent = ok ? "Current DCF copied as JSON." : "Clipboard blocked by browser.";
    } }, "Copy current");
    return el("div", { class: "dcf-paste-panel", id: "dcf-paste-panel", hidden: true },
      el("div", { class: "dcf-paste-head" },
        el("span", { class: "dcf-paste-lab" }, "Paste AI DCF JSON (bear / base / bull, optional weights)"),
        copyBtn),
      el("textarea", {
        id: "dcf-paste-text", class: "dcf-paste-text", rows: "5", spellcheck: "false",
        "aria-label": "DCF scenarios JSON",
        placeholder: '{"bear":{"rev_growth":-15,"net_margin":30,"fcf_margin":18,"shares":-5,"pe":14,"pfcf":20},"base":{"rev_growth":-9,"net_margin":40,"fcf_margin":28,"shares":-10,"pe":16,"pfcf":25},"bull":{"rev_growth":-5,"net_margin":55,"fcf_margin":43,"shares":-10,"pe":13,"pfcf":18},"weights":[25,50,25]}',
      }),
      el("div", { class: "dcf-paste-foot" },
        el("span", { class: "dcf-paste-err", id: "dcf-paste-err", role: "status" }),
        el("div", { class: "dcf-paste-acts" },
          el("button", { type: "button", class: "btn-ghost dcf-paste-sm", onclick: () => togglePaste(false) }, "Cancel"),
          el("button", { type: "button", class: "btn-primary dcf-paste-sm", onclick: applyPastedJson }, "Apply"))));
  }

  function setCell(td, text, cls, sub, title) {
    td.className = cls || "";
    td.title = title || "";
    td.replaceChildren(text, sub ? el("span", { class: "dcf-subval" }, ...[].concat(sub)) : "");
  }

  function update() {
    D.res = {};
    for (const s of SC) D.res[s] = project(D.in[s]);
    const px = D.a.price;
    for (const s of SC) {
      const r = D.res[s], want = D.in[s].desired, c = D.cells;
      const retCls = (v) => (v >= want ? "green" : v < 0 ? "red" : "dcf-amber");
      setCell(c.retPE[s], pct(r.retPE), retCls(r.retPE), null, `Engine ${NAME[s]}: ${pct(D.data.engine.roi[s])}`);
      setCell(c.retFCF[s], pct(r.retFCF), retCls(r.retFCF));
      setCell(c.ptPE[s], priceR(r.ptPE), "");
      for (const [key, fv] of [["fvPE", r.fvPE], ["fvFCF", r.fvFCF]]) {
        const gap = isNum(fv) ? (fv / px - 1) * 100 : NaN;
        setCell(c[key][s], priceR(fv), isNum(gap) ? (gap >= 0 ? "green" : "red") : "", isNum(gap) ? [signedPct(gap), wide(" vs now")] : null);
      }
      setCell(c.rev[s], money(r.revenue[YEARS]), "");
      setCell(c.ni[s], money(r.ni[YEARS]), "");
      setCell(c.fcf[s], money(r.fcf[YEARS]), "");
    }
    // Probability-weighted 5-year expected outcome
    const w = D.weights, wSum = (w.bear || 0) + (w.base || 0) + (w.bull || 0);
    const splitEl = $("#dcf-w-split");
    if (splitEl) splitEl.textContent = `${w.bear} / ${w.base} / ${w.bull}`;
    if (wSum > 0 && D.wCells.retPE) {
      const want = D.in.base.desired;
      const retCls = (v) => (v >= want ? "green" : v < 0 ? "red" : "dcf-amber");
      const wPtPE = SC.reduce((acc, s) => acc + (w[s] / wSum) * Math.max(0, isNum(D.res[s].ptPE) ? D.res[s].ptPE : 0), 0);
      const wRetPE = wPtPE > 0 ? ((wPtPE / px) ** (1 / YEARS) - 1) * 100 + D.a.div : -100;
      const allFcf = SC.every((s) => isNum(D.res[s].ptFCF));
      const wPtFCF = allFcf ? SC.reduce((acc, s) => acc + (w[s] / wSum) * Math.max(0, D.res[s].ptFCF), 0) : NaN;
      const wRetFCF = isNum(wPtFCF) && wPtFCF > 0 ? ((wPtFCF / px) ** (1 / YEARS) - 1) * 100 + D.a.div : NaN;
      const disc = 1 + (want - D.a.div) / 100;
      const wFvPE = wPtPE > 0 && disc > 0 ? wPtPE / disc ** YEARS : NaN;
      const wGap = isNum(wFvPE) ? (wFvPE / px - 1) * 100 : NaN;
      setCell(D.wCells.retPE, pct(wRetPE), `dcf-w-val ${retCls(wRetPE)}`);
      setCell(D.wCells.retFCF, pct(wRetFCF), `dcf-w-val ${isNum(wRetFCF) ? retCls(wRetFCF) : ""}`);
      setCell(D.wCells.ptPE, priceR(wPtPE), "dcf-w-val");
      setCell(D.wCells.fvPE, priceR(wFvPE), `dcf-w-val ${isNum(wGap) ? (wGap >= 0 ? "green" : "red") : ""}`,
        isNum(wGap) ? [signedPct(wGap), wide(" vs now")] : null);
    }
    const any = SC.some((s) => ROWS.some(([k]) => edited(s, k))) || weightsEdited();
    const btn = $("#dcf-reset");
    if (btn) btn.disabled = !any;
    schedule();
  }

  /* ── the chart: revenue, EPS and cash flow, reported then projected ─────── */
  const PANELS = [
    { title: "Revenue", hist: (p) => p.revenue, proj: (r) => r.revenue, fmt: () => money, axis: () => short },
    { title: "EPS (diluted)", hist: (p) => p.eps, proj: (r) => r.eps, fmt: () => price, axis: () => price },
    { title: "Free cash flow · operating cash flow behind", hist: (p) => p.fcf, hist2: (p) => p.ocf, proj: (r) => r.fcf,
      fmt: () => money, axis: () => short },
  ];

  function niceStep(span, n) {
    const raw = span / Math.max(1, n);
    const p = 10 ** Math.floor(Math.log10(raw));
    return [1, 2, 2.5, 5, 10].map((m) => m * p).find((s) => s >= raw) || 10 * p;
  }

  function sizeCanvas(cv, w, h) {
    const dpr = Math.min(window.devicePixelRatio || 1, 3);
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    cv.style.width = `${w}px`;
    cv.style.height = `${h}px`;
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return ctx;
  }

  function schedule() {
    if (D.raf) return;
    D.raf = requestAnimationFrame(() => { D.raf = 0; draw(); });
  }

  function chartLabels() {
    return D.data.history.map((p) => p.label).concat(D.data.labels);
  }

  function draw() {
    const box = $("#dcf-chart"), cv = $("#dcf-canvas");
    if (!box || !cv || !box.isConnected || !D.res) return;
    const w = Math.max(280, box.clientWidth);
    const narrow = w < 520;
    const ph = Math.round(Math.max(150, Math.min(200, w * 0.28)));
    const h = ph * PANELS.length;
    const ctx = sizeCanvas(cv, w, h);
    const hist = D.data.history, H = hist.length, N = H + YEARS + 1;
    const pad = { l: narrow ? 50 : 64, r: 8, t: 24, b: 20 };
    const colW = (w - pad.l - pad.r) / N;
    const cx = (i) => pad.l + colW * (i + 0.5);
    const labels = chartLabels();
    const pickRes = D.res[D.pick];
    ctx.clearRect(0, 0, w, h);
    PANELS.forEach((P, pi) => {
      const top = pi * ph, y0 = top + pad.t, y1 = top + ph - pad.b;
      const vals = [];
      hist.forEach((p) => { vals.push(P.hist(p)); if (P.hist2) vals.push(P.hist2(p)); });
      SC.forEach((s) => vals.push(...P.proj(D.res[s])));
      const fin = vals.filter(isNum);
      let lo = Math.min(0, ...fin), hi = Math.max(0, ...fin);
      if (!(hi > lo)) hi = lo + 1;
      const step = niceStep(hi - lo, ph < 170 ? 3 : 4);
      hi = Math.ceil(hi / step) * step;
      if (lo < 0) lo -= (hi - lo) * 0.06;  // a small loss gets a sliver below zero, not a whole empty step
      const y = (v) => y0 + (1 - (v - lo) / (hi - lo)) * (y1 - y0);
      // title, grid, axis labels
      ctx.font = `700 ${narrow ? 11 : 12}px system-ui, -apple-system, "Segoe UI", sans-serif`;
      ctx.fillStyle = C.title;
      ctx.textAlign = "left";
      ctx.textBaseline = "alphabetic";
      ctx.fillText(P.title, pad.l, top + 15);
      ctx.font = `${narrow ? 9.5 : 10.5}px ui-monospace, SFMono-Regular, Menlo, monospace`;
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      ctx.lineWidth = 1;
      const axis = P.axis();
      for (let v = Math.ceil(lo / step - 1e-9) * step; v <= hi + step / 2; v += step) {
        const yy = Math.round(y(v)) + 0.5;
        ctx.strokeStyle = Math.abs(v) < step / 2 && lo < 0 ? C.zero : C.grid;
        ctx.beginPath(); ctx.moveTo(pad.l, yy); ctx.lineTo(w - pad.r, yy); ctx.stroke();
        ctx.fillStyle = C.text;
        ctx.fillText(axis(Math.abs(v) < step / 1e6 ? 0 : v), pad.l - 6, yy);
      }
      // reported | projected
      const xs = Math.round(pad.l + colW * H) + 0.5;
      ctx.save();
      ctx.setLineDash([3, 4]);
      ctx.strokeStyle = C.sep;
      ctx.beginPath(); ctx.moveTo(xs, y0 - 4); ctx.lineTo(xs, y1); ctx.stroke();
      ctx.restore();
      const bar = (i, v, width, color) => {
        if (!isNum(v)) return;
        const a = y(Math.max(v, 0)), b = y(Math.min(v, 0));
        ctx.fillStyle = color;
        ctx.fillRect(cx(i) - width / 2, a, width, Math.max(1, b - a));
      };
      const bw = Math.max(3, Math.min(34, colW * 0.62));
      hist.forEach((p, i) => {
        if (P.hist2) bar(i, P.hist2(p), Math.min(colW * 0.86, bw * 1.45), C.ocf);
        bar(i, P.hist(p), P.hist2 ? bw * 0.8 : bw, C.hist);
      });
      const pv = P.proj(pickRes);
      ctx.globalAlpha = 0.88;
      pv.forEach((v, j) => bar(H + j, v, bw, COLOR[D.pick]));
      ctx.globalAlpha = 1;
      // the bear-bull range of each projected year
      ctx.lineWidth = 1.5;
      for (let j = 0; j <= YEARS; j++) {
        const lo3 = P.proj(D.res.bear)[j], hi3 = P.proj(D.res.bull)[j], x = Math.round(cx(H + j)) + 0.5;
        if (!isNum(lo3) || !isNum(hi3) || Math.abs(y(lo3) - y(hi3)) < 2) continue;
        const cap = Math.max(3, bw * 0.28);
        ctx.strokeStyle = C.whisker;
        ctx.beginPath(); ctx.moveTo(x, y(lo3)); ctx.lineTo(x, y(hi3)); ctx.stroke();
        for (const [v, col] of [[lo3, COLOR.bear], [hi3, COLOR.bull]]) {
          ctx.strokeStyle = col;
          ctx.beginPath(); ctx.moveTo(x - cap, Math.round(y(v)) + 0.5); ctx.lineTo(x + cap, Math.round(y(v)) + 0.5); ctx.stroke();
        }
      }
      ctx.lineWidth = 1;
      // values over the bars when there is room
      if (colW >= 46) {
        ctx.font = "10px ui-monospace, SFMono-Regular, Menlo, monospace";
        ctx.textAlign = "center";
        ctx.fillStyle = C.title;
        const fmt = P.axis();
        const put = (i, v, at = v) => {  // ``at``: the top of what is drawn in the column (a whisker can be taller)
          if (!isNum(v)) return;
          ctx.textBaseline = v >= 0 ? "bottom" : "top";
          ctx.fillText(fmt(v), cx(i), v >= 0 ? y(at) - 3 : y(Math.min(v, at)) + 3);
        };
        hist.forEach((p, i) => put(i, P.hist(p), Math.max(P.hist(p), P.hist2 && isNum(P.hist2(p)) ? P.hist2(p) : -Infinity)));
        pv.forEach((v, j) => put(H + j, v, Math.max(v, ...SC.map((s) => P.proj(D.res[s])[j]).filter(isNum))));
      }
      // years along the bottom (every other one when crowded)
      ctx.font = `${narrow ? 9 : 10}px ui-monospace, SFMono-Regular, Menlo, monospace`;
      ctx.textAlign = "center";
      ctx.textBaseline = "top";
      const every = colW < 30 ? 2 : 1;
      labels.forEach((lab, i) => {
        if ((N - 1 - i) % every) return;
        const txt = colW < 40 ? lab.replace(/^FY(\d\d)(\d\d)$/, "’$2").replace(/^(\d\d)(\d\d)E$/, "’$2E") : lab;
        ctx.fillStyle = i < H ? C.text : C.title;
        ctx.fillText(txt, cx(i), y1 + 5);
      });
    });
    D.geo = { w, h, ph, pad, colW, H, N };
    cv.setAttribute("aria-label", chartSummary());
  }

  function chartSummary() {
    const r = D.res[D.pick], d = D.data, last = d.history[d.history.length - 1] || {};
    return `${D.sym} revenue, EPS and free cash flow by year: reported ${d.history.map((p) => p.label).join(", ")}, then the ${NAME[D.pick]} `
      + `projection to ${d.labels[d.labels.length - 1]}: revenue ${money(last.revenue)} to ${money(r.revenue[YEARS])}, EPS ${price(r.eps[0])} to ${price(r.eps[YEARS])}.`;
  }

  /* the tooltip: the column under the pointer, in the panel under it */
  function tip(e) {
    const g = D.geo, cv = $("#dcf-canvas"), box = $("#dcf-tip");
    if (!g || !cv || !box) return;
    const rect = cv.getBoundingClientRect();
    const x = e.clientX - rect.left, yy = e.clientY - rect.top;
    const pi = Math.floor(yy / g.ph), i = Math.floor((x - g.pad.l) / g.colW);
    if (pi < 0 || pi >= PANELS.length || i < 0 || i >= g.N) { box.hidden = true; return; }
    const P = PANELS[pi], fmt = P.fmt(), d = D.data, labels = chartLabels();
    const rows = [];
    if (i < g.H) {
      const p = d.history[i];
      rows.push(el("div", { class: "dcf-tip-h" }, `${p.label}${p.label === "TTM" ? ` to ${p.end}` : ` · ended ${p.end}`}`));
      if (P.hist2) rows.push(el("div", {}, `Operating CF  ${fmt(P.hist2(p))}`));
      rows.push(el("div", {}, `${P.hist2 ? "Free CF       " : "Reported  "}${fmt(P.hist(p))}`));
    } else {
      const j = i - g.H;
      rows.push(el("div", { class: "dcf-tip-h" }, `${labels[i]}${j === 0 ? " · next 12 months" : ""}${j === YEARS ? " · valued at the exit" : ""}`));
      for (const s of SC) rows.push(el("div", { class: `dcf-col-${s}` }, `${NAME[s].padEnd(5)} ${fmt(P.proj(D.res[s])[j])}`));
    }
    box.replaceChildren(...rows);
    box.hidden = false;
    const bw = box.offsetWidth, bh = box.offsetHeight;
    let left = x + 14, top = yy + 14;
    if (left + bw > g.w - 4) left = Math.max(4, x - bw - 14);
    if (top + bh > g.h - 4) top = Math.max(4, yy - bh - 14);
    box.style.left = `${left}px`;
    box.style.top = `${top}px`;
  }

  function pickChips() {
    return el("div", { class: "dcf-pick", role: "radiogroup", "aria-label": "Projected bars" },
      el("span", { class: "dcf-pick-lab" }, "Bars"),
      SC.map((s) => el("button", { type: "button", role: "radio", class: `dcf-chip dcf-chip-${s}`, "aria-checked": String(s === D.pick),
        onclick: (e) => {
          D.pick = s;
          e.currentTarget.parentNode.querySelectorAll(".dcf-chip").forEach((b) => b.setAttribute("aria-checked", String(b === e.currentTarget)));
          schedule();
        } }, NAME[s])));
  }

  function legend() {
    const sw = (cls) => el("span", { class: `dcf-sw ${cls}` });
    return el("div", { class: "dcf-legend", "aria-hidden": "true" },
      el("span", {}, sw("dcf-sw-hist"), "Reported"), el("span", {}, sw("dcf-sw-ocf"), "Operating CF"),
      el("span", {}, sw("dcf-sw-proj"), "Projected"), el("span", {}, sw("dcf-sw-range"), "Bear – bull range"));
  }

  function note() {
    const d = D.data, a = D.a, e = d.engine, c = d.cycle;
    const exit = d.labels[d.labels.length - 1], first = d.labels[0];
    const rev = a.rev_source === "consensus" ? "the NTM consensus revenue" : "the trailing revenue (no consensus revenue)";
    if (c && isNum(c.w_cyc) && c.w_cyc >= 0.25) {
      const isInf = c.regime === "inflection";
      const reg = c.regime === "cyclical" ? "cyclical" : isInf ? "margin-inflection" : "semi-cyclical";
      const wPct = Math.round(c.w_cyc * 100);
      const revNote = isNum(c.rev_vs_trend) ? ` and NTM revenue is ${c.rev_vs_trend.toFixed(2)}× its ${c.market ? "normal level" : "10Y trend"}` : "";
      const lead = isInf
        ? `Prefilled with a margin-inflection blend (${wPct}% normalized / ${100 - wPct}% PEG): ${reg} (${c.phase || "elevated"}), `
        : `Prefilled with the engine's cycle-adjusted blend (${wPct}% mid-cycle / ${100 - wPct}% PEG): ${reg} (${c.phase || "mid-cycle"}), `;
      return el("p", { class: "dcf-note" },
        lead
        + `${c.market ? `${c.market} market` : "10Y"} median net margin ${pct(c.m_10y * 100, 0)} vs NTM ${pct(c.m_ntm * 100, 0)}${revNote}. `
        + (c.market ? `Too few years of its own: the other ${c.market} companies' cycle stands in. ` : "")
        + `Bear reverts toward the ${c.market ? "normal level" : "10Y trend"} and median margin, `
        + `Base normalizes partway with FCF-funded buybacks, and Bull holds elevated margins at a compressed exit P/E. Switch presets above to compare `
        + `Mid-Cycle vs pure PEG, or edit any cell. Exit is year 5 (${exit}), from ${rev} (${first}); returns include the ${pct(a.div)} dividend yield. `
        + `Totals in ${d.fin_currency}, per share in ${d.currency}. Not financial advice.`);
    }
    return el("p", { class: "dcf-note" },
      `Base is the reverse DCF: EPS compounds at the engine's ${pct(d.scenarios.base.eps_growth)}/yr (its ${pct(e.growth)} 5Y estimate fading to the terminal growth, as one rate) `
      + `from the NTM consensus ${price(a.eps)} (${first}) and exits at its terminal forward P/E. The engine's bear and bull cases change only the exit PEG, `
      + `so their EPS growth and P/E here are the pair that gives the same return at the base case's PEG. Revenue grows from ${rev} with the NTM net margin `
      + `(${pct(a.m * 100)}) held. The exit is the end of year 5, valued on ${exit} (forward) EPS and FCF; returns include the ${pct(a.div)} dividend yield. `
      + `Totals in ${d.fin_currency}, per share in ${d.currency}. Not financial advice.`);
  }

  function render() {
    D.inputs = {};
    const body = $("#dcf-body");
    const kids = [
      pastePanel(),
      presetBar(),
      table(),
      weightedBar(),
      el("div", { class: "dcf-tools" }, pickChips(), legend()),
      el("div", { class: "dcf-chart", id: "dcf-chart" },
        el("canvas", { id: "dcf-canvas", role: "img", "aria-label": "Revenue, EPS and free cash flow by year" }),
        el("div", { class: "dcf-tip", id: "dcf-tip", hidden: true, "aria-hidden": "true" })),
      note(),
    ].filter(Boolean);
    body.replaceChildren(...kids);
    const cv = $("#dcf-canvas");
    cv.addEventListener("pointermove", tip);
    cv.addEventListener("pointerdown", tip);
    cv.addEventListener("pointerleave", () => { const t = $("#dcf-tip"); if (t) t.hidden = true; });
    update();
    if (D.ro) D.ro.disconnect();
    if (window.ResizeObserver) {
      D.ro = new ResizeObserver(() => schedule());
      D.ro.observe($("#dcf-chart"));
    } else window.addEventListener("resize", schedule);
  }

  function open(sym, dcf) {
    const dlg = $("#dcf");
    if (!dlg || !dcf || !dcf.anchors || !dcf.scenarios) return;
    D.data = dcf;
    D.sym = sym;
    D.a = dcf.anchors;
    D.pre = copy(dcf.scenarios);
    D.in = copy(dcf.scenarios);
    D.weights = defaultWeights();
    D.preset = dcf.presets ? "blended" : null;
    D.pick = "base";
    $("#dcf-title").textContent = `$${sym} DCF model`;
    const subMode = dcf.cycle && dcf.cycle.w_cyc >= 0.25 ? "cycle-adjusted" : "5Y";
    $("#dcf-sub").textContent = `Prefilled with the engine's ${subMode} bear / base / bull cases at ${price(D.a.price)} · edit any white cell`;
    const pasteBtn = $("#dcf-paste");
    if (pasteBtn) pasteBtn.setAttribute("aria-expanded", "false");
    if (!dlg.open && typeof dlg.showModal === "function") dlg.showModal();
    render();
    $("#dcf-body").scrollTop = 0;
  }

  function init() {
    const dlg = $("#dcf");
    if (!dlg) return;
    $("#dcf-close").addEventListener("click", () => dlg.close());
    $("#dcf-reset").addEventListener("click", reset);
    const pasteBtn = $("#dcf-paste");
    if (pasteBtn) pasteBtn.addEventListener("click", () => togglePaste());
    dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
    dlg.addEventListener("close", () => { if (D.ro) { D.ro.disconnect(); D.ro = null; } });
  }

  window.LynchDCF = { open, _project: project };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
