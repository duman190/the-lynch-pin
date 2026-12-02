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
    ["desired", "Desired return", "%/yr", "The return you want: Buy below is the price that earns it.", true],
  ];
  const LIMIT = { rev_growth: [-90, 500], eps_growth: [-90, 500], net_margin: [0, 100], fcf_margin: [-100, 100],
    shares: [-50, 50], pe: [0, 1000], pfcf: [0, 1000], desired: [-50, 100] };
  const D = { data: null, sym: "", a: null, pre: null, in: null, res: null, pick: "base", inputs: {}, cells: {},
    ro: null, geo: null, raf: 0 };
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const copy = (o) => JSON.parse(JSON.stringify(o));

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
    ["fvPE", "Buy below · P/E", "The price today that earns the desired return (dividend included), and how far today's price is from it", null],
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
    update();
  }

  const edited = (sc, k) => Math.abs(D.in[sc][k] - D.pre[sc][k]) > 1e-6;

  /** Writes one input's value (not the one being typed in) and its edited mark. */
  function show(sc, k) {
    const inp = D.inputs[sc] && D.inputs[sc][k];
    if (!inp || (document.activeElement === inp && inp.getAttribute("aria-invalid") === "true")) return;
    inp.value = fmtIn(D.in[sc][k]);  // an invalid entry left behind goes back to the last valid value
    inp.setAttribute("aria-invalid", "false");
    inp.classList.toggle("edited", edited(sc, k));
  }

  function reset() {
    D.in = copy(D.pre);
    for (const s of SC) for (const [k] of ROWS) show(s, k);
    update();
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
    const any = SC.some((s) => ROWS.some(([k]) => edited(s, k)));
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
    const d = D.data, a = D.a, e = d.engine;
    const exit = d.labels[d.labels.length - 1], first = d.labels[0];
    const rev = a.rev_source === "consensus" ? "the NTM consensus revenue" : "the trailing revenue (no consensus revenue)";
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
    body.replaceChildren(
      table(),
      el("div", { class: "dcf-tools" }, pickChips(), legend()),
      el("div", { class: "dcf-chart", id: "dcf-chart" },
        el("canvas", { id: "dcf-canvas", role: "img", "aria-label": "Revenue, EPS and free cash flow by year" }),
        el("div", { class: "dcf-tip", id: "dcf-tip", hidden: true, "aria-hidden": "true" })),
      note());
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
    D.pick = "base";
    $("#dcf-title").textContent = `$${sym} DCF model`;
    $("#dcf-sub").textContent = `Prefilled with the engine's 5Y bear / base / bull cases at ${price(D.a.price)} · edit any white cell`;
    if (!dlg.open && typeof dlg.showModal === "function") dlg.showModal();
    render();
    $("#dcf-body").scrollTop = 0;
  }

  function init() {
    const dlg = $("#dcf");
    if (!dlg) return;
    $("#dcf-close").addEventListener("click", () => dlg.close());
    $("#dcf-reset").addEventListener("click", reset);
    dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
    dlg.addEventListener("close", () => { if (D.ro) { D.ro.disconnect(); D.ro = null; } });
  }

  window.LynchDCF = { open, _project: project };
  document.addEventListener("DOMContentLoaded", init);
})();
