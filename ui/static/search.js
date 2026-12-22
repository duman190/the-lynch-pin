/* The Lynch Pin · Quant Portal — ticker search, progressive result rendering, AI overview
   (or, with the AI off, the rule-based Quick Overview).
   Depends on app.js helpers ($, el, getJSON, openLightbox, downloadLink). DOM is built with textContent only. */
"use strict";

(() => {
  const TICKER_RE = /^[A-Z][A-Z0-9.\-]{0,9}$/;
  const STAGE_LABELS = { stats: "Valuation", grades: "Grades", technicals: "Technicals", edge: "6M edge", plot: "Chart", ai: "AI overview" };
  const RECENT_KEY = "lynchpin.recent";
  const SVG_NS = "http://www.w3.org/2000/svg";

  const S = {
    app: null, sym: null, token: 0, timer: null, started: 0, rendered: new Set(),
    lastSnap: null, aiTimer: null, es: null, shareTimer: null,
  };

  /** replaceChildren that skips null/false (the DOM API would render them as "null"). */
  function put(node, ...kids) {
    node.replaceChildren(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
  }

  /* ── formatting ─────────────────────────────────────────────────────────── */
  const isNum = (v) => typeof v === "number" && Number.isFinite(v);
  const fx = (v, d = 1, suf = "") => (isNum(v) ? v.toFixed(d) + suf : "N/A");
  const signed = (v, d = 0, suf = "%") => (isNum(v) ? (v > 0 ? "+" : "") + v.toFixed(d) + suf : "N/A");
  function money(v, cur) {
    if (!isNum(v)) return "—";
    try { return new Intl.NumberFormat(undefined, { style: "currency", currency: cur || "USD", maximumFractionDigits: 2 }).format(v); }
    catch (_) { return `$${v.toFixed(2)}`; }
  }
  function bigMoney(v) {
    if (!isNum(v)) return null;
    for (const [n, s] of [[1e12, "T"], [1e9, "B"], [1e6, "M"]]) if (Math.abs(v) >= n) return `$${(v / n).toFixed(2)}${s}`;
    return `$${v.toFixed(0)}`;
  }

  /* ── recent lookups (localStorage, validated) ───────────────────────────── */
  function getRecent() {
    try {
      const arr = JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
      return Array.isArray(arr) ? arr.filter((t) => typeof t === "string" && TICKER_RE.test(t)).slice(0, 8) : [];
    } catch (_) { return []; }
  }
  function pushRecent(sym) {
    const list = [sym, ...getRecent().filter((t) => t !== sym)].slice(0, 8);
    try { localStorage.setItem(RECENT_KEY, JSON.stringify(list)); } catch (_) { /* private mode */ }
    renderRecent();
  }
  function renderRecent() {
    const box = $("#recent");
    const list = getRecent();
    put(box, ...list.map((t) => el("button", { type: "button", "aria-label": `Analyze ${t}`, onclick: () => go(t) }, `$${t}`)));
  }

  /* ── skeleton ───────────────────────────────────────────────────────────── */
  function stepper(stages) {
    const ol = el("ol", { class: "stepper", id: "stepper" });
    for (const s of stages) ol.append(el("li", { "data-stage": s, class: "pending" }, el("span", { class: "step-dot", "aria-hidden": "true" }), el("span", { text: STAGE_LABELS[s] })));
    return ol;
  }

  /* the 6M edge backtest runs only on servers started with --edge */
  const edgeOn = () => !(S.app.health && S.app.health.features && S.app.health.features.edge === false);

  function skeleton(sym) {
    const res = $("#result");
    const stages = ["stats", "grades", "technicals", "plot"];
    if (edgeOn()) stages.splice(3, 0, "edge");
    const ai = !!(S.app.health && S.app.health.features.ai);
    if (ai) stages.push("ai");
    put(res, 
      el("div", { class: "panel result-head", id: "card-head" },
        el("div", { class: "rh-main" },
          el("h1", { class: "rh-ticker" }, el("span", { class: "sky" }, "$"), sym),
          el("div", { class: "rh-name muted", id: "rh-name", text: "Fetching quote…" })),
        el("div", { class: "rh-side" },
          el("div", { class: "rh-share" },
            el("span", { class: "rh-share-note", id: "rh-share-note", role: "status", hidden: true }),
            el("button", { type: "button", class: "btn-icon", id: "rh-share", title: "Copy a link to this ticker", "aria-label": `Copy a link to ${sym}`, "data-ticker": sym, onclick: shareLink }, shareIcon())),
          el("div", { class: "rh-price", id: "rh-price" }),
          el("div", { class: "rh-badges", id: "rh-badges" }))),
      el("div", { class: "progress-row" },
        stepper(stages),
        el("p", { class: "status-line", id: "status-line", role: "status", "aria-live": "polite" }, "Queued…")),
      el("div", { class: "result-grid", id: "result-grid" },
        // laptop: two columns that each fill up on their own, so a short card leaves no gap under it (app.css .result-col)
        el("div", { class: "result-col" },
          el("div", { class: "panel card card-valuation", id: "card-valuation" }, placeholder("Valuation")),
          el("div", { class: "panel card card-income", id: "card-income" }, placeholder("Income statement")),
          el("div", { class: "panel card card-credit", id: "card-credit" }, placeholder("Balance sheet"))),
        el("div", { class: "result-col" },
          el("div", { class: "panel card card-ai", id: "card-ai", hidden: !ai }, placeholder("AI overview")),
          el("div", { class: "panel card card-ai card-quick", id: "card-quick", hidden: ai }, placeholder("⚡ Quick overview")),
          el("div", { class: "panel card card-tech", id: "card-tech" }, placeholder(edgeOn() ? "Technicals · 6M edge" : "Technicals")))));
    res.hidden = false;
    res.setAttribute("aria-busy", "true");
  }

  function placeholder(title) {
    return [el("h2", { text: title }), el("div", { class: "shimmer", "aria-hidden": "true" }, el("span"), el("span"), el("span"))];
  }

  /* ── cards ──────────────────────────────────────────────────────────────── */
  function renderHead(d, snap) {
    const name = [d.name, d.sector, d.industry].filter(Boolean).join(" · ");
    $("#rh-name").textContent = name || d.ticker;
    const share = $("#rh-share");
    if (share && d.ticker) share.dataset.ticker = d.ticker;
    const mc = bigMoney(d.market_cap);
    put($("#rh-price"), el("span", { class: "px", text: money(d.price, d.currency) }), mc ? el("span", { class: "muted small", text: ` mkt cap ${mc}` }) : null);
    const badges = [];
    const st = d.stats;
    if (st && st.history === "unavailable") {
      badges.push(el("span", { class: "badge badge-amber", title: `The 5-year PEG history could not be fetched; ${canRefresh() ? "refresh" : "search again"} to retry` }, "PEG history unavailable"));
    } else if (st && isNum(st.Dev_SD)) {
      badges.push(el("span", { class: `badge ${st.Dev_SD < 0 ? "badge-green" : "badge-red"}`, title: "Today's PEG vs its 5Y history, in standard deviations" }, `${st.Dev_SD > 0 ? "+" : ""}${st.Dev_SD.toFixed(2)} SD`));
    }
    if (d.flagged) badges.push(el("span", { class: "badge badge-amber", title: "Risk flag (*): growth > 99%, PEG ≥ 2.5, no SD, no trailing PE or base ROI < 9%" }, "⚠ risk flag"));
    if (d.status === "nodata") badges.push(el("span", { class: "badge badge-dim", text: "no GARP data" }));
    if (snap.cached) badges.push(el("span", { class: "badge badge-dim", title: "Served from today's cache" }, "⚡ cached"));
    if (canRefresh()) badges.push(el("button", { type: "button", class: "btn-ghost", title: "Re-run the analysis", "aria-label": `Refresh ${d.ticker}`, onclick: () => go(d.ticker, true) }, "↻ Refresh"));
    else if (refreshFeature() && snap.refresh && snap.refresh.reason) {
      const why = snap.refresh.reason[0].toUpperCase() + snap.refresh.reason.slice(1);
      badges.push(el("button", { type: "button", class: "btn-ghost", disabled: true, title: why, "aria-label": `Refresh ${d.ticker}: ${why}` }, "↻ Refresh"));
    }
    put($("#rh-badges"), ...badges);
  }

  /** Share: the icon in the header card copies the public link https://lynchpin.fyi?t=TICKER
      and prints "Link copied!" next to it, for a couple of seconds. */
  async function shareLink() {
    const btn = $("#rh-share");
    const note = $("#rh-share-note");
    const ticker = (btn && btn.dataset.ticker) || S.sym || "";
    if (!ticker) return;
    const ok = await copyText(`https://lynchpin.fyi?t=${encodeURIComponent(ticker)}`);
    note.textContent = ok ? "Link copied!" : "Copy is blocked by this browser";
    note.hidden = false;
    clearTimeout(S.shareTimer);
    S.shareTimer = setTimeout(() => { note.hidden = true; }, 2600);
  }

  /** The share icon (an up arrow out of a tray, like the one in X's action bar). */
  function shareIcon() {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", "18");
    svg.setAttribute("height", "18");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "2");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    for (const d of ["M12 3v12", "M7 8l5-5 5 5", "M4 13v6a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-6"]) {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.append(p);
    }
    return svg;
  }

  /** ↻ Refresh is off with the AI overview off: a cached ticker stays cached until midnight. */
  function refreshFeature() {
    const f = S.app.health && S.app.health.features;
    return !f || f.refresh !== false;
  }

  /** In --public a visitor may refresh a ticker once a day, while the server's data budget lasts: the final
      snapshot says so under `refresh`. */
  function canRefresh() {
    const r = S.lastSnap && S.lastSnap.refresh;
    return refreshFeature() && !(r && r.allowed === false);
  }

  function bellSVG(dev) {
    const W = 320, H = 120, base = 100, top = 14;
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.setAttribute("class", "bell");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `PEG sits ${fx(dev, 2)} standard deviations from its historical mean`);
    const xOf = (z) => W / 2 + (z / 3.6) * (W / 2 - 8);
    const yOf = (z) => base - Math.exp(-z * z / 2) * (base - top);
    let d = `M ${xOf(-3.6)} ${base}`;
    for (let z = -3.6; z <= 3.6001; z += 0.08) d += ` L ${xOf(z).toFixed(1)} ${yOf(z).toFixed(1)}`;
    const mk = (tag, attrs) => { const n = document.createElementNS(SVG_NS, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); svg.append(n); return n; };
    mk("path", { d: d + ` L ${xOf(3.6)} ${base} Z`, class: "bell-fill" });
    for (let i = -3; i <= 3; i++) mk("line", { x1: xOf(i), x2: xOf(i), y1: base, y2: yOf(i), class: "bell-sd" });
    mk("path", { d, class: "bell-glow" });
    mk("path", { d, class: "bell-line" });
    mk("line", { x1: 4, x2: W - 4, y1: base, y2: base, class: "bell-axis" });
    if (isNum(dev)) {
      const z = Math.max(-3.4, Math.min(3.4, dev));
      mk("line", { x1: xOf(z), x2: xOf(z), y1: base, y2: yOf(z), class: "bell-marker" });
      mk("circle", { cx: xOf(z), cy: yOf(z), r: 6, class: "bell-dot" });
    }
    for (const [i, lab] of [[-2, "-2σ"], [0, "mean"], [2, "+2σ"]]) {
      const t = mk("text", { x: xOf(i), y: H - 4, class: "bell-lab", "text-anchor": "middle" });
      t.textContent = lab;
    }
    return svg;
  }

  function roiBars(st) {
    const rows = [["Bull", st.Bull, "bull"], ["Base", st.Base, "base"], ["Bear", st.Bear, "bear"]];
    const max = Math.max(30, ...rows.map((r) => Math.abs(r[1] || 0)));
    return el("div", { class: "roi", role: "list", "aria-label": "Projected 5-year annualised ROI" },
      rows.map(([lab, v, cls]) => el("div", { class: "roi-row", role: "listitem" },
        el("span", { class: "roi-lab", text: lab }),
        el("span", { class: "roi-track" }, el("span", { class: `roi-bar ${cls}${isNum(v) && v < 0 ? " neg" : ""}`, style: null, "data-w": isNum(v) ? Math.min(100, Math.abs(v) / max * 100).toFixed(1) : "0" })),
        el("span", { class: "roi-val", text: signed(v, 1) }))));
  }

  function statTable(pairs) {  // values may be strings or nodes; a 4th element is the label's hover hint
    return el("dl", { class: "mono-table" }, pairs.map(([k, v, cls, hint]) => [el("dt", { text: k, title: hint }), el("dd", { class: cls || null }, v)]));
  }

  /** "Enriched" / "Not enriched" tag in front of the 5Y growth value; "Short-term" when no 5-year estimate was usable. */
  function growthTag(enriched, standin) {
    if (typeof enriched !== "boolean") return null;
    if (standin) return el("span", { class: "growth-tag tag-off", title: "No usable 5-year estimate: next 1-2 years' growth, capped" }, "Short-term");
    return el("span", { class: `growth-tag ${enriched ? "tag-on" : "tag-off"}` }, enriched ? "Enriched" : "Not enriched");
  }

  const REGIME_TITLES = {
    compounder: "Compounder", cyclical: "Cyclical", inflection: "Inflection",
    semi_cyclical: "Semi-cyclical", financial: "Financial", real_estate: "Real Estate",
    short_history: "Short history",
  };
  function regimeTitle(cyc) {
    return (cyc && REGIME_TITLES[cyc.regime]) || "Compounder";
  }

  /** Cycle regime & phase badge beside the 5Y ROI header when cyclical/inflection normalization is active. */
  function cycleBadge(cyc) {
    if (!cyc || !isNum(cyc.w_cyc) || cyc.w_cyc < 0.25) return null;
    const isInf = cyc.regime === "inflection";
    const regime = cyc.regime === "cyclical" ? "Cyclical" : isInf ? "Inflection" : "Semi-cyclical";
    const phase = isInf
      ? (cyc.phase === "elevated" || cyc.phase === "peak" ? "Elevated" : "")
      : (cyc.phase === "peak" ? "Peak" : cyc.phase === "trough" ? "Trough" : cyc.phase === "mid" ? "Mid-cycle" : "");
    const parts = [];
    if (isNum(cyc.m_10y) && isNum(cyc.m_ntm)) parts.push(`${cyc.market ? `${cyc.market} market` : "10Y"} median margin ${(cyc.m_10y * 100).toFixed(0)}% → NTM ${(cyc.m_ntm * 100).toFixed(0)}%`);
    if (isNum(cyc.rev_vs_trend)) parts.push(`NTM rev ${cyc.rev_vs_trend.toFixed(2)}× ${cyc.market ? "its normal level" : "10Y trend"}`);
    parts.push(`${isInf ? "normalization blend" : "cycle weight"} ${Math.round(cyc.w_cyc * 100)}%`);
    const cls = !isInf && cyc.phase === "peak" ? "cycle-badge cycle-peak"
      : !isInf && cyc.phase === "trough" ? "cycle-badge cycle-trough" : "cycle-badge";
    const lead = isInf ? "Margin-inflection blended ROI" : "Mid-cycle normalized ROI";
    return el("span", { class: cls, title: `${lead} (${parts.join(" · ")})` },
      phase ? `${regime} · ${phase}` : regime);
  }

  const GROWTH_HINT = "Forward: analysts' 5-year EPS growth estimate, the growth in the PEG";
  const TREND_HINT = "Trailing: slope of the last 5 annual EPS values (the newest is the last 12 months) over time, "
    + "÷ their mean |EPS|, per year. Fewer years when the company has less EPS history";

  function renderValuation(d) {
    const card = $("#card-valuation");
    const st = d.stats;
    if (!st) {
      put(card, el("h2", { text: "Valuation" }),
        el("p", { class: "muted", text: d.reason ? `No GARP valuation: ${d.reason.replace(/^no GARP data \(|\)$/g, "")}.` : "No GARP valuation available." }),
        el("p", { class: "muted small", text: d.edge_disabled || !edgeOn() ? "Grades and technicals below still apply." : "Grades, technicals and the 6M edge below still apply." }));
      return;
    }
    put(card, 
      el("h2", { text: `Valuation (${regimeTitle(st.cycle)})` }),
      el("div", { class: "peg-hero" },
        el("div", {},
          el("div", { class: "peg-num", text: fx(st.PEG, 2) }),
          el("div", { class: "peg-sub muted", text: `hist. mean ${fx(st.Mean, 2)} · σ ${fx(st.SD, 2)}` })),
        st.history === "unavailable"
          ? el("p", { class: "hint-box", text: `PEG history unavailable (Yahoo/SEC data outage) — Mean/SD are placeholders. ${canRefresh() ? "Use ↻ Refresh" : "Search the ticker again"} to retry.` })
          : bellSVG(st.Dev_SD)),
      statTable([
        ["PE", fx(st.PE)], ["Fwd PE", fx(st.FwdPE)], ["2Y Fwd PE", fx(st["2YFwd"])],
        ["5Y Growth (fwd)", [growthTag(d.growth_enriched, d.growth_standin), " ", st.display["5YGrowth"]], null, GROWTH_HINT],
        ...(st.trend_years ? [[`${st.trend_years}Y Trend (trl)`, st.display.Trend, null, TREND_HINT]] : []),
        ["Dev (SD)", fx(st.Dev_SD, 2), st.Dev_SD < 0 ? "green" : "red"],
      ]),
      el("div", { class: "roi-head" },
        el("h3", { class: "sub-h", text: "5Y ROI projection" + (st.div_yield >= 0.05 ? ` · incl. ${fx(st.div_yield, 1)}% dividend` : "") }),
        cycleBadge(st.cycle)),
      roiBars(st),
      el("div", { class: "chart-slot", id: "chart-slot" }, chartButton()),
      (window.LynchDCF || window.LynchLazy) ? el("div", { class: "dcf-slot", id: "dcf-slot" }, dcfButton()) : null,
      (window.LynchTrack || window.LynchLazy) ? el("button", { type: "button", class: "btn-ghost btn-track",
        onpointerenter: () => window.LynchLazy && window.LynchLazy.prefetch("track"),
        onclick: () => (window.LynchLazy ? window.LynchLazy.ensure("track") : Promise.resolve(window.LynchTrack))
          .then((m) => m && m.open(d.ticker || S.sym, d.model_version)).catch(() => {}) }, "View track record") : null);
    fillChart();
    fillDcf();
    // widths via CSSOM (CSP forbids inline style attributes)
    requestAnimationFrame(() => card.querySelectorAll(".roi-bar").forEach((b) => { b.style.width = `${b.dataset.w}%`; }));
  }

  /* The chart is not drawn on the page: a "View chart" button under Valuation opens it in the lightbox,
     which carries the download icon. The button is there (disabled) as soon as the card is, and turns
     clickable when the chart stage delivers; the chart and the card can settle in either order. */
  function chartButton() {
    return el("button", { type: "button", class: "btn-primary btn-chart", disabled: true, title: "The chart is still rendering" }, "View chart");
  }

  function renderPlot(d) {
    S.chart = d.plot_preview_url ? { ticker: d.ticker, url: d.plot_url, preview: d.plot_preview_url } : null;
    S.plotSettled = true;
    if (S.chart) new Image().src = S.chart.preview;  // in the browser's cache by the time View chart is clicked
    fillChart();
  }

  function fillChart() {
    const slot = $("#chart-slot");
    if (!slot) return;
    if (!S.chart) {  // still rendering: keep the disabled button; failed or no chart: nothing to offer
      if (S.plotSettled) slot.replaceChildren();
      return;
    }
    const { ticker, url, preview } = S.chart;
    const alt = `${ticker} valuation chart: bell curve of the 5-year PEG history with today's position, stats, income grade and credit rating`;
    slot.replaceChildren(el("button", { type: "button", class: "btn-primary btn-chart", onclick: () => openLightbox(preview, alt, `${ticker}_valuation.png`, url) }, "View chart"));
  }

  /* "DCF model" (dcf.js): the engine's bear / base / bull cases as editable assumptions. Its data (ui/dcf.py) comes
     with the grades stage, after the Valuation card: the button waits disabled, like View chart. */
  function dcfButton() {
    return el("button", { type: "button", class: "btn-ghost btn-track btn-dcf", disabled: true, title: "The DCF model is still loading" }, "DCF model");
  }

  function renderDcf(d) {
    S.dcf = d.dcf || null;
    S.dcfSettled = true;
    fillDcf();
  }

  function fillDcf() {
    const slot = $("#dcf-slot");
    if (!slot) return;
    if (!S.dcf) {  // still loading: keep the disabled button; no model for this ticker: nothing to offer
      if (S.dcfSettled) slot.replaceChildren();
      return;
    }
    const sym = S.sym, dcf = S.dcf;
    slot.replaceChildren(el("button", { type: "button", class: "btn-ghost btn-track btn-dcf",
      title: "Edit the 5-year assumptions behind the bear / base / bull ROI",
      onpointerenter: () => window.LynchLazy && window.LynchLazy.prefetch("dcf"),
      onclick: () => (window.LynchLazy ? window.LynchLazy.ensure("dcf") : Promise.resolve(window.LynchDCF))
        .then((m) => m && m.open(sym, dcf)).catch(() => {}) }, "DCF model"));
  }

  function renderIncome(d) {
    const card = $("#card-income");
    const inc = d.income;
    if (!inc) { put(card, el("h2", { text: "Income statement" }), el("p", { class: "muted", text: "Income statement data unavailable." })); return; }
    const mark = { good: ["✓", "green", "healthy vs revenue"], neutral: ["~", "sky", "in line"], bad: ["✗", "red", "bloating vs revenue"], na: [" ", "muted", "n/a"] };
    put(card, 
      el("div", { class: "card-title-row" }, el("h2", { text: "Income grade" }), el("span", { class: "grade", text: inc.grade || "N/A" })),
      el("table", { class: "mono-grid" },
        el("caption", { class: "sr-only", text: "Year-over-year growth per income statement line" }),
        el("tbody", {}, inc.items.filter((i) => isNum(i.growth)).map((i) => {
          const [m, cls, desc] = mark[i.signal] || mark.na;
          return el("tr", {}, el("td", { class: cls, "aria-label": desc, text: m }), el("th", { scope: "row", text: i.label }), el("td", { class: "num", text: signed(i.growth * 100) }));
        }))));
  }

  function renderCredit(d) {
    const card = $("#card-credit");
    const c = d.credit;
    if (!c) { put(card, el("h2", { text: "Balance sheet" }), el("p", { class: "muted", text: "Balance sheet data unavailable." })); return; }
    const hints = { "IntCov": "Operating income / interest", "ND/EBITDA": "Net debt / EBITDA", "Cash/Debt": "Cash / total debt", "Svc/FCF%": "Interest / free cash flow" };
    put(card, 
      el("div", { class: "card-title-row" }, el("h2", { text: "Credit rating" }), el("span", { class: "grade", text: c.rating || "NR" })),
      el("dl", { class: "mono-table" }, c.metrics.map((m) => [el("dt", { title: hints[m.label] || "", text: m.label }),
        el("dd", { text: isNum(m.value) ? (Math.abs(m.value) < 100 ? m.value.toFixed(1) : m.value.toFixed(0)) : "N/A" })])),
      el("p", { class: "muted small", text: "Synthetic rating (Damodaran interest-coverage method, notched for leverage & liquidity)." }));
  }

  /* the trading view (tradingview.js): candles at 18 intervals with this card's price levels drawn on them */
  function tvButton(d) {
    const f = S.app.health && S.app.health.features;
    if (!f || !f.tv || !(window.LynchTV || window.LynchLazy)) return null;
    const icon = document.createElementNS(SVG_NS, "svg");
    icon.setAttribute("viewBox", "0 0 24 24"); icon.setAttribute("width", "26"); icon.setAttribute("height", "26"); icon.setAttribute("aria-hidden", "true");
    const p = document.createElementNS(SVG_NS, "path");
    p.setAttribute("d", "M6 3v3M6 15v6M4 6h4v9H4zM12 2v4M12 13v4M10 6h4v7h-4zM18 5v5M18 17v4M16 10h4v7h-4z");
    icon.append(p);
    const opts = { levels: d.levels || null, info: { name: d.name, stats: d.stats, technicals: d.technicals } };
    return el("button", { type: "button", class: "btn-tv", "aria-label": `Open the trading view of ${d.ticker}`,
      onpointerenter: () => window.LynchLazy && window.LynchLazy.prefetch("tv"),
      onclick: () => (window.LynchLazy ? window.LynchLazy.ensure("tv") : Promise.resolve(window.LynchTV))
        .then((m) => m && m.open(d.ticker, opts)).catch(() => {}) },
      icon, el("span", {}, "Trading view", el("small", { text: "Candles 1m–12M · S/R levels · SMA 50/100/200 · EMA 8/21 · RSI · MACD" })),
      el("span", { class: "chev", "aria-hidden": "true" }, "›"));
  }

  function renderTech(d) {
    const card = $("#card-tech");
    const t = d.technicals, e = d.edge;
    const parts = [el("div", { class: "card-title-row" }, el("h2", { text: "Technicals" }),
      t ? el("span", { class: `grade sig-${String(t.signal).toLowerCase()}`, text: t.signal }) : null), tvButton(d)];
    if (t) {
      const z = t.accumulation_zone;
      parts.push(statTable([["RSI (14)", fx(t.rsi, 0)], ["vs SMA200", signed(t.price_vs_sma200, 1)], ["ATR compr.", fx(t.atr_compression, 2)],
        ["Accum. zone", z && isNum(z[0]) ? `$${Math.round(z[0])}–$${Math.round(z[1])}` : "N/A"]]));
    } else parts.push(el("p", { class: "muted", text: "Price history unavailable." }));
    const lv = d.levels;
    if (lv) {
      const px = (v) => (isNum(v) ? `$${v.toFixed(2)}` : "N/A");
      const lvl = (x) => [px(x.price), isNum(x.p_touch_1m) ? el("span", { class: "muted small", text: ` ${x.p_touch_1m.toFixed(0)}%` }) : null];
      const rows = [];
      const res = lv.resistance || [], sup = lv.support || [];
      if (!res.length) rows.push(["R", el("span", { class: "muted", text: "none nearby" })]);
      res.slice().reverse().forEach((x, i, a) => rows.push([`R${a.length - i}`, lvl(x), "red"]));
      rows.push(["Now", px(lv.price)]);
      sup.forEach((x, i) => rows.push([`S${i + 1}`, lvl(x), "green"]));
      if (!sup.length) rows.push(["S", el("span", { class: "muted", text: "none nearby" })]);
      const ranges = [];  // with the indicators, not among the levels
      if (isNum(lv.poc)) ranges.push(["POC (3M)", px(lv.poc)]);
      const m = lv.ranges && lv.ranges["1m"];
      if (m) ranges.push(["1M range ±1σ", `${px(m["1sigma_lower"])}–${px(m["1sigma_upper"])}`]);
      ranges.push(["52W range", `${px(lv.low_52w)}–${px(lv.high_52w)}`]);
      parts.push(el("h3", { class: "sub-h", title: "Support / resistance from clustered pivots (6M), volume point of control (3M), expected range from realised volatility. % = chance of touching the level within a month." }, "Price levels · P(touch) 1M"),
        statTable(rows));
      const [head, tv, stats, ...levels] = parts;  // laptop: the indicators beside the price levels
      parts.splice(0, parts.length, head, tv, el("div", { class: "tech-cols" }, el("div", {}, stats, statTable(ranges)), el("div", {}, levels)));
    }
    if (d.edge_disabled || (!edgeOn() && !e)) { put(card, ...parts); return; }  // backtest off (server without --edge)
    parts.push(el("h3", { class: "sub-h", text: `6M directional edge vs ${d.benchmark || "SPY"}` }));
    if (e) {
      parts.push(statTable([
        ["Bull acc.", `${fx(e.bull_acc, 0)}% (${e.bull_n})`, e.best_edge === "BULL" && e.bull_acc > 55 ? "green" : null], ["Bull P&L", signed(e.bull_pnl, 2)],
        ["Bear acc.", `${fx(e.bear_acc, 0)}% (${e.bear_n})`, e.best_edge === "BEAR" && e.bear_acc > 55 ? "red" : null], ["Bear P&L", signed(e.bear_pnl, 2)],
        ["Edge", e.best_edge || "—"]]));
      let hint = "Neither side > 55% — low conviction for options income.";
      if (e.best_edge === "BULL" && e.bull_acc > 60) hint = "💡 BULL edge → sell cash-secured puts on dips.";
      else if (e.best_edge === "BEAR" && e.bear_acc > 60) hint = "💡 BEAR edge → sell covered calls on bounces.";
      else if (Math.max(e.bull_acc || 0, e.bear_acc || 0) > 55) hint = "Edge between 55–60% — modest conviction.";
      parts.push(el("p", { class: "hint-box", text: hint }));
    } else parts.push(el("p", { class: "muted", text: "Backtest unavailable." }));
    put(card, ...parts);
  }

  /* ── Quick overview (AI off, or no AI for this ticker right now): the AI card's three sections, built by
     fixed rules. ``notice``: why the AI overview isn't here, with ↻ Retry AI ── */
  function renderQuick(d, notice = null) {
    const card = $("#card-quick");
    if (!card) return;
    const q = d.quick;
    if (!q) { card.hidden = true; return; }
    const sec = (cls, title, ...body) => el("section", { class: `ai-sec ${cls}` }, el("h3", { text: title }), ...body);
    const flags = q.stomach_test || [];
    const verdict = { realistic: ["badge-green", "realistic"], achievable: ["badge-dim", "achievable"], stretch: ["badge-red", "stretch"] }[q.dcf_verdict];
    put(card,
      el("div", { class: "card-title-row" }, el("h2", { text: "⚡ Quick overview" }),
        el("span", { class: "chip", title: "Computed from the numbers above by fixed rules; no AI model", text: "rule-based" })),
      notice,
      sec("ai-overview", "Overview", el("p", { class: "ai-text", text: q.overview })),
      q.reverse_dcf ? sec("ai-dcf", "📊 Reverse 5Y DCF",
        el("p", { class: "ai-text", text: q.reverse_dcf }),
        verdict ? el("span", { class: `badge ${verdict[0]}`, title: "How demanding the base case's assumptions are (not whether the return is good)", text: `assumptions: ${verdict[1]}` }) : null) : null,
      sec("ai-stomach", "🐻 Stomach test — why it can underperform for 5 years",
        flags.length
          ? el("ul", { class: "quick-flags" }, flags.map((f) => el("li", { class: `qf qf-${f.level}` },
              el("span", { class: `badge ${f.level === "high" ? "badge-red" : "badge-amber"}`, text: f.level === "high" ? "risk" : "watch" }), " ", f.text)))
          : el("p", { class: "ai-text", text: "No rule-based red flags. The bear case has to come from outside these numbers: competition, regulation, execution." })),
      el("p", { class: "muted small", text: "Rule-based from the quant data above (thresholds: trailing PE > 50, forward PE > 40, growth > 40%, PEG ≥ 2.5, income grade or credit rating below A, …). Not financial advice." }));
    card.hidden = false;
  }

  /* ── AI overview: typed live over Server-Sent Events ─────────────────────── */
  const AI_SECTIONS = [
    ["overview", "Overview", "ai-overview"],
    ["reverse_dcf", "📊 Reverse 5Y DCF", "ai-dcf"],
    ["stomach_test", "🐻 Stomach test — why it can underperform for 5 years", "ai-stomach"],
  ];
  const AI_FINAL = new Set(["done", "error", "unavailable"]);
  const AI_METRICS = [["ttft", "TTFT"], ["speed", "Speed"], ["tokens", "Tokens"], ["thinking", "Thinking"], ["elapsed", "Time"]];
  /** -v: show the model name, token counts and thinking setting (app.css hides Tokens/Thinking otherwise). */
  const verbose = () => !!(S.app.health && S.app.health.verbose);
  const nf = new Intl.NumberFormat();

  function stopAI() {
    clearTimeout(S.aiTimer);
    if (S.es) { S.es.close(); S.es = null; }
  }

  function setAIStep(state) {
    const li = document.querySelector('#stepper li[data-stage="ai"]');
    if (li) li.className = state;
  }

  function aiHead(ai) {
    const h = S.app.health && S.app.health.ai;
    const model = (ai && ai.model) || (h && h.model);
    const short = (ai && ai.model_short) || (h && h.model_short) || model;
    return el("div", { class: "card-title-row" }, el("h2", { text: "🤖 AI overview" }),
      model && verbose() ? el("span", { class: "chip", title: `Local model ${model}`, text: short }) : null);
  }

  /** Live AI card: metrics bar, status line ("Thinking…" while the model reasons) and three typing sections. */
  function aiLiveView() {
    const card = $("#card-ai");
    const dd = {};
    const metrics = el("dl", { class: "ai-metrics", "aria-label": "Generation metrics" },
      AI_METRICS.map(([k, lab]) => el("div", { class: `aim aim-${k}` }, el("dt", { text: lab }), (dd[k] = el("dd", { text: "—" })))));
    const status = el("p", { class: "ai-status", role: "status", "aria-live": "polite" }, "Starting the AI model…");
    const secs = {};
    const secEls = AI_SECTIONS.map(([key, title, cls]) => {
      const p = el("p", { class: "ai-text" });
      const sec = el("section", { class: `ai-sec ${cls}`, hidden: true }, el("h3", { text: title }), p);
      secs[key] = { sec, p };
      return sec;
    });
    let head = aiHead(null);
    const foot = el("p", { class: "muted small", text: "AI-generated from the quant data above. Not financial advice." });
    put(card, head, metrics, status, secEls, foot);
    card.setAttribute("aria-busy", "true");
    const cur = {};
    let lastStatus = "";
    const setText = (node, text) => { if (node.textContent !== text) node.textContent = text; };

    return {
      setHead(ai) { const h = aiHead(ai); head.replaceWith(h); head = h; },
      metrics(m, reset = false) {
        if (reset) for (const k of Object.keys(cur)) delete cur[k];
        Object.assign(cur, m || {});
        setText(dd.ttft, isNum(cur.ttft_s) ? `${cur.ttft_s.toFixed(1)}s` : "—");
        setText(dd.speed, isNum(cur.tok_s) ? `${cur.tok_s.toFixed(1)} tok/s` : "—");
        setText(dd.tokens, isNum(cur.tokens) && cur.tokens ? nf.format(cur.tokens) : "—");
        const off = (cur.reasoning || (S.app.health && S.app.health.ai && S.app.health.ai.reasoning)) === "off";
        setText(dd.thinking, cur.reasoning_tokens
          ? `${nf.format(cur.reasoning_tokens)} tok${isNum(cur.thinking_s) ? ` · ${cur.thinking_s.toFixed(1)}s` : ""}`
          : (off ? "off" : "—"));
        setText(dd.elapsed, isNum(cur.elapsed_s) ? `${cur.elapsed_s.toFixed(1)}s` : "—");
      },
      tick(elapsed) { if (!isNum(cur.ttft_s) && isNum(elapsed)) this.metrics({ elapsed_s: elapsed }); },  // before 1st token
      status(msg) { if (msg && msg !== lastStatus) { lastStatus = msg; status.textContent = msg; } },
      phase(ph, queuePos, note) {
        const msgs = {
          queued: `Waiting for the AI model — position ${queuePos || 1}…`,
          connecting: note ? `${note[0].toUpperCase()}${note.slice(1)}…` : "Processing the prompt…",
          thinking: "🧠 Thinking…",
          writing: "✍️ Writing…",
          reset: note ? `${note[0].toUpperCase()}${note.slice(1)}…` : "Retrying…",
        };
        this.status(msgs[ph]);
      },
      clear() {
        for (const { sec, p } of Object.values(secs)) { p.textContent = ""; p.classList.remove("typing"); sec.hidden = true; }
      },
      sections(sec, typing) {
        let last = null;
        for (const [key] of AI_SECTIONS) {
          const text = (sec && sec[key]) || "";
          const { sec: box, p } = secs[key];
          setText(p, text);
          box.hidden = !text;
          p.classList.remove("typing");
          if (text) last = key;
        }
        if (typing && last) secs[last].p.classList.add("typing");  // caret on the paragraph being written
      },
      finish() {
        for (const { p } of Object.values(secs)) p.classList.remove("typing");
        card.setAttribute("aria-busy", "false");
      },
      addRetry(node) { foot.before(node); },
    };
  }

  /** ↻ Retry AI; disabled with a countdown while the server says no slot is free (``retry_after`` s). */
  function retryButton(wait) {
    const token = S.token;
    const btn = el("button", { type: "button", class: "btn-ghost", onclick: () => startAI(S.sym, true) }, "↻ Retry AI");
    let left = isNum(wait) ? Math.ceil(wait) : 0;
    if (left > 0) {
      btn.disabled = true;
      const tick = () => {
        if (token !== S.token) return;
        btn.textContent = left > 0 ? `↻ Retry AI (${left}s)` : "↻ Retry AI";
        if (left <= 0) { btn.disabled = false; return; }
        left -= 1;
        setTimeout(tick, 1000);
      };
      tick();
    }
    return btn;
  }

  /** No AI overview for now — at capacity, no model up, or the model failed: the rule-based Quick overview takes
   *  the AI card's place, with ↻ Retry AI. */
  function aiFallback(ai) {
    const d = (S.lastSnap && S.lastSnap.data) || {};
    if (!d.quick) { renderAIError(ai); return; }
    const aiCard = $("#card-ai");
    if (aiCard) { aiCard.hidden = true; aiCard.setAttribute("aria-busy", "false"); }
    const why = ai.reason === "busy" ? "AI overviews are at capacity right now"
      : ai.reason === "offline" ? "The AI model is offline"
      : `The AI overview didn't come through${ai.error ? ` (${ai.error})` : ""}`;
    renderQuick(d, el("div", { class: "hint-box ai-fallback" },
      el("span", { text: `🤖 ${why}, so here is the rule-based Quick overview. ` }), retryButton(ai.retry_after)));
  }

  function renderAIError(ai) {
    const card = $("#card-ai");
    if (!card || card.hidden) return;
    const offline = ai.status === "unavailable" && ai.reason !== "no_garp";
    const base = (S.app.health && S.app.health.ai && S.app.health.ai.base_url) || "the configured LM Studio URL";
    const retry = el("button", { type: "button", class: "btn-ghost", onclick: () => (ai.need_quant ? go(S.sym, true) : startAI(S.sym, true)) },
      ai.need_quant ? "↻ Re-run analysis" : "↻ Retry AI");
    if (/timed out/.test(ai.error || "")) { retry.disabled = true; setTimeout(() => { retry.disabled = false; }, 30000); }
    put(card, aiHead(ai),
      el("p", { class: "muted", text: offline ? `AI offline — ${ai.error || "local model unavailable"}.` : (ai.error || "AI overview unavailable.") }),
      offline ? el("p", { class: "muted small", text: `Start LM Studio's server at ${base} and load a model; the quant analysis above does not need it.` }) : null,
      retry);
    card.setAttribute("aria-busy", "false");
  }

  function finishAI(ai, V) {
    stopAI();
    if (ai.status !== "done") {
      if (ai.need_quant || ai.reason === "no_garp") renderAIError(ai);
      else aiFallback(ai);
      setAIStep(ai.status === "unavailable" ? "skipped" : "error");
      loadDeepDive(S.sym, S.token);
      return;
    }
    V.setHead(ai);
    V.sections(ai.narrative || {}, false);
    V.metrics(Object.assign({ reasoning: ai.reasoning }, ai.metrics || {}));
    const m = ai.metrics || {};
    const took = isNum(m.elapsed_s) ? m.elapsed_s : ai.elapsed_s;
    V.status([isNum(took) ? `Done in ${took.toFixed(1)}s` : "Done", ai.cached ? "⚡ from today's cache" : null,
      ai.complete === false ? "partial reply" : null].filter(Boolean).join(" · "));
    V.finish();
    if (ai.complete === false) {  // a partial reply may be retried; a complete one is final until the cache resets
      V.addRetry(el("p", { class: "ai-retry" }, retryButton(0),
        el("span", { class: "muted small", text: " Only part of the overview came back." })));
    }
    setAIStep("done");
    loadDeepDive(S.sym, S.token);
    if (typeof refreshHealth === "function") refreshHealth();
  }

  /** JSON snapshot (initial GET / polling fallback) → live view. */
  function applyLive(V, snap) {
    const lv = snap.live || {};
    V.phase(snap.status === "queued" ? "queued" : (lv.phase || "connecting"), snap.queue_position, lv.note);
    if (lv.metrics) V.metrics(lv.metrics);
    if (lv.sections) V.sections(lv.sections, true);
  }

  function pollAI(sym, token, V) {
    const tick = async () => {
      if (token !== S.token) return;
      try {
        const snap = await getJSON(`/api/ticker/${encodeURIComponent(sym)}/ai?poll=1`);  // not counted on the stats page
        if (token !== S.token) return;
        if (AI_FINAL.has(snap.status)) { finishAI(snap, V); return; }
        applyLive(V, snap);
      } catch (e) {
        if (token !== S.token) return;
        if (e.status !== 429) { finishAI({ status: "error", error: e.message }, V); return; }
      }
      S.aiTimer = setTimeout(tick, document.hidden ? 3000 : 1000);
    };
    tick();
  }

  function streamAI(sym, token, V) {
    if (!("EventSource" in window)) { pollAI(sym, token, V); return; }
    const es = new EventSource(`/api/ticker/${encodeURIComponent(sym)}/ai/stream`);
    S.es = es;
    const on = (type, fn) => es.addEventListener(type, (ev) => {
      if (token !== S.token) { es.close(); return; }
      fn(JSON.parse(ev.data));
    });
    on("snapshot", (d) => {  // first event of every (re)connection: replace everything
      V.clear();
      if (d.sections) V.sections(d.sections, true);
      V.metrics(d.metrics);
      V.phase(d.phase, d.queue_position, d.note);
    });
    on("reset", (d) => { V.clear(); V.metrics(null, true); V.phase("reset", null, d.note); });
    on("delta", (d) => {
      if ("sections" in d) V.sections(d.sections, true);  // null = answer moved back to reasoning
      V.metrics(d.metrics);
      V.phase(d.phase, null, d.note);
    });
    on("state", (d) => {
      if (d.status === "queued") V.phase("queued", d.queue_position);
      else V.tick(d.elapsed_s);
    });
    for (const t of AI_FINAL) on(t, (d) => finishAI(d, V));
    es.onerror = () => {
      if (token !== S.token) { es.close(); return; }
      if (es.readyState === EventSource.CLOSED) {  // e.g. 404: the job finished between GET and connect
        if (S.es === es) S.es = null;
        pollAI(sym, token, V);
      }  // CONNECTING: the browser reconnects by itself and the server replays a snapshot
    };
  }

  async function startAI(sym, retry = false) {
    if (!S.app.health || !S.app.health.features.ai) return;
    stopAI();
    const token = S.token;
    const quick = $("#card-quick"), aiCard = $("#card-ai");
    if (quick) quick.hidden = true;  // a retry after the Quick overview stood in for the AI card
    if (aiCard) aiCard.hidden = false;
    setAIStep("running");
    const V = aiLiveView();
    let snap;
    try {
      snap = await getJSON(`/api/ticker/${encodeURIComponent(sym)}/ai${retry ? "?refresh=1" : ""}`);
    } catch (e) {
      if (token !== S.token) return;
      if (e.status === 429) {
        V.status(`${e.message} — retrying shortly…`);
        S.aiTimer = setTimeout(() => startAI(sym, retry), (e.retryAfter || 15) * 1000);
        return;
      }
      finishAI({ status: "error", error: e.message }, V);
      return;
    }
    if (token !== S.token) return;
    if (AI_FINAL.has(snap.status)) { finishAI(snap, V); return; }
    applyLive(V, snap);
    loadDeepDive(sym, token);  // quant data now; refreshed with the AI overview when it is done
    streamAI(sym, token, V);
  }

  /* ── Deep Dive Prompt ───────────────────────────────────────────────────── */
  const DD = { text: "" };

  async function loadDeepDive(sym, token) {
    try {
      const dd = await getJSON(`/api/ticker/${encodeURIComponent(sym)}/deepdive`);
      if (token !== S.token) return;
      DD.text = dd.prompt;
      $("#dd-text").textContent = dd.prompt;
      const ai = { included: "AI overview included", pending: "AI overview still being written; it is added when done",
        disabled: "no AI overview (disabled)", unavailable: "no AI overview" }[dd.ai] || "";
      $("#dd-meta").textContent = `A research brief for Claude, ChatGPT or Gemini: paste it into a chat with web search on. ` +
        `${dd.words.toLocaleString()} words · ${ai}.`;
      $("#deepdive").hidden = false;
    } catch (_) {
      if (token === S.token) $("#deepdive").hidden = true;
    }
  }

  function hideDeepDive() {
    DD.text = "";
    $("#deepdive").hidden = true;
  }

  function ddStatus(msg) {
    const s = $("#dd-status");
    s.textContent = "";
    requestAnimationFrame(() => { s.textContent = msg; });
  }

  /** Clipboard API needs a secure context (https / localhost); LAN and Tailscale URLs are plain http. */
  async function copyText(text) {
    if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText) {
      try { await navigator.clipboard.writeText(text); return true; } catch (_) { /* fall back */ }
    }
    const ta = el("textarea", { readonly: true, class: "dd-clip", "aria-hidden": "true", tabindex: "-1" });
    ta.value = text;
    document.body.append(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, text.length);  // iOS Safari
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
    ta.remove();
    return ok;
  }

  function setToggle(show) {
    const pre = $("#dd-text"), btn = $("#dd-toggle");
    pre.hidden = !show;
    btn.textContent = show ? "Hide" : "Show";
    btn.setAttribute("aria-expanded", String(show));
  }

  function initDeepDive() {
    const copyBtn = $("#dd-copy");
    copyBtn.addEventListener("click", async () => {
      if (!DD.text) return;
      const ok = await copyText(DD.text);
      if (ok) {
        copyBtn.textContent = "Copied ✓";
        ddStatus("Deep dive prompt copied to the clipboard.");
        setTimeout(() => { copyBtn.textContent = "Copy"; }, 2000);
      } else {  // show it selected so a long-press / Ctrl+C copies it
        setToggle(true);
        const range = document.createRange();
        range.selectNodeContents($("#dd-text"));
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        ddStatus("Copy is blocked by this browser: the prompt is selected, copy it manually.");
      }
    });
    $("#dd-toggle").addEventListener("click", () => setToggle($("#dd-text").hidden));
  }

  /* ── polling state machine ──────────────────────────────────────────────── */
  const CARD_FOR = { stats: [renderValuation], grades: [renderIncome, renderCredit, renderDcf], technicals: [], edge: [renderTech], plot: [renderPlot] };

  function applySnapshot(snap) {
    S.lastSnap = snap;
    const d = snap.data || {};
    const stages = d.stages || {};
    for (const [name, state] of Object.entries(stages)) {
      const li = document.querySelector(`#stepper li[data-stage="${name}"]`);
      if (li && li.className !== state) li.className = state;
    }
    if (d.edge_disabled) { const li = document.querySelector('#stepper li[data-stage="edge"]'); if (li) li.remove(); }
    if (!S.rendered.has("head") && (d.name || d.status === "nodata" || d.price !== undefined)) { renderHead(d, snap); S.rendered.add("head"); }
    for (const [stage, fns] of Object.entries(CARD_FOR)) {
      const st = stages[stage];
      if (S.rendered.has(stage) || !["done", "error", "skipped"].includes(st)) continue;
      fns.forEach((f) => f(d));
      S.rendered.add(stage);
    }
    if (d.levels !== undefined && window.LynchTV && window.LynchTV.isOpen()) window.LynchTV.setLevels(d.ticker || snap.ticker, d.levels, { name: d.name, stats: d.stats, technicals: d.technicals });
    // technicals card combines two stages; render once both are settled
    const line = $("#status-line");
    let msg;
    if (snap.status === "queued") msg = snap.note ? `${snap.note}…` : `Queued — position ${snap.queue_position || 1}…`;
    else if (snap.status === "running") msg = `Running ${STAGE_LABELS[snap.stage] || "analysis"}… ${Math.round(snap.elapsed_s || 0)}s`;
    else if (snap.status === "done") msg = snap.cached ? (snap.note ? `${snap.note} — loaded from today's cache ⚡` : "Loaded from today's cache ⚡") : `Analysis complete in ${Math.round(snap.elapsed_s || 0)}s`;
    else if (snap.status === "nodata") msg = `No GARP valuation for ${snap.ticker}: ${d.reason || "insufficient data"}`;
    else msg = `Analysis failed: ${snap.error || d.reason || "unknown error"}`;
    if (line.textContent !== msg) line.textContent = msg;

    const final = ["done", "nodata", "error"].includes(snap.status);
    if (final) {
      renderHead(d, snap);  // refresh badges (cached / flagged) once
      for (const [stage, fns] of Object.entries(CARD_FOR)) if (!S.rendered.has(stage)) { fns.forEach((f) => f(d)); S.rendered.add(stage); }
      $("#result").setAttribute("aria-busy", "false");
      if (typeof refreshHealth === "function") refreshHealth();  // cache chip reflects this lookup now
      if (snap.status === "error" && !d.name) $("#rh-name").textContent = "—";
      if (!(S.app.health && S.app.health.features.ai)) renderQuick(d);
      if (snap.status === "done" && S.app.health && S.app.health.features.ai) startAI(snap.ticker);
      else {
        setAIStep("skipped");
        const c = $("#card-ai"); if (c) c.hidden = true;  // AI needs GARP data
        if (snap.status !== "error") loadDeepDive(snap.ticker, S.token);
      }
    }
    return final;
  }

  function countdown(token, secs, msg, then) {
    if (token !== S.token) return;
    if (secs <= 0) { then(); return; }
    $("#status-line").textContent = `${msg} Retrying in ${secs}s…`;
    S.timer = setTimeout(() => countdown(token, secs - 1, msg, then), 1000);
  }

  async function poll(token, sym, refresh) {
    if (token !== S.token) return;
    if (document.hidden) { S.timer = setTimeout(() => poll(token, sym, refresh), 1000); return; }
    const elapsed = Date.now() - S.started;
    let delay = elapsed < 3000 ? 250 : elapsed < 10000 ? 500 : 1500;
    try {
      // first request = a lookup (counts in the LFU); follow-ups are polls of that same lookup
      const q = refresh ? "?refresh=1" : (S.polled ? "?poll=1" : "");
      const snap = await getJSON(`/api/ticker/${encodeURIComponent(sym)}${q}`);
      S.polled = true;
      if (token !== S.token) return;
      if (snap.status === "expired") {  // our lookup vanished (midnight / eviction): look it up again
        S.polled = false;
        S.timer = setTimeout(() => poll(token, sym, false), 500);
        return;
      }
      if (applySnapshot(snap)) return;
    } catch (e) {
      if (token !== S.token) return;
      if (e.status === 429) {  // queue full: keep the refresh intent until a request is accepted
        countdown(token, e.retryAfter || 10, e.message, () => poll(token, sym, refresh));
        return;
      } else if (e.status === 400) {
        $("#status-line").textContent = `“${sym}” is not a valid ticker symbol.`;
        $("#result").setAttribute("aria-busy", "false");
        return;
      } else {
        $("#status-line").textContent = `Connection problem (${e.message}) — retrying…`;
        delay = 3000;
      }
    }
    S.timer = setTimeout(() => poll(token, sym, false), delay);
  }

  /* ── company-name suggestions (/api/suggest, ui/names.py) ──────────────────
     A name always maps to a ticker, and the ticker is looked up as usual (go): one analysed today comes from
     the day's cache (the suggestion says "⚡ cached"). Enter takes the highlighted suggestion, else the first. */
  const SG = { results: [], q: "", active: -1, timer: null, seq: 0 };

  function closeSuggest() {
    const box = $("#suggest"), input = $("#q");
    if (box) { box.hidden = true; box.replaceChildren(); }
    SG.active = -1;
    if (input) { input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); }
  }

  /** ``name`` with the first typed word it contains in bold. */
  function highlight(name, q) {
    const lower = name.toLowerCase();
    for (const w of q.toLowerCase().split(/[^a-z0-9]+/).filter(Boolean).sort((a, b) => b.length - a.length)) {
      const i = lower.indexOf(w);
      if (i >= 0) return [name.slice(0, i), el("mark", { text: name.slice(i, i + w.length) }), name.slice(i + w.length)];
    }
    return [name];
  }

  function renderSuggest() {
    const box = $("#suggest"), input = $("#q");
    if (!box || !SG.results.length || document.activeElement !== input || input.value.trim() !== SG.q) {
      closeSuggest();
      return;
    }
    put(box, SG.results.map((r, i) => el("li", {
      id: `sg-${i}`, role: "option", "aria-selected": i === SG.active ? "true" : "false",
      onpointerdown: (e) => { e.preventDefault(); pick(i); },  // before the input's blur closes the list
    },
    el("span", { class: "s-ticker", text: r.ticker }),
    r.name ? el("span", { class: "s-name" }, highlight(r.name, SG.q))
      : el("span", { class: "s-name s-plain", text: "Look up this ticker" }),
    r.cached ? el("span", { class: "s-tag", text: "⚡ cached", title: "Analysed today: opens from the cache" }) : null)));
    box.hidden = false;
    input.setAttribute("aria-expanded", "true");
    if (SG.active >= 0) {
      input.setAttribute("aria-activedescendant", `sg-${SG.active}`);
      const li = $(`#sg-${SG.active}`);
      if (li) li.scrollIntoView({ block: "nearest" });
    } else input.removeAttribute("aria-activedescendant");
  }

  async function fetchSuggest(q) {
    const seq = ++SG.seq;
    try {
      const d = await getJSON(`/api/suggest?q=${encodeURIComponent(q)}`);
      if (seq !== SG.seq) return null;  // the box changed meanwhile: a newer request answers it
      SG.q = q;
      SG.results = Array.isArray(d.results) ? d.results.filter((r) => r && TICKER_RE.test(r.ticker)) : [];
      SG.active = -1;
      renderSuggest();
      return SG.results;
    } catch (_) {
      return null;  // offline / no search: the box still takes tickers
    }
  }

  function onSuggestInput(e) {
    e.target.setCustomValidity("");
    const q = e.target.value.trim();
    clearTimeout(SG.timer);
    if (!q) {
      SG.seq += 1;
      SG.results = [];
      SG.q = "";
      closeSuggest();
      return;
    }
    SG.timer = setTimeout(() => fetchSuggest(q), 120);
  }

  function onSuggestKey(e) {
    const n = $("#suggest").hidden ? 0 : SG.results.length;
    if ((e.key === "ArrowDown" || e.key === "ArrowUp") && n) {
      e.preventDefault();
      SG.active = e.key === "ArrowDown" ? (SG.active + 1) % n : (SG.active - 1 + n) % n;
      renderSuggest();
    } else if (e.key === "Escape" && n) {
      e.preventDefault();
      closeSuggest();
    }
  }

  function pick(i) {
    const r = SG.results[i];
    if (!r) return;
    closeSuggest();
    go(r.ticker);
  }

  /** Enter / Analyze: the highlighted suggestion, else the best match for what was typed, else a ticker. */
  async function submitSearch() {
    const q = $("#q").value.trim();
    if (!q) return;
    if (SG.active >= 0 && SG.q === q) { pick(SG.active); return; }
    clearTimeout(SG.timer);
    const results = SG.q === q ? SG.results : await fetchSuggest(q);
    closeSuggest();
    if ($("#q").value.trim() !== q) return;  // typed on while the match was fetched
    if (results && results.length) go(results[0].ticker);
    else go(q);
  }

  function go(raw, refresh = false, push = true) {
    const sym = String(raw || "").trim().toUpperCase().replace(/^\$/, "");
    const input = $("#q");
    closeSuggest();
    if (!TICKER_RE.test(sym)) {
      input.setCustomValidity("No company or ticker matches that: try a ticker like MSFT or a name like Microsoft");
      input.reportValidity();
      return;
    }
    input.setCustomValidity("");
    input.value = sym;
    S.token += 1;
    clearTimeout(S.timer);
    stopAI();
    hideDeepDive();
    S.sym = sym;
    S.started = Date.now();
    S.rendered = new Set();
    S.chart = null;
    S.plotSettled = false;
    S.dcf = null;
    S.dcfSettled = false;
    S.polled = false;
    skeleton(sym);
    pushRecent(sym);
    if (push) {
      const url = `?t=${encodeURIComponent(sym)}`;
      if (location.search !== url) history.pushState({ t: sym }, "", url);
    }
    applyView();
    document.title = `$${sym} · The Lynch Pin`;
    const keyboard = document.activeElement === input && window.matchMedia("(max-width: 700px)").matches;
    if (keyboard) input.blur();  // drop the phone keyboard
    scrollToResult(keyboard);
    poll(S.token, sym, refresh);
  }

  /* Slide the ticker's result up to just below the sticky header, so the whole Valuation card is on screen.
     On an iPhone, Analyze is tapped with the keyboard open and iOS shifts the page while it slides away, which
     used to leave the symbol under the header: so the slide waits until the keyboard is fully gone (the visual
     viewport back to full height), and for a few seconds afterwards, until the visitor touches or scrolls the
     page, the result is put back in place if iOS moved it. The target is computed from the header's real height
     (it includes the notch inset). */
  function scrollToResult(keyboardOpen) {
    const smooth = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const bar = document.querySelector(".topbar");
    const gap = 12;
    const offset = () => $("#result").getBoundingClientRect().top - bar.getBoundingClientRect().height - gap;
    const go = (behavior) => window.scrollTo({ top: Math.max(0, window.scrollY + offset()), behavior });
    const token = S.token;
    const EVENTS = ["touchstart", "wheel", "keydown", "mousedown"];
    let touched = false;
    const touch = () => { touched = true; };
    const settle = () => {
      go(smooth ? "smooth" : "auto");
      for (const ev of EVENTS) window.addEventListener(ev, touch, { passive: true, once: true });
      const check = () => {  // after the slide has finished: back in place if the page moved under it
        if (touched || token !== S.token || !$("#card-head")) return;
        const off = offset();
        const room = document.documentElement.scrollHeight - window.innerHeight - window.scrollY;
        if (Math.abs(off) > 6 && !(off > 0 && room < 2)) go("auto");  // (a short page can't scroll further)
      };
      for (const ms of [900, 1600, 2500, 3500]) setTimeout(check, ms);
      setTimeout(() => { for (const ev of EVENTS) window.removeEventListener(ev, touch); }, 3600);
    };
    const vv = window.visualViewport;
    if (!keyboardOpen || !vv) return settle();
    const t0 = performance.now();
    const wait = () => {  // the keyboard is gone once the visible area is the whole window again
      if (token !== S.token) return;
      const closed = vv.height >= window.innerHeight - 2 && vv.offsetTop < 1;
      if (closed || performance.now() - t0 > 1500) settle();
      else setTimeout(wait, 50);
    };
    setTimeout(wait, 100);
  }

  function fromURL() {
    const t = new URLSearchParams(location.search).get("t");
    // the trading view adds / drops &tv= on the same ticker: its result stays as it is
    if (t && t.toUpperCase() === S.sym && !$("#result").hidden) return;
    if (t && TICKER_RE.test(t.toUpperCase())) go(t, false, false);
    else {
      S.token += 1;
      clearTimeout(S.timer);
      stopAI();
      hideDeepDive();
      $("#result").hidden = true;
      document.title = "The Lynch Pin · Quant Portal";
    }
  }

  window.LynchSearch = {
    init(appState) {
      S.app = appState;
      if (!appState.health || !appState.health.features.search) return;
      initDeepDive();
      renderRecent();
      $("#search-form").addEventListener("submit", (e) => { e.preventDefault(); submitSearch(); });
      $("#q").addEventListener("input", onSuggestInput);
      $("#q").addEventListener("keydown", onSuggestKey);
      $("#q").addEventListener("focus", renderSuggest);
      $("#q").addEventListener("blur", () => setTimeout(() => { if (document.activeElement !== $("#q")) closeSuggest(); }, 150));
      window.addEventListener("popstate", fromURL);
      document.addEventListener("keydown", (e) => {
        if (e.key === "/" && document.activeElement !== $("#q") && !e.ctrlKey && !e.metaKey) { e.preventDefault(); $("#q").focus(); }
      });
      fromURL();
    },
    go,
    copyText,
    _test: { applySnapshot, go, submitSearch },
  };
})();
