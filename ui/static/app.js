/* The Lynch Pin · Quant Portal — client. No frameworks, no external requests. */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);

/** Build DOM safely (text only — never innerHTML with server data). */
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

async function getJSON(url) {
  const res = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" });
  let body = null;
  try { body = await res.json(); } catch (_) { /* non-JSON */ }
  if (!res.ok) {
    const err = new Error((body && body.error) || `HTTP ${res.status}`);
    err.status = res.status;
    err.retryAfter = parseInt(res.headers.get("Retry-After") || "", 10) || null;
    throw err;
  }
  return body;
}

/* ── lightbox ─────────────────────────────────────────────────────────────── */
/* Shows ``src``; ``full`` is the file the download icon saves. The charts open on their 1100-px JPEG
   (~90 KB, the page's own preview) and save the 300-dpi PNG (~0.5 MB, over a second through the tunnel).
   The iPhone home-screen app saves the JPEG it shows instead: it is downloaded already, so the share sheet
   is ready at once and no PNG crosses the tunnel (see downloadLink). */
function openLightbox(src, alt, filename, full = src) {
  const dlg = $("#lightbox");
  const img = $("#lightbox-img");
  img.src = src;
  img.alt = alt || "";
  img.dataset.full = full;
  // a chart that can be saved gets a download icon next to the close button (see downloadLink)
  const dl = $("#lightbox-dl");
  dl.replaceChildren();
  dl.hidden = !filename;
  if (filename) {
    const shareShown = navigator.standalone === true && src !== full && /\.jpe?g(\?|$)/i.test(src);
    dl.append(shareShown
      ? downloadLink(src, filename.replace(/\.png$/i, ".jpg"), alt, DOWNLOAD_ICON, "Download chart", { prefetch: true })
      : downloadLink(full, filename, alt, DOWNLOAD_ICON, "Download chart", { prefetch: true }));
  }
  $("#lightbox-hint").hidden = true;
  if (dlg.open) return;
  if (typeof dlg.showModal === "function") dlg.showModal();
  else window.open(src, "_blank", "noopener");
}
/* The sticky header's height as --topbar-h (app.css scroll-padding-top): it changes with the notch inset,
   the chips that appear and the font size, so it is measured rather than assumed. */
function trackTopbar() {
  const bar = document.querySelector(".topbar");
  const set = () => document.documentElement.style.setProperty("--topbar-h", `${Math.ceil(bar.getBoundingClientRect().height)}px`);
  set();
  if ("ResizeObserver" in window) new ResizeObserver(set).observe(bar, { box: "border-box" });  // padding: notch inset
  else window.addEventListener("resize", set);
}
function initLightbox() {
  const dlg = $("#lightbox");
  $("#lightbox-close").addEventListener("click", () => dlg.close());
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });
}

/* ── chart download ──────────────────────────────────────────────────────── */
/* An iOS home-screen app has no browser chrome: following a download link strands the user on a file
   preview with no way back. There, hand the image to the share sheet ("Save Image") instead. iOS opens
   the share sheet only within the tap that asked for it, so the image must already be downloaded by then:
   the lightbox fetches it when it opens (the JPEG it shows: from the browser's cache), and the tap shares
   the blob without waiting on anything. */
let imageFetch = { url: null, promise: null, blob: null };
function fetchImage(url) {
  if (imageFetch.url !== url) {
    const entry = { url, promise: null, blob: null };
    entry.promise = fetch(url)
      .then((r) => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.blob(); })
      .then((blob) => { entry.blob = blob; return blob; });
    entry.promise.catch(() => { if (imageFetch === entry) imageFetch = { url: null, promise: null, blob: null }; });
    imageFetch = entry;
  }
  return imageFetch.promise;
}
/* When the share sheet can't open: show the image with "press and hold to save". When the lightbox already
   shows this chart (its JPEG, or the full file being saved), it shows that file and keeps its download button. */
function saveHint(url, alt) {
  const dlg = $("#lightbox");
  const img = $("#lightbox-img");
  const abs = new URL(url, location.href).href;
  if (!dlg.open || (img.src !== abs && img.dataset.full !== url)) openLightbox(url, alt);
  else if (img.src !== abs) img.src = url;
  $("#lightbox-hint").hidden = false;
}
/* the tray-and-arrow glyph of a browser's download button */
const DOWNLOAD_ICON = (() => {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M12 3v12m0 0-5-5m5 5 5-5M4 20h16");
  svg.append(path);
  return svg;
})();
function downloadLink(url, filename, alt, content, label, { prefetch = false } = {}) {
  const a = el("a", { href: url, download: filename }, content ? content.cloneNode(true) : "download PNG");
  if (label) { a.setAttribute("aria-label", label); a.title = label; }
  if (navigator.standalone !== true) return a;  // browsers honour the download attribute
  if (prefetch) {  // the open lightbox: download now (button dimmed meanwhile), share on the tap
    a.classList.add("is-loading");
    a.setAttribute("aria-disabled", "true");
    const done = () => { a.classList.remove("is-loading"); a.removeAttribute("aria-disabled"); };
    fetchImage(url).then(done, done);
  }
  a.addEventListener("pointerdown", () => { fetchImage(url).catch(() => {}); });  // links elsewhere: head start
  const share = (blob) => {
    const file = new File([blob], filename, { type: blob.type || "image/png" });
    if (!navigator.canShare || !navigator.canShare({ files: [file] })) return saveHint(url, alt);
    navigator.share({ files: [file] }).catch((err) => {
      if (!(err && err.name === "AbortError")) saveHint(url, alt);  // AbortError: share sheet dismissed
    });
  };
  a.addEventListener("click", (e) => {
    e.preventDefault();
    if (a.classList.contains("is-loading")) return;  // a tap now would come too late for the share sheet
    const ready = imageFetch.url === url ? imageFetch.blob : null;
    if (ready) share(ready);  // still within the tap: the share sheet opens
    else fetchImage(url).then(share, () => saveHint(url, alt));  // not downloaded yet: iOS may refuse → hint
  });
  return a;
}

/* ── views: home (search + Latest scans), ?t=SYM (ticker), ?pf=POSITIONS (portfolio), ?scan=KIND (thread) ── */
function currentView() {
  const q = new URLSearchParams(location.search);
  return q.get("t") ? "ticker" : q.get("pf") ? "portfolio" : q.get("scan") ? "scan" : "home";
}
/** Shows what belongs to the URL's view: body[data-view] drives the CSS, the Home button leaves home. */
function applyView() {
  const v = currentView();
  document.body.dataset.view = v;
  $("#home-btn").hidden = v === "home";
  return v;
}
/** Same-page navigation: push the URL, then let every module react as on Back/Forward. */
function navigate(url) {
  if (location.pathname + location.search !== url) history.pushState({}, "", url);
  window.dispatchEvent(new PopStateEvent("popstate", { state: {} }));
}
function goHome() {
  navigate("/");
  window.scrollTo({ top: 0, behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}
function initViews() {
  window.addEventListener("popstate", applyView);
  for (const a of document.querySelectorAll(".js-home")) {
    a.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;  // new tab / window
      e.preventDefault();
      goHome();
    });
  }
  applyView();
}

/* ── health / feature chips & on-demand feature loader ──────────────────── */
const state = { health: null, boot: null };

function readBoot() {
  const tag = $("#boot");
  if (!tag) return null;
  try { return JSON.parse(tag.textContent || "null"); } catch (_) { return null; }
}

const LynchLazy = (() => {
  const loadedCSS = new Map();
  const loadedJS = new Map();
  const inited = new Set();
  const DEFAULTS = {
    tv_css: "/static/tradingview.css",
    tv_js: "/static/tradingview.js",
    dcf_js: "/static/dcf.js",
    backtest_js: "/static/backtest.js",
    track_js: "/static/track.js",
    portfolio_js: "/static/portfolio.js",
  };
  const assetUrl = (key) => (state.boot && state.boot.assets && state.boot.assets[key]) || DEFAULTS[key];

  function loadCSS(url) {
    if (!url) return Promise.resolve();
    if (!loadedCSS.has(url)) {
      loadedCSS.set(url, new Promise((resolve, reject) => {
        const link = document.createElement("link");
        link.rel = "stylesheet";
        link.href = url;
        link.onload = () => resolve();
        link.onerror = () => { loadedCSS.delete(url); reject(new Error(`Failed to load ${url}`)); };
        document.head.append(link);
      }));
    }
    return loadedCSS.get(url);
  }

  function loadScript(url) {
    if (!url) return Promise.resolve();
    if (!loadedJS.has(url)) {
      loadedJS.set(url, new Promise((resolve, reject) => {
        const s = document.createElement("script");
        s.src = url;
        s.async = true;
        s.onload = () => resolve();
        s.onerror = () => { loadedJS.delete(url); reject(new Error(`Failed to load ${url}`)); };
        document.head.append(s);
      }));
    }
    return loadedJS.get(url);
  }

  function prefetch(name) {
    if (name === "tv") { loadCSS(assetUrl("tv_css")).catch(() => {}); loadScript(assetUrl("tv_js")).catch(() => {}); }
    else if (name === "dcf") loadScript(assetUrl("dcf_js")).catch(() => {});
    else if (name === "track") loadScript(assetUrl("track_js")).catch(() => {});
    else if (name === "backtest") loadScript(assetUrl("backtest_js")).catch(() => {});
    else if (name === "portfolio") loadScript(assetUrl("portfolio_js")).catch(() => {});
  }

  async function ensure(name) {
    if (name === "tv") {
      await Promise.all([loadCSS(assetUrl("tv_css")), window.LynchTV ? Promise.resolve() : loadScript(assetUrl("tv_js"))]);
      if (window.LynchTV && !inited.has("tv")) { inited.add("tv"); window.LynchTV.init(); }
      return window.LynchTV || null;
    }
    if (name === "dcf") {
      if (!window.LynchDCF) await loadScript(assetUrl("dcf_js"));
      return window.LynchDCF || null;
    }
    if (name === "track") {
      if (!window.LynchTrack) await loadScript(assetUrl("track_js"));
      return window.LynchTrack || null;
    }
    if (name === "backtest") {
      if (!window.LynchBacktest) await loadScript(assetUrl("backtest_js"));
      return window.LynchBacktest || null;
    }
    if (name === "portfolio") {
      if (!window.LynchPortfolio) await loadScript(assetUrl("portfolio_js"));
      if (window.LynchPortfolio && !inited.has("portfolio")) { inited.add("portfolio"); window.LynchPortfolio.init(state); }
      return window.LynchPortfolio || null;
    }
    return null;
  }

  return { prefetch, ensure };
})();
window.LynchLazy = LynchLazy;

function setChip(id, cls, label, title) {
  const chip = $(id);
  chip.hidden = false;
  chip.classList.remove("on", "off", "busy");
  if (cls) chip.classList.add(cls);
  const lbl = $(".chip-label", chip);
  if (lbl.textContent !== label) lbl.textContent = label;  // avoid needless re-announcements
  if (chip.title !== (title || "")) chip.title = title || "";
}

function applyHealth(h) {
  if (!h || !h.features) return h;
  state.health = h;
  // without -v the page shows no model name, token counts, thinking setting or cache chip (app.css)
  document.body.classList.toggle("verbose", !!h.verbose);
  // --public: visitors get the disclaimer footer and no model-speed figures (app.css)
  document.body.classList.toggle("public", !!h.public);
  $("#search-section").hidden = !h.features.search;
  $("#ai-hint").hidden = !h.features.ai;
  $("#edge-hint").hidden = !h.features.edge;
  if (h.features.ai && h.ai) {
    const ok = h.ai.available;
    const cls = h.ai.checking ? "busy" : ok ? (h.ai.warning ? "busy" : "on") : "off";
    const label = !h.verbose ? "AI" : h.ai.checking ? "AI …" : ok ? `AI · ${h.ai.model_short || "local"}` : "AI offline";
    const tip = !h.verbose ? (h.ai.checking ? "AI: checking…" : ok ? "AI overview: on" : "AI overview: offline")
      : ok ? `Local model ${h.ai.model} (ctx ${h.ai.ctx}, reasoning ${h.ai.reasoning || "on"})${h.ai.warning ? " — " + h.ai.warning : ""}`
      : (h.ai.reason || "local model unavailable");
    setChip("#chip-ai", cls, label, tip);
    if (h.ai.checking) setTimeout(refreshHealth, 2500);  // background probe finishes shortly
  }
  $("#chip-cache").hidden = !h.verbose;
  if (h.cache && h.verbose) {
    setChip("#chip-cache", null, h.cache.capacity ? `Cache ${h.cache.size}/${h.cache.capacity}` : `Cache ${h.cache.size}`,
      `Today's LFU cache (${h.cache.day}): ${h.cache.hits} hits, ${h.cache.misses} misses, ${h.cache.evictions || 0} evictions` +
      (h.cache.top && h.cache.top.length ? ` · most used: ${h.cache.top.map(([t, f]) => `${t}×${f}`).join(", ")}` : ""));
  }
  return h;
}

async function refreshHealth() {
  try {
    return applyHealth(await getJSON("/api/health"));
  } catch (_) {
    return null;
  }
}

function hasSavedPortfolioOn() {
  try {
    const s = JSON.parse(localStorage.getItem("lynchpin.portfolio.v2") || "null")
      || JSON.parse(localStorage.getItem("lynchpin.portfolio") || "null");
    return !!(s && s.on);
  } catch (_) {
    return false;
  }
}

function initLazyPortfolio() {
  if (!(state.health && state.health.features && state.health.features.search)) return;
  if (window.LynchPortfolio) { window.LynchPortfolio.init(state); return; }
  const sw = $("#pf-switch"), bar = $("#pf-bar");
  if (sw) sw.hidden = false;
  if (bar) bar.hidden = false;
  const loadNow = () => {
    if (sw) sw.removeEventListener("click", onFirstClick);
    return LynchLazy.ensure("portfolio");
  };
  const onFirstClick = async () => {
    const mod = await loadNow();
    if (mod && mod.toggle) mod.toggle();
  };
  if (sw) {
    sw.addEventListener("pointerenter", () => LynchLazy.prefetch("portfolio"), { once: true });
    sw.addEventListener("click", onFirstClick);
  }
  window.addEventListener("popstate", () => { if (currentView() === "portfolio") loadNow(); });
  if (currentView() === "portfolio" || (currentView() === "home" && hasSavedPortfolioOn())) loadNow();
}

function initLazyTV() {
  if (!(state.health && state.health.features && state.health.features.tv)) return;
  if (window.LynchTV) { window.LynchTV.init(); return; }
  const check = () => { if (new URLSearchParams(location.search).get("tv")) LynchLazy.ensure("tv").catch(() => {}); };
  window.addEventListener("popstate", check);
  check();
}

document.addEventListener("DOMContentLoaded", async () => {
  trackTopbar();
  initLightbox();
  initViews();
  const boot = readBoot();
  if (boot && boot.features) {
    state.boot = boot;
    applyHealth({ ok: true, verbose: boot.verbose, public: boot.public, benchmark: boot.benchmark, features: boot.features });
  } else {
    await refreshHealth();
  }
  if (window.LynchSearch) window.LynchSearch.init(state);
  initLazyPortfolio();
  initLazyTV();
  if (window.LynchScans) window.LynchScans.init(state);
  if (window.LynchSocials) window.LynchSocials.init(state);
  if (window.LynchValuation) window.LynchValuation.init(state);
  if (window.LynchPopular) window.LynchPopular.init(state);
  if (boot && boot.features) refreshHealth();  // live AI & cache chips load non-blocking in the background
  setInterval(refreshHealth, 30000);
});
